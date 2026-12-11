"""Small durable state primitives shared by independent background processes."""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
from pathlib import Path
import subprocess
import threading
import time
import uuid


class StateBusy(RuntimeError):
    pass


class FileLock:
    def __init__(self, path):
        self.path = Path(path)
        self.handle = None

    def acquire(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        handle = self.path.open('a+b')
        if handle.seek(0, 2) == 0:
            handle.write(b'0')
            handle.flush()
        handle.seek(0)
        try:
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            handle.close()
            return False
        self.handle = handle
        return True

    def release(self):
        if self.handle is not None:
            self.handle.close()
            self.handle = None

    def __enter__(self):
        if not self.acquire():
            raise StateBusy(str(self.path))
        return self

    def __exit__(self, *args):
        self.release()


def read_json(path, default=None):
    try:
        return json.loads(Path(path).read_text(encoding='utf-8-sig'))
    except (OSError, ValueError):
        return {} if default is None else default


def atomic_json(path, value):
    atomic_text(path, json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False))


def atomic_text(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f'.{path.name}.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex}.tmp')
    try:
        temporary.write_text(value, encoding='utf-8')
        for attempt in range(5):
            try:
                temporary.replace(path)
                break
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(.05 * (attempt + 1))
    finally:
        with contextlib.suppress(OSError):
            temporary.unlink(missing_ok=True)


def code_identity(root):
    root = Path(root)
    digests = {}
    for folder, pattern in (('src/bot', '*.py'), ('scripts', '*.ps1'), ('prompts', '*.yaml')):
        for path in sorted((root / folder).rglob(pattern)):
            digests[path.relative_to(root).as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
    try:
        head = subprocess.check_output(['git', '-C', str(root), 'rev-parse', 'HEAD'], text=True,
                                       timeout=5, stderr=subprocess.DEVNULL).strip()
    except (OSError, subprocess.SubprocessError):
        head = None
    return {'git_head': head, 'source_sha256': hashlib.sha256(json.dumps(digests, sort_keys=True).encode()).hexdigest(),
            'files': digests}


def git_head(root):
    """目前簽出的 commit；不是 git 目錄或 git 不可用時回傳 None。"""
    try:
        return subprocess.check_output(
            ['git', '-C', str(root), 'rev-parse', 'HEAD'], text=True, timeout=5,
            stderr=subprocess.DEVNULL, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0)).strip() or None
    except (OSError, subprocess.SubprocessError):
        return None


# 排程器程序自己載入、啟動後不會重新讀取的程式；其餘模組由每個子工作各自載入新版。
# 只給舊版排程器用：新版會把實際載入的模組寫進狀態檔的 runtime.loaded（見 loaded_bot_modules）。
SCHEDULER_PROCESS_FILES = ('src/bot/scheduler.py', 'src/bot/config.py', 'src/bot/job_process.py',
                           'src/bot/runtime_state.py', 'src/bot/model_recovery.py', 'src/bot/watch_control.py')


def _sha256(path):
    try:
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()
    except OSError:
        return None


def loaded_bot_modules(root, known=None):
    """這個行程目前已載入、檔案在 root/src/bot 底下的 bot.* 模組：{相對路徑: sha256}。

    known 是上次的結果：已經記過的模組沿用當時的指紋（那才是載入時的內容），只替新出現的模組算指紋。
    行程執行的程式不在 root 底下時（例如測試）回傳空的。
    """
    import sys
    known = dict(known or {})
    try:
        base = (Path(root) / 'src' / 'bot').resolve()
    except OSError:
        return known
    for name, module in list(sys.modules.items()):
        if name != 'bot' and not name.startswith('bot.'):
            continue
        file = getattr(module, '__file__', None)
        if not file:
            continue
        try:
            relative = Path(file).resolve().relative_to(base)
        except (OSError, ValueError):
            continue
        key = 'src/bot/' + relative.as_posix()
        if key not in known:
            digest = _sha256(file)
            if digest:
                known[key] = digest
    return known


def scheduler_code_changes(root, status=None):
    """排程器啟動後有變更的程式檔：{'loaded': [...], 'other': [...]}（相對路徑；唯讀）。

    loaded：排程器程序自己已經載入的模組，要重啟排程器才會換成新的。
    other：排程器沒有載入的程式（多數工作另開程序執行，下一輪就是新程式），不需要重啟。
    比對的是檔案內容的指紋，所以只改文件、測試，或 commit 沒有動到的檔案都不會出現在這裡。
    """
    root = Path(root)
    status = read_json(root / 'data/scheduler_status.json') if status is None else status
    result = {'loaded': [], 'other': []}
    if not isinstance(status, dict) or status.get('state') == 'stopped' or status.get('run_once'):
        return result
    runtime = status.get('runtime') if isinstance(status.get('runtime'), dict) else {}
    files = runtime.get('files') if isinstance(runtime.get('files'), dict) else {}
    loaded = runtime.get('loaded') if isinstance(runtime.get('loaded'), dict) else {}
    if not loaded:  # 舊版排程器沒有記錄實際載入的模組：用固定清單
        loaded = {name: files[name] for name in SCHEDULER_PROCESS_FILES if name in files}
    for name in sorted(loaded):
        if loaded[name] != _sha256(root / name):
            result['loaded'].append(name)
    for name in sorted(files):
        if name not in loaded and files[name] != _sha256(root / name):
            result['other'].append(name)
    return result


def scheduler_restart_reasons(root, status=None):
    """常駐排程器啟動後，有哪些變更要重啟才生效（唯讀；查不出來的項目略過）。

    子工作每次都另開程序，會讀到新的 .env 與新程式；排程器自己的工作清單、間隔、時間窗、
    逾時與重試設定只在啟動時讀一次。舊版排程器的狀態檔沒有啟動時間，這時改用看門狗
    記錄的程序建立時間（pid 要相同）。

    只有 .env 與排程器程序自己載入的模組有變才算；其他程式變更見 scheduler_code_changes 的 other。
    """
    root = Path(root)
    status = read_json(root / 'data/scheduler_status.json') if status is None else status
    if not isinstance(status, dict) or status.get('state') == 'stopped' or status.get('run_once'):
        return []

    def number(value):
        try:
            return float(value or 0)
        except (TypeError, ValueError):
            return 0.0

    config = status.get('config') if isinstance(status.get('config'), dict) else {}
    started = number(config.get('started_epoch'))
    if not started:
        services = read_json(root / 'data/watchdog_status.json').get('services')
        observed = (services.get('scheduler') or {}).get('observation') if isinstance(services, dict) else None
        if isinstance(observed, dict) and number(observed.get('pid')) == number(status.get('pid')) != 0:
            started = number(observed.get('created_epoch'))
    reasons = []
    try:
        env_mtime = (root / '.env').stat().st_mtime
    except OSError:
        env_mtime = 0.0
    if started and env_mtime > started + 1:
        reasons.append('.env 在排程器啟動後修改過（工作清單、間隔、時間窗、逾時與重試設定仍是啟動時的值）')
    changed = [name[len('src/bot/'):] if name.startswith('src/bot/') else name
               for name in scheduler_code_changes(root, status)['loaded']]
    if changed:
        reasons.append('排程器自己載入的程式在啟動後有變更：' + '、'.join(changed[:8])
                       + (f' 等 {len(changed)} 個' if len(changed) > 8 else ''))
    return reasons
