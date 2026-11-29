"""Desktop interface for the SPRD-U2S tester."""

from __future__ import annotations

import argparse
from datetime import datetime
import json
import os
import re
import sys
from threading import Lock
import tkinter as tk
from pathlib import Path
from queue import Empty, Queue
from tkinter import messagebox, ttk
from tkinter.scrolledtext import ScrolledText


HERE = Path(__file__).resolve().parent
ANSI_ESCAPE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\a]*(?:\a|\x1b\\))")
OUTPUT_EVENTS = {"flash_output", "log_output", "u2s_log", "shell_output"}


def enable_windows_dpi():
    """Call before Tk creates a window, so Windows does not stretch a 96-DPI bitmap."""
    if os.name != "nt":
        return
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    try:
        set_context = user32.SetProcessDpiAwarenessContext
    except AttributeError:
        user32.SetProcessDPIAware()
    else:
        set_context.argtypes = (ctypes.c_void_p,)
        set_context.restype = wintypes.BOOL
        # System DPI lets Tk size its widgets once and keeps them consistent
        # on builds where Tk does not relayout for a monitor's DPI change.
        set_context(ctypes.c_void_p(-2))  # DPI_AWARENESS_CONTEXT_SYSTEM_AWARE


def layout_pixels(window):
    factor = window.winfo_fpixels("1i") / 96
    return lambda value: round(value * factor)


def work_area(window):
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        # The initial window is placed on the primary display by Windows.
        area = wintypes.RECT()
        get_area = ctypes.WinDLL("user32").SystemParametersInfoW
        get_area.argtypes = (wintypes.UINT, wintypes.UINT, ctypes.c_void_p, wintypes.UINT)
        get_area.restype = wintypes.BOOL
        if get_area(0x0030, 0, ctypes.byref(area), 0):  # SPI_GETWORKAREA
            return area.left, area.top, area.right, area.bottom
    return 0, 0, window.winfo_screenwidth(), window.winfo_screenheight()


def wrapping_label(parent, pixels, **options):
    label = ttk.Label(parent, wraplength=0, **options)

    def fit(event):
        width = max(1, event.width - pixels(4))
        if int(label.cget("wraplength")) != width:
            label.configure(wraplength=width)

    label.bind("<Configure>", fit)
    return label


def as_text(value) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value)


def display_text(value) -> str:
    return ANSI_ESCAPE.sub("", as_text(value)).replace("\r\n", "\n").replace("\r", "\n")


class Transcript(ttk.Frame):
    """A bounded display; the recorder keeps the complete serial stream."""

    def __init__(self, parent, pixels, *, command=None, placeholder="发送", label="", info=None):
        super().__init__(parent, padding=pixels(12))
        self.columnconfigure(0, weight=1)
        self.rowconfigure(1, weight=1)
        self.info = info if info is not None else tk.StringVar(value=label)
        wrapping_label(self, pixels, textvariable=self.info).grid(
            row=0, column=0, sticky="ew", pady=(0, pixels(8))
        )
        self.output = ScrolledText(
            self, width=76, height=21, wrap="word", state="disabled",
            font=("Consolas", 10), padx=pixels(9), pady=pixels(7),
        )
        self.output.grid(row=1, column=0, sticky="nsew")
        self.widgets = ()
        if command is not None:
            bar = ttk.Frame(self)
            bar.grid(row=2, column=0, sticky="ew", pady=(pixels(8), 0))
            bar.columnconfigure(0, weight=1)
            self.command = tk.StringVar()
            self.entry = ttk.Entry(bar, textvariable=self.command)
            self.entry.grid(row=0, column=0, sticky="ew", padx=(0, pixels(8)))

            def submit(_event=None):
                # Read once and submit that exact text; never silently rewrite it.
                value = self.command.get()
                if value.strip() and self.entry.instate(("!disabled",)) and command(value):
                    self.command.set("")
                return "break"

            self.entry.bind("<Return>", submit)
            send = ttk.Button(bar, text=placeholder, command=submit)
            send.grid(row=0, column=1)
            self.widgets = (self.entry, send)
            self.enable(False)

    def enable(self, available: bool):
        for item in self.widgets:
            item.state(("!disabled" if available else "disabled",))

    def append(self, value, *, new_line=False):
        value = display_text(value)
        if not value:
            return
        box = self.output
        keep_scrolling = box.yview()[1] >= 0.998
        box.configure(state="normal")
        if new_line and not box.index("end-1c").endswith(".0"):
            box.insert("end", "\n")
        box.insert("end", value)
        line_count = int(box.index("end-1c").split(".")[0])
        if line_count > 5500:
            box.delete("1.0", f"{line_count - 5000}.0")
        box.configure(state="disabled")
        if keep_scrolling:
            box.see("end")


class TesterWindow:
    """Render the tester state; device I/O lives in the backend."""

    def __init__(self, window: tk.Tk, events: Queue):
        self.window = window
        self.events = events
        self.backend = None
        self.closing = False
        self.flash_ready = False
        self.cradle_ready = False
        self.shell_ready = False
        self.reboot_pending = False
        self.status = tk.StringVar(value="准备检测 U2S")
        self.recording = tk.StringVar(value="等待建立日志存档")
        self.cradle_state = tk.StringVar(value="等待设备确认续期")
        self.last_pet = tk.StringVar(value="尚未收到摇篮驱动的续期确认")
        self.auto_pet = tk.BooleanVar(value=True)
        self.pixels = px = layout_pixels(window)

        window.title("SPRD-U2S-TESTER")
        left, top, right, bottom = work_area(window)
        screen_w, screen_h = right - left, bottom - top
        width = min(px(940), round(screen_w * 0.92))
        height = min(px(630), round(screen_h * 0.90))
        window.minsize(min(px(640), width), min(px(410), height))
        x = left + (screen_w - width) // 2
        y = top + (screen_h - height) // 2
        window.geometry(f"{width}x{height}{x:+d}{y:+d}")
        window.protocol("WM_DELETE_WINDOW", self.close)
        frame = ttk.Frame(window, padding=(px(14), px(12)))
        frame.pack(fill="both", expand=True)
        ttk.Label(frame, text="SPRD-U2S-TESTER", font=("Segoe UI", 16, "bold")).pack(
            anchor="w", pady=(0, px(6))
        )
        wrapping_label(frame, px, textvariable=self.status).pack(
            fill="x", pady=(0, px(10))
        )
        ttk.Style(window).configure("Tester.TNotebook.Tab", padding=(px(9), px(4)))
        self.tabs = ttk.Notebook(frame, style="Tester.TNotebook")
        self.tabs.pack(fill="both", expand=True)
        self.flash = Transcript(self.tabs, px, command=self.send_fdl, label="等待连接 FDL2")
        self.logs = Transcript(self.tabs, px, info=self.recording)
        self.cradle = self._build_cradle()
        self.shell = Transcript(self.tabs, px, command=self.send_shell, label="等待 U2S Shell 可用")
        self.tabs.add(self.flash, text="1  FDL2")
        self.tabs.add(self.logs, text="2  U2S 日志")
        self.tabs.add(self.cradle, text="3  摇篮")
        self.tabs.add(self.shell, text="4  U2S Shell")
        self.window.after(25, self._drain_events)

    def _build_cradle(self):
        px = self.pixels
        page = ttk.Frame(self.tabs, padding=px(18))
        wrapping_label(page, px, textvariable=self.cradle_state, font=("Segoe UI", 13, "bold")).pack(
            fill="x", pady=(0, px(8))
        )
        wrapping_label(page, px, textvariable=self.last_pet).pack(fill="x", pady=(0, px(14)))
        ttk.Checkbutton(
            page, text="自动摇晃摇篮", variable=self.auto_pet, command=self.set_auto_pet,
        ).pack(anchor="w", pady=(0, px(10)))
        self.restart = ttk.Button(page, text="立即重启", command=self.reboot)
        self.restart.state(("disabled",))
        self.restart.pack(anchor="w")
        return page

    def attach(self, backend):
        self.backend = backend
        if self._request("start"):
            self.status.set("正在检测 U2S")

    def _request(self, method, *args):
        if self.backend is None or self.closing:
            return False
        try:
            result = getattr(self.backend, method)(*args)
        except (OSError, RuntimeError, ValueError) as exc:
            self.status.set(str(exc))
            return False
        if result is False:
            self.status.set("当前连接状态无法执行此操作")
            return False
        return True

    def send_fdl(self, value):
        if not self.flash_ready:
            return False
        if not self._request("send_fdl", value):
            return False
        self.flash_ready = False
        self.flash.enable(False)
        return True

    def send_shell(self, value):
        if not self.shell_ready:
            return False
        return self._request("send_shell", value)

    def set_auto_pet(self):
        enabled = self.auto_pet.get()
        if not self._request("set_auto_pet", enabled):
            self.auto_pet.set(not enabled)

    def reboot(self):
        if self.cradle_ready and not self.reboot_pending and self._request("reboot"):
            self.reboot_pending = True
            self.status.set("已请求设备重启，等待 U2S 确认")
            self.restart.state(("disabled",))

    def close(self):
        if self.closing:
            return
        self.closing = True
        self.window.destroy()

    def _switch(self, target):
        if self.tabs.select() != str(target):
            self.tabs.select(target)

    def _cradle_online(self, ready):
        changed = self.cradle_ready != ready
        self.cradle_ready = ready
        if not ready:
            self.reboot_pending = False
        self.cradle_state.set("摇篮在线" if ready else "等待设备确认续期")
        self.restart.state(("!disabled" if ready and not self.reboot_pending else "disabled",))
        if changed and ready and not self.shell_ready:
            self._switch(self.cradle)
        if changed and not ready:
            self.last_pet.set("尚未收到摇篮驱动的续期确认")

    def _shell_online(self, ready):
        changed = self.shell_ready != ready
        self.shell_ready = ready
        self.shell.enable(ready)
        self.shell.info.set("U2S Shell 已连接" if ready else "等待 U2S Shell 可用")
        if changed and ready:
            self._switch(self.shell)
        elif changed and self.tabs.select() == str(self.shell):
            self._switch(self.cradle if self.cradle_ready else self.logs)

    def apply_event(self, event, **data):
        """Run on the Tk thread. The controller may publish from any thread."""
        value = data.get("text", data.get("message", ""))
        if event == "phase":
            phase = data["phase"]
            if phase in {"flash", "kick", "direct", "fdl2"}:
                self.flash_ready = phase == "fdl2"
                self.flash.enable(self.flash_ready)
                self._shell_online(False)
                self._cradle_online(False)
                self._switch(self.flash)
                self.flash.info.set(value or ("FDL2 已连接" if self.flash_ready else "正在连接 FDL2"))
            elif phase in {"log", "u2s"}:
                self.flash_ready = False
                self.flash.enable(False)
                self._shell_online(False)
                self._cradle_online(False)
                self._switch(self.logs)
            elif phase == "stopped":
                self.flash_ready = False
                self.flash.enable(False)
                self._shell_online(False)
                self._cradle_online(False)
            if value:
                self.status.set(value)
        elif event in {"status", "error"}:
            self.status.set(value)
        elif event == "flash_state":
            state = data["state"]
            if state == "connecting":
                self.apply_event("phase", phase=data["mode"], text=value)
            elif state == "ready":
                self.apply_event("phase", phase="fdl2", text=value)
            elif state in {"exited", "error", "stopped"}:
                self.flash_ready = False
                self.flash.enable(False)
                self.flash.info.set(value)
                if value:
                    self.status.set(value)
        elif event == "flash_command":
            parts = data["command"].split(maxsplit=1)
            if parts and parts[0].casefold() == "reset":
                self.flash_ready = False
                self.flash.enable(False)
                self.status.set("已核对并发送 reset，等待 FDL2 完成退出")
        elif event == "flash_output":
            self.flash.append(value)
        elif event in {"log_output", "u2s_log"}:
            self.logs.append(value)
            if data.get("path"):
                self.recording.set(f"存档：{data['path']}")
        elif event == "log_path":
            self.recording.set(f"存档：{data.get('path', value)}")
        elif event == "u2s_state":
            state = data["state"]
            if state in {"waiting", "connected"}:
                self.apply_event("phase", phase="log", text=value)
                if data.get("path"):
                    self.recording.set(f"存档：{data['path']}")
                elif state == "waiting":
                    self.recording.set("等待建立日志存档")
            elif state in {"disconnected", "error", "stopped"}:
                self._shell_online(False)
                self._cradle_online(False)
                if value:
                    self.status.set(value)
        elif event == "cradle_state":
            state = data.get("state")
            if "auto" in data:
                self.auto_pet.set(bool(data["auto"]))
            if state in {"ready", "error", "unavailable"}:
                self.reboot_pending = False
            self._cradle_online(bool(data.get("ready", state == "ready")))
            if value:
                self.cradle_state.set(value)
        elif event == "cradle_pet":
            self._cradle_online(True)
            response = value or "摇篮驱动已确认续期"
            if data.get("ack_at") is not None:
                stamp = datetime.fromtimestamp(data["ack_at"]).strftime("%H:%M:%S")
                response = f"{stamp}  {response}"
            self.last_pet.set(response)
        elif event == "shell_state":
            state = data.get("state")
            if state == "rebooting":
                self.shell.enable(False)
            else:
                self._shell_online(bool(data.get("ready", state == "ready")))
            if value and state in {"ready", "rebooting"}:
                self.status.set(value)
            if value:
                self.shell.info.set(value)
        elif event == "shell_output":
            self.shell.append(value, new_line=data.get("new_session", False))

    def _drain_events(self):
        if self.closing:
            return
        pending_output = []

        def show_pending():
            if pending_output:
                name, first = pending_output[0]
                data = dict(first)
                data["text"] = "".join(as_text(item.get("text", "")) for _, item in pending_output)
                self.apply_event(name, **data)
                pending_output.clear()

        for _ in range(250):
            try:
                name, data = self.events.get_nowait()
            except Empty:
                break
            if name in OUTPUT_EVENTS:
                if pending_output and (
                    name != pending_output[0][0] or data.get("path") != pending_output[0][1].get("path")
                    or data.get("new_session")
                ):
                    show_pending()
                pending_output.append((name, data))
            else:
                show_pending()
                self.apply_event(name, **data)
        show_pending()
        self.window.after(25, self._drain_events)


def run_stdio(tool_dir, key_path, source, output, mode="auto"):
    from session import TesterSession

    lock = Lock()

    def emit(kind, **data):
        with lock:
            print(json.dumps({"kind": kind, **data}, ensure_ascii=True), file=output, flush=True)

    backend = TesterSession(tool_dir=tool_dir, key_path=key_path, emit=emit)
    try:
        backend.start(mode=mode)
        actions = {
            "fdl": (backend.send_fdl, "command", str),
            "shell": (backend.send_shell, "command", str),
            "auto_pet": (backend.set_auto_pet, "enabled", bool),
            "reboot": (backend.reboot, None, None),
            "phase": (lambda: backend.phase, None, None),
        }
        for line in source:
            action = None
            request_id = None
            try:
                request = json.loads(line)
                if not isinstance(request, dict):
                    raise ValueError("Expected a JSON object")
                request_id = request.get("id")
                action = request.get("action")
                if action == "stop":
                    break
                if not isinstance(action, str) or action not in actions:
                    raise ValueError("Unknown action")
                callback, key, expected = actions[action]
                if key is not None and not isinstance(request.get(key), expected):
                    raise ValueError(f"Invalid or missing {key}")
                result = callback() if key is None else callback(request[key])
                emit("request", id=request_id, action=action, accepted=result is not False, phase=backend.phase)
            except (OSError, RuntimeError, ValueError) as error:
                emit("request", id=request_id, action=action, accepted=False, message=str(error))
    finally:
        backend.stop()
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    known_tool_dir = Path.home() / "Downloads" / "华强北安卓手表" / "8541e" / "vp19-0313"
    default_tool_dir = next((p for p in (HERE, HERE.parent, known_tool_dir)
                             if (p / "SPRDClientCore.exe").is_file()), known_tool_dir)
    parser.add_argument("--tool-dir", type=Path, default=os.getenv("SPRD_U2S_TOOL_DIR") or default_tool_dir)
    parser.add_argument("--u2s-key", type=Path)
    parser.add_argument("--stdio", action="store_true", help="headless mode with JSON commands and events")
    parser.add_argument("--start-mode", choices=("auto", "direct", "kick", "u2s"), default="auto",
                        help="initial connection mode with --stdio")
    args = parser.parse_args(argv)
    if args.stdio:
        try:
            return run_stdio(args.tool_dir.resolve(), args.u2s_key, sys.stdin, sys.stdout, args.start_mode)
        except (OSError, RuntimeError, ValueError) as error:
            print(str(error), file=sys.stderr)
            return 1

    enable_windows_dpi()
    window = tk.Tk()
    try:
        from session import TesterSession

        events = Queue()

        def emit(event, **data):
            events.put((event, data))

        backend = TesterSession(tool_dir=args.tool_dir.resolve(), key_path=args.u2s_key, emit=emit)
    except (ImportError, OSError, ValueError) as exc:
        window.withdraw()
        messagebox.showerror("SPRD-U2S-TESTER", str(exc), parent=window)
        window.destroy()
        return 1
    try:
        view = TesterWindow(window, events)
        window.after_idle(view.attach, backend)
        window.mainloop()
    finally:
        backend.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
