"""系統匣程式：圖示外框顏色顯示整體狀態，左鍵開主視窗，右鍵選單開報告與儀表板。

    python -m bot.tray            # 或 stock-tray；要在登入的桌面執行
    pythonw -m bot.tray           # 不帶主控台視窗（登入時自動啟動用這個）

這是前台：只讀背景工作寫好的狀態檔（見 bot/tray/status.py），不登入券商、不下單。
排程器照舊在背景執行，關掉這個程式不影響資料收集。

主視窗按 X 預設收進系統匣（程式繼續執行）；視窗上的開關可以改成按 X 就結束。

執行緒：Tk 的主迴圈在主執行緒；pystray 用 run_detached 跑在自己的執行緒，選單動作一律
丟進佇列，由 Tk 這邊定時取出執行——Tk 的元件只能在建立它的執行緒操作。
"""
from __future__ import annotations

import argparse
import datetime as dt
import os
import queue
import socket
import subprocess
import sys
import time
import webbrowser
from pathlib import Path
from typing import Callable, Optional

from bot import watch_control
from bot.tray import control
from bot.tray import settings as tray_settings
from bot.tray import status as tray_status
from bot.utils import get_logger, now_tw

APP_NAME = "Stock Lab"
REFRESH_SECONDS = 15
DASHBOARD_PORT = 8501
DASHBOARD_URL = f"http://127.0.0.1:{DASHBOARD_PORT}"
DASHBOARD_START_TIMEOUT = 45.0
MUTEX_NAME = "Local\\SkyMikuStockLabTray"
LEVEL_COLOR = {tray_status.OK: "#00e676", tray_status.WARN: "#ffb300",
               tray_status.FAIL: "#ef5350", tray_status.UNKNOWN: "#8a8f98"}
ICON_FILL = "#0f3460"  # 與 Hello Streamer 的圖示同一個底色
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
EDGE_PATHS = (r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
              r"C:\Program Files\Microsoft\Edge\Application\msedge.exe")


def make_icon(level: str, size: int = 64):
    """深藍圓角方塊加白色 S（造型同 Hello Streamer）；外框顏色代表整體狀態。

    外框比 Hello Streamer 的粗：圖示在工作列只有 16 像素，細框看不出顏色。
    """
    from PIL import Image, ImageDraw, ImageFont
    image = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((2, 2, size - 3, size - 3), radius=size * 14 // 64, fill=ICON_FILL,
                           outline=LEVEL_COLOR.get(level, LEVEL_COLOR["unknown"]),
                           width=max(1, size // 8))
    try:
        font = ImageFont.truetype("segoeuib.ttf", int(size * 0.5))
    except OSError:
        font = ImageFont.load_default()
    box = draw.textbbox((0, 0), "S", font=font)
    draw.text(((size - (box[2] - box[0])) / 2 - box[0], (size - (box[3] - box[1])) / 2 - box[1]),
              "S", font=font, fill="white")
    return image


def port_open(port: int, host: str = "127.0.0.1", timeout: float = 0.4) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def acquire_single_instance() -> Optional[object]:
    """同一個桌面只跑一份；已有一份在執行時回傳 None。"""
    if sys.platform != "win32":
        return object()
    import ctypes
    handle = ctypes.windll.kernel32.CreateMutexW(None, False, MUTEX_NAME)
    if not handle or ctypes.windll.kernel32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
        return None
    return handle


class Dashboard:
    """現有的網頁儀表板：沒在執行就啟動，再用 Edge 的應用程式模式開獨立視窗。"""

    def __init__(self, root: Path, logger):
        self.root = Path(root)
        self.logger = logger
        self.process: Optional[subprocess.Popen] = None

    def running(self) -> bool:
        return port_open(DASHBOARD_PORT)

    def start(self) -> None:
        if self.running():
            return
        python = Path(sys.executable).with_name("python.exe")  # pythonw 沒有標準輸出，streamlit 會出錯
        script = Path(__file__).resolve().parents[1] / "dashboard" / "nav.py"
        log_dir = self.root / "log"
        log_dir.mkdir(parents=True, exist_ok=True)
        log = (log_dir / "tray_dashboard.log").open("ab")
        self.process = subprocess.Popen(
            [str(python if python.exists() else sys.executable), "-m", "streamlit", "run",
             str(script), "--server.address", "127.0.0.1", "--server.port", str(DASHBOARD_PORT),
             "--server.headless", "true"],
            cwd=str(self.root), stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
            env=dict(os.environ, STOCK_DASHBOARD_ROOT=str(self.root)), creationflags=_NO_WINDOW)
        self.logger.info("啟動儀表板 pid=%s", self.process.pid)

    def wait_ready(self, timeout: float = DASHBOARD_START_TIMEOUT) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.running():
                return True
            if self.process is not None and self.process.poll() is not None:
                return False
            time.sleep(0.5)
        return False

    def open_window(self) -> None:
        edge = next((p for p in EDGE_PATHS if Path(p).exists()), None)
        if edge:
            subprocess.Popen([edge, f"--app={DASHBOARD_URL}", "--window-size=1500,950"],
                             creationflags=_NO_WINDOW)
        else:
            webbrowser.open(DASHBOARD_URL)

    def stop_if_started_here(self) -> None:
        if self.process is not None and self.process.poll() is None:
            self.logger.info("結束由系統匣啟動的儀表板 pid=%s", self.process.pid)
            subprocess.run(["taskkill", "/PID", str(self.process.pid), "/T", "/F"],
                           capture_output=True, creationflags=_NO_WINDOW)


class TrayApp:
    def __init__(self, root: Path):
        import customtkinter as ctk
        self.root = Path(root)
        self.logger = get_logger("tray")
        self.settings = tray_settings.load(self.root)
        self.dashboard = Dashboard(self.root, self.logger)
        self.snapshot = tray_status.read_snapshot(self.root, now_tw())
        self.actions: "queue.Queue[Callable[[], None]]" = queue.Queue()
        ctk.set_appearance_mode("dark")
        ctk.set_default_color_theme("blue")
        self.tk = ctk.CTk()
        self.tk.withdraw()
        # pythonw 沒有標準錯誤輸出，Tk 回呼裡的例外要寫進日誌才看得到
        self.tk.report_callback_exception = lambda *exc: self.logger.error(
            "Tk 回呼發生例外", exc_info=exc)
        self.window = None
        self.icon = None
        self._icon_level = None
        self._busy = ""  # 進行中的工作，顯示在選單與視窗
        self._opening_dashboard = False
        self._managing = False  # 同時只跑一個管理動作

    def save_settings(self) -> None:
        try:
            tray_settings.save(self.root, self.settings)
        except OSError:
            self.logger.exception("儲存系統匣設定失敗")

    # ---- 開啟類動作 --------------------------------------------------------
    def open_path(self, relative: str) -> None:
        path = self.root / relative
        if not path.exists():
            self.notify(f"找不到 {relative}", "這份檔案還沒有產生。")
            return
        os.startfile(str(path))  # noqa: S606 - 開啟專案自己的報告或資料夾

    def open_dashboard(self) -> None:
        import threading
        if self._opening_dashboard:  # 啟動要幾秒，期間再按不重複啟動
            return
        self._opening_dashboard = True

        def work():
            try:
                if not self.dashboard.running():
                    self._busy = "正在啟動儀表板…"
                    self.dashboard.start()
                    if not self.dashboard.wait_ready():
                        self.actions.put(lambda: self.notify(
                            "儀表板沒有啟動成功", "請看 log/tray_dashboard.log。"))
                        return
                self.dashboard.open_window()
            except Exception:  # noqa: BLE001
                self.logger.exception("開啟儀表板失敗")
                self.actions.put(lambda: self.notify("開啟儀表板失敗", "請看 log 的 tray 紀錄。"))
            finally:
                self._busy = ""
                self._opening_dashboard = False

        threading.Thread(target=work, daemon=True).start()

    def open_dashboard_in_browser(self) -> None:
        webbrowser.open(DASHBOARD_URL)

    def notify(self, title: str, body: str) -> None:
        try:
            from bot.local_notify import show_toast
            show_toast(title, body, root=self.root)
        except Exception:  # noqa: BLE001
            self.logger.exception("通知失敗：%s", title)

    # ---- 管理動作 ----------------------------------------------------------
    def confirm(self, title: str, message: str) -> bool:
        from tkinter import messagebox
        return bool(messagebox.askyesno(title, message, parent=self.tk))

    def _run_managed(self, label: str, work: Callable[[], str]) -> None:
        """耗時的管理動作放 daemon 執行緒，結果丟回 Tk 執行緒用通知顯示。"""
        import threading
        if self._managing:
            self.notify("還有管理動作在進行", "等它結束再試。")
            return
        self._managing = True
        self._busy = label

        def run():
            try:
                result = work()
                self.actions.put(lambda: self.notify(APP_NAME, result))
            except control.ControlError as exc:
                message = str(exc)
                self.actions.put(lambda: self.notify("沒有執行", message))
            except Exception:  # noqa: BLE001
                self.logger.exception("管理動作失敗：%s", label)
                self.actions.put(lambda: self.notify("管理動作失敗", "請看 log 的 tray 紀錄。"))
            finally:
                self._busy = ""
                self._managing = False
                self.actions.put(self.refresh)

        threading.Thread(target=run, daemon=True).start()

    def collect_now(self) -> None:
        self._run_managed("正在收集資料…", lambda: control.run_collection(self.root))

    def start_scheduler(self) -> None:
        def work():
            control.start_scheduler()
            return "排程器已啟動"
        self._run_managed("正在啟動排程器…", work)

    def stop_scheduler(self) -> None:
        if not self.confirm("停止排程器", "停止後背景的收集與盯盤都會停，直到再啟動。\n"
                            "盤中停止時，盯盤會中斷。要停止嗎？"):
            return

        def work():
            control.stop_scheduler(self.root)
            return "排程器已停止"
        self._run_managed("正在停止排程器…", work)

    def restart_scheduler(self) -> None:
        if not self.confirm("重啟排程器", "盤中重啟時，盯盤會中斷到下一分鐘重新啟動。要重啟嗎？"):
            return

        def work():
            control.restart_scheduler(self.root)
            return "排程器已重啟"
        self._run_managed("正在重啟排程器…", work)

    def toggle_watch(self) -> None:
        paused = watch_control.watch_paused(self.root)  # 讀檔案本身，快照最多晚 15 秒
        if not paused:
            if not self.confirm("暫停盯盤", "暫停後不會判斷停損與獲利，也不會有提醒，"
                                "直到你恢復盯盤。要暫停嗎？"):
                return
        try:
            watch_control.set_watch_paused(self.root, not paused)
        except OSError as exc:
            self.notify("沒有執行", f"寫入控制檔失敗：{exc}")
            return
        self.refresh()

    def pause_notify(self, minutes: Optional[int]) -> None:
        now = now_tw()
        if minutes is None:
            until = now.replace(hour=23, minute=59, second=59, microsecond=0)
        else:
            until = now + dt.timedelta(minutes=minutes)
        try:
            watch_control.set_notify_pause(self.root, until)
        except OSError as exc:
            self.notify("沒有執行", f"寫入控制檔失敗：{exc}")
            return
        self.refresh()

    def resume_notify(self) -> None:
        try:
            watch_control.set_notify_pause(self.root, None)
        except OSError as exc:
            self.notify("沒有執行", f"寫入控制檔失敗：{exc}")
            return
        self.refresh()

    def toggle_kill_switch(self) -> None:
        if control.kill_switch_engaged(self.root):
            if not self.confirm("解除 Kill Switch", "解除後新進場單可以再送出。要解除嗎？"):
                return

            def work():
                control.release_kill_switch(self.root)
                return "Kill Switch 已解除"
            self._run_managed("正在解除 Kill Switch…", work)
        else:
            if not self.confirm("拉起 Kill Switch", "拉起後正式與模擬的新進場單都會被拒絕。要拉起嗎？"):
                return

            def work():
                control.engage_kill_switch(self.root)
                return "Kill Switch 已拉起"
            self._run_managed("正在拉起 Kill Switch…", work)

    def toggle_autostart(self) -> None:
        try:
            control.set_autostart(self.root, not control.autostart_enabled())
        except control.ControlError as exc:
            self.notify("沒有執行", str(exc))

    # ---- 選單 --------------------------------------------------------------
    def _post(self, fn: Callable[[], None]) -> Callable:
        """選單動作在 pystray 的執行緒觸發，轉交給 Tk 的執行緒執行。"""
        return lambda *_: self.actions.put(fn)

    def build_menu(self):
        import pystray
        from pystray import Menu, MenuItem as Item

        def items():
            snap = self.snapshot
            rows = [Item(f"{tray_status.LEVEL_LABEL[snap.level]}：{snap.headline}"[:80],
                         self._post(self.show_window), default=True)]
            if self._busy:
                rows.append(Item(self._busy, None, enabled=False))
            rows += [Item(h.line()[:80], None, enabled=False)
                     for h in list(snap.holdings) + list(snap.other_holdings)]
            rows += [
                Menu.SEPARATOR,
                Item("顯示主視窗", self._post(self.show_window)),
                Item("儀表板（獨立視窗）", self._post(self.open_dashboard)),
                Item("開啟", Menu(
                    Item("ETF 關注名單", self._post(lambda: self.open_path("data/etf_focus/latest.md"))),
                    Item("前瞻追蹤", self._post(lambda: self.open_path("data/forward_tracking/latest.md"))),
                    Item("今日摘要", self._post(lambda: self.open_path(
                        f"data/daily_research/{now_tw().date().isoformat()}/summary.txt"))),
                    Item("通知紀錄", self._post(lambda: self.open_path("data/notifications/history.jsonl"))),
                    Item("盯盤提醒紀錄", self._post(lambda: self.open_path("data/smile_watch/alerts.jsonl"))),
                    Menu.SEPARATOR,
                    Item("log 資料夾", self._post(lambda: self.open_path("log"))),
                    Item(f"儀表板連結 {DASHBOARD_URL}（用預設瀏覽器）",
                         self._post(self.open_dashboard_in_browser)),
                )),
                Item("管理", Menu(
                    Item("立即收集一次", self._post(self.collect_now)),
                    Item("排程器", Menu(
                        Item("啟動", self._post(self.start_scheduler)),
                        Item("停止", self._post(self.stop_scheduler)),
                        Item("重啟", self._post(self.restart_scheduler)),
                    )),
                    Item("盯盤（實際持股提醒）", self._post(self.toggle_watch),
                         checked=lambda _item: not self.snapshot.watch_paused),
                    Item("盯盤通知", Menu(
                        Item("暫停 1 小時", self._post(lambda: self.pause_notify(60))),
                        Item("暫停到今天結束", self._post(lambda: self.pause_notify(None))),
                        Item("恢復通知", self._post(self.resume_notify),
                             enabled=lambda _item: bool(self.snapshot.notify_paused_until)),
                    )),
                    Item("Kill Switch", self._post(self.toggle_kill_switch),
                         checked=lambda _item: bool(self.snapshot.kill_switch)),
                    Item("登入時自動啟動", self._post(self.toggle_autostart),
                         checked=lambda _item: control.autostart_enabled()),
                )),
                Menu.SEPARATOR,
                Item("重新整理", self._post(self.refresh)),
                Item("結束系統匣（背景照常執行）", self._post(self.quit)),
            ]
            return rows

        return pystray.Menu(items)

    # ---- 主視窗 ------------------------------------------------------------
    def show_window(self) -> None:
        from bot.tray.window import StatusWindow
        if self.window is None:
            self.window = StatusWindow(self)
            self._set_window_icon()
        self.refresh()
        self.window.show()

    def _set_window_icon(self) -> None:
        """標題列與工作列用和系統匣同一個圖示（customtkinter 預設是它自己的）。"""
        try:
            path = tray_settings.settings_path(self.root).with_name("icon.ico")
            path.parent.mkdir(parents=True, exist_ok=True)
            make_icon(tray_status.OK, 256).save(path, format="ICO",
                                                sizes=[(16, 16), (32, 32), (48, 48), (256, 256)])
            self.tk.iconbitmap(str(path))
        except Exception:  # noqa: BLE001
            self.logger.exception("設定視窗圖示失敗")

    # ---- 更新 --------------------------------------------------------------
    def refresh(self) -> None:
        try:
            self.snapshot = tray_status.read_snapshot(self.root, now_tw())
        except Exception:  # noqa: BLE001
            self.logger.exception("讀取狀態失敗")
            return
        if self.icon is not None:
            if self.snapshot.level != self._icon_level:
                self._icon_level = self.snapshot.level
                self.icon.icon = make_icon(self.snapshot.level)
            self.icon.title = self.snapshot.tooltip()
            self.icon.update_menu()
        if self.window is not None and self.window.visible:
            self.window.render(self.snapshot)

    def _tick(self) -> None:
        self.refresh()
        self.tk.after(REFRESH_SECONDS * 1000, self._tick)

    def _drain(self) -> None:
        while True:
            try:
                action = self.actions.get_nowait()
            except queue.Empty:
                break
            try:
                action()
            except Exception:  # noqa: BLE001
                self.logger.exception("選單動作失敗")
        self.tk.after(100, self._drain)

    def quit(self) -> None:
        self.logger.info("結束系統匣")
        try:
            if self.icon is not None:
                self.icon.stop()
        finally:
            self.dashboard.stop_if_started_here()
            self.tk.quit()

    def run(self) -> int:
        import pystray
        self._icon_level = self.snapshot.level
        self.icon = pystray.Icon("stock-lab", make_icon(self.snapshot.level),
                                 self.snapshot.tooltip(), self.build_menu())
        self.icon.run_detached()
        self.logger.info("系統匣啟動（root=%s）", self.root)
        self.tk.after(100, self._drain)
        self.tk.after(REFRESH_SECONDS * 1000, self._tick)
        try:
            self.tk.mainloop()
        finally:
            try:
                self.icon.stop()
            except Exception:  # noqa: BLE001
                pass
        return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Stock Lab 系統匣（前台顯示與管理）")
    parser.add_argument("--root", type=Path,
                        default=Path(__file__).resolve().parents[3], help="專案根目錄")
    parser.add_argument("--show", action="store_true", help="啟動後直接打開主視窗")
    args = parser.parse_args(argv)
    if acquire_single_instance() is None:
        print("Stock Lab 系統匣已經在執行。")
        return 0
    root = args.root.resolve()
    # 登入時由 Run 機碼啟動，工作目錄不是專案根目錄，而日誌（log/）是相對路徑
    os.chdir(root)
    app = TrayApp(root)
    if args.show:
        app.actions.put(app.show_window)
    return app.run()


if __name__ == "__main__":
    raise SystemExit(main())
