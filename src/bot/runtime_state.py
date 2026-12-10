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
SCHEDULER_PROCESS_FILES = ('src/bot/scheduler.py', 'src/bot/config.py', 'src/bot/job_process.py',
                           'src/bot/runtime_state.py', 'src/bot/model_recovery.py', 'src/bot/watch_control.py')


def scheduler_restart_reasons(root, status=None):
    """常駐排程器啟動後，有哪些變更要重啟才生效（唯讀；查不出來的項目略過）。

    子工作每次都另開程序，會讀到新的 .env 與新程式；排程器自己的工作清單、間隔、時間窗、
    逾時與重試設定只在啟動時讀一次。舊版排程器的狀態檔沒有啟動時間，這時改用看門狗
    記錄的程序建立時間（pid 要相同）。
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
    runtime = status.get('runtime') if isinstance(status.get('runtime'), dict) else {}
    files = runtime.get('files') if isinstance(runtime.get('files'), dict) else {}
    changed = []
    for name in SCHEDULER_PROCESS_FILES:
        if name not in files:
            continue
        try:
            digest = hashlib.sha256((root / name).read_bytes()).hexdigest()
        except OSError:
            digest = None
        if files[name] != digest:
            changed.append(name.rsplit('/', 1)[-1])
    if changed:
        reasons.append('排程器自己的程式在啟動後有變更：' + '、'.join(changed))
    return reasons
