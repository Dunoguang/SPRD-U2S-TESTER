"""FDL2 sessions driven through a private native Windows console."""

from __future__ import annotations

from contextlib import ExitStack
from dataclasses import dataclass
import json
import os
from pathlib import Path
from queue import Empty, Queue
import subprocess
import sys
from threading import Event, Lock, Thread, current_thread
import time


FDL_ARGS = ("fdl", "1", "0x5000", "fdl", "2", "0x9efffe00")
DIRECT_ARGS = ("--timeout", "90", *FDL_ARGS)
KICK_ARGS = ("--timeout", "10", "--kick", *FDL_ARGS)
PROMPT = "Fdl2 :"
EXIT_PROMPT = "the program has exited. press any key to close this window"
VK_PACKET = 0xE7
LEADING_CELL = 0x0100
TRAILING_CELL = 0x0200


def u2s_ports():
    """Read current enumeration without opening any serial port."""
    import winreg

    ports = {}
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"HARDWARE\DEVICEMAP\SERIALCOMM") as key:
            for index in range(winreg.QueryInfoKey(key)[1]):
                try:
                    name, port, _ = winreg.EnumValue(key, index)
                except OSError:
                    continue
                if isinstance(port, str) and "sprd" in name.casefold():
                    ports[port.upper()] = name
    except FileNotFoundError:
        pass
    return ports


def _validate(command):
    if (not isinstance(command, str) or not command or len(command) > 512
            or command != command.strip() or not command.isprintable()
            or any(ord(c) > 0xFFFF for c in command)):
        raise ValueError("请输入不超过 512 个常用字符、无首尾空格的单行命令（支持中文路径）")
    return command


def _console_startup():
    if os.name != "nt":
        raise OSError("SPRDClientCore 需要 Windows 控制台")
    startup = subprocess.STARTUPINFO()
    startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    startup.wShowWindow = subprocess.SW_HIDE
    return {"startupinfo": startup, "creationflags": subprocess.CREATE_NEW_CONSOLE}


class FlashSession:
    """One SPRDClientCore owner. Works without Tk or the caller's console."""

    def __init__(self, tool_dir, emit):
        self.tool_dir = Path(tool_dir).resolve()
        self.emit = emit
        self._lock = Lock()
        self._worker = None
        self._reader = None
        self._ready = False
        self._stopping = False

    def start(self, mode="auto", port=None):
        if mode not in {"auto", "direct", "kick"}:
            raise ValueError(f"Unknown FDL2 mode: {mode}")
        with self._lock:
            if self._worker is not None:
                return False
            missing = [name for name in ("SPRDClientCore.exe", "1", "2")
                       if not (self.tool_dir / name).is_file()]
            if missing:
                raise FileNotFoundError(f"工具目录缺少 {', '.join(missing)}（{self.tool_dir}）")
            python = Path(sys.executable)
            if python.name.casefold() == "pythonw.exe":
                python = python.with_name("python.exe")
            worker = subprocess.Popen(
                [str(python), "-u", str(Path(__file__).resolve()), "--console-worker",
                 str(self.tool_dir), mode, (port or "").upper()],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, encoding="utf-8", errors="replace", **_console_startup(),
            )
            self._worker, self._stopping, self._ready = worker, False, False
            self._reader = Thread(target=self._read, args=(worker,), name="fdl2-events", daemon=True)
            self._reader.start()
        return True

    def _read(self, worker):
        terminal = None
        try:
            for line in worker.stdout:
                try:
                    event = json.loads(line)
                    kind = event.pop("kind")
                except (ValueError, KeyError, AttributeError, TypeError):
                    self.emit("flash_output", text=line)
                    continue
                if kind == "flash_state":
                    if event["state"] in {"exited", "error", "stopped"}:
                        terminal = event
                        with self._lock:
                            self._ready = False
                            if not worker.stdin.closed:
                                try:
                                    worker.stdin.close()
                                except BrokenPipeError:
                                    pass
                        continue  # Release process ownership before announcing its exit.
                    with self._lock:
                        self._ready = event["state"] == "ready" and not self._stopping
                self.emit(kind, **event)
        finally:
            worker.stdout.close()
            code = worker.wait()
            with self._lock:
                if not worker.stdin.closed:
                    worker.stdin.close()
                stopped = self._stopping
                self._worker = None
                self._reader = None
                self._ready = False
            if stopped:
                terminal = {"state": "stopped", "message": "FDL2 已停止", "reboot": False}
            elif terminal is None:
                terminal = {"state": "error", "message": f"FDL2 终端进程退出 ({code})", "reboot": False}
            self.emit("flash_state", **terminal)

    def send(self, command):
        """Queue one exact command. flash_command confirms Enter was written."""
        command = _validate(command)
        with self._lock:
            if not self._ready or self._worker is None:
                return False
            self._ready = False
            try:
                self._worker.stdin.write(json.dumps(command) + "\n")
                self._worker.stdin.flush()
            except (BrokenPipeError, ValueError):
                return False
            return True

    def stop(self):
        with self._lock:
            worker, reader = self._worker, self._reader
            if worker is None or self._stopping:
                return
            self._stopping = True
            self._ready = False
            try:
                worker.stdin.close()  # Helper owns and reaps only its own client.
            except BrokenPipeError:
                pass
        if reader is not current_thread():
            reader.join()


@dataclass(frozen=True)
class Screen:
    width: int
    height: int
    x: int
    y: int
    top: int
    rows: tuple[str, ...]
    starts_wide: tuple[bool, ...] = ()

    @property
    def cursor(self):
        return self.width, self.height, self.x, self.y

    @property
    def line(self):
        return self.rows[-1]

    def transcript(self, previous):
        if previous is None or previous.width != self.width or not self.top <= previous.y <= self.y:
            return "\n".join((*map(str.rstrip, self.rows[:-1]), self.line))
        index = previous.y - self.top
        if self.y == self.height - 1 and index > 0:
            # At the bottom the viewport scrolls but the hardware cursor can stay
            # at the same coordinates. Align prior completed rows before taking
            # the new transcript suffix.
            for back in range(index + 1):
                end = index - back
                count = min(end, len(previous.rows) - 1)
                if count and self.rows[end - count:end] == previous.rows[-1 - count:-1]:
                    index = end
                    break
            else:
                if previous.y == self.y and self.rows != previous.rows:
                    index = 0
        rows = self.rows[index:]
        if not rows:
            return ""
        first = rows[0].rstrip() if len(rows) > 1 else rows[0]
        first = first[len(previous.line):] if first.startswith(previous.line) else "\n" + first
        return "\n".join((first, *map(str.rstrip, rows[1:-1]), self.line)) if len(rows) > 1 else first


class _NativeConsole:
    """Read/write the console allocated for this helper, never an existing console."""

    def __init__(self, stack):
        import ctypes as c
        from ctypes import wintypes as w
        import msvcrt

        self.c, self.w = c, w
        self.k = k = c.WinDLL("kernel32", use_last_error=True)
        user32 = c.WinDLL("user32", use_last_error=True)

        class Coord(c.Structure):
            _fields_ = [("x", w.SHORT), ("y", w.SHORT)]

        class Rect(c.Structure):
            _fields_ = [(name, w.SHORT) for name in ("left", "top", "right", "bottom")]

        class ScreenInfo(c.Structure):
            _fields_ = [("size", Coord), ("cursor", Coord), ("attrs", w.WORD),
                        ("window", Rect), ("max_size", Coord)]

        class Cell(c.Structure):
            _fields_ = [("char", w.WCHAR), ("attrs", w.WORD)]

        class Key(c.Structure):
            _fields_ = [("down", w.BOOL), ("repeat", w.WORD), ("vkey", w.WORD),
                        ("scan", w.WORD), ("char", w.WCHAR), ("state", w.DWORD)]

        class Input(c.Union):
            _fields_ = [("key", Key), ("padding", w.DWORD * 4)]

        class Record(c.Structure):
            _fields_ = [("kind", w.WORD), ("event", Input)]

        self.Coord, self.Rect, self.Info, self.Cell = Coord, Rect, ScreenInfo, Cell
        self.Key, self.Input, self.Record = Key, Input, Record

        def sig(lib, name, result, *args):
            func = getattr(lib, name)
            func.restype, func.argtypes = result, args
            return func

        sig(k, "CreateFileW", w.HANDLE, w.LPCWSTR, w.DWORD, w.DWORD, c.c_void_p,
            w.DWORD, w.DWORD, w.HANDLE)
        sig(k, "CloseHandle", w.BOOL, w.HANDLE)
        sig(k, "GetConsoleScreenBufferInfo", w.BOOL, w.HANDLE, c.POINTER(ScreenInfo))
        sig(k, "ReadConsoleOutputW", w.BOOL, w.HANDLE, c.POINTER(Cell), Coord, Coord, c.POINTER(Rect))
        sig(k, "WriteConsoleW", w.BOOL, w.HANDLE, w.LPCWSTR, w.DWORD, c.POINTER(w.DWORD), c.c_void_p)
        sig(k, "WriteConsoleInputW", w.BOOL, w.HANDLE, c.POINTER(Record), w.DWORD, c.POINTER(w.DWORD))
        sig(k, "PeekConsoleInputW", w.BOOL, w.HANDLE, c.POINTER(Record), w.DWORD, c.POINTER(w.DWORD))
        self.vk_key = sig(user32, "VkKeyScanW", w.SHORT, w.WCHAR)
        self.scan_key = sig(user32, "MapVirtualKeyW", w.UINT, w.UINT, w.UINT)

        def open_console(name, flags, mode):
            handle = k.CreateFileW(name, 0xC0000000, 3, None, 3, 0, None)
            if handle == c.c_void_p(-1).value:
                raise c.WinError(c.get_last_error())
            try:
                fd = msvcrt.open_osfhandle(handle, flags | os.O_BINARY)
            except OSError:
                k.CloseHandle(handle)
                raise
            return handle, stack.enter_context(os.fdopen(fd, mode, buffering=0))

        self.in_handle, self.stdin = open_console("CONIN$", os.O_RDONLY, "rb")
        self.out_handle, self.stdout = open_console("CONOUT$", os.O_WRONLY, "wb")

    def _check(self, success):
        if not success:
            raise self.c.WinError(self.c.get_last_error())

    def snapshot(self, row_count=64, previous=None):
        c = self.c
        for _ in range(3):
            info = self.Info()
            self._check(self.k.GetConsoleScreenBufferInfo(self.out_handle, c.byref(info)))
            width, height, x, y = info.size.x, info.size.y, info.cursor.x, info.cursor.y
            count = row_count
            if previous is not None and previous.width == width and previous.height == height:
                if previous.y <= y < height - 1:
                    # During a quiet prompt, don't read and decode 64 rows every poll.
                    count = min(row_count, max(3, y - previous.y + 1))
            top = max(0, y + 1 - count)
            rows = y + 1 - top
            cells = (self.Cell * (width * rows))()
            area = self.Rect(0, top, width - 1, y)
            self._check(self.k.ReadConsoleOutputW(self.out_handle, cells, self.Coord(width, rows),
                                                   self.Coord(0, 0), c.byref(area)))
            current = self.Info()
            self._check(self.k.GetConsoleScreenBufferInfo(self.out_handle, c.byref(current)))
            if (width, height, x, y) == (current.size.x, current.size.y, current.cursor.x, current.cursor.y):
                lines = tuple(
                    "".join(cell.char for cell in cells[i * width:i * width + (x if i == rows - 1 else width)]
                            if not cell.attrs & TRAILING_CELL)
                    for i in range(rows)
                )
                starts_wide = tuple(bool(cells[i * width].attrs & LEADING_CELL) for i in range(rows))
                return Screen(width, height, x, y, top, lines, starts_wide)
        return None

    def mark_start(self):
        # Keep an earlier run's exit prompt outside the active tail.
        boundary = "\r\n\r\n\r\n"
        written = self.w.DWORD()
        self._check(self.k.WriteConsoleW(self.out_handle, boundary, len(boundary), self.c.byref(written), None))
        if written.value != len(boundary):
            raise RuntimeError("控制台会话标记写入不完整")

    def send_keys(self, chars):
        count = self.w.DWORD()
        pending = (self.Record * 256)()
        self._check(self.k.PeekConsoleInputW(self.in_handle, pending, len(pending), self.c.byref(count)))
        if count.value == len(pending) or any(r.kind == 1 and r.event.key.down for r in pending[:count.value]):
            raise RuntimeError("控制台仍有待处理按键，未再输入")
        records = []
        for char in chars:
            mapped = 0x0D if char == "\r" else (self.vk_key(char) if char.isascii() else -1)
            if mapped == -1:
                vkey, scan, state = VK_PACKET, 0, 0
            else:
                vkey, modifiers = mapped & 255, mapped >> 8
                scan = self.scan_key(vkey, 0)
                state = (0x10 if modifiers & 1 else 0) | (0x08 if modifiers & 2 else 0) | (0x02 if modifiers & 4 else 0)
            for down in (True, False):
                records.append(self.Record(1, self.Input(key=self.Key(down, 1, vkey, scan, char, state))))
        batch = (self.Record * len(records))(*records)
        self._check(self.k.WriteConsoleInputW(self.in_handle, batch, len(batch), self.c.byref(count)))
        if count.value != len(batch):
            raise RuntimeError("控制台按键写入不完整")


def _echo_rows(anchor, command):
    # Every BMP character uses at most two cells. A wide glyph can also
    # leave one empty cell at the end of a wrapped row.
    cells = anchor.x + len(command) + sum(not char.isascii() for char in command)
    if not command.isascii():
        return 1 + max(0, (cells - 1) // max(1, anchor.width - 1))
    return 1 + cells // anchor.width


def _matches(screen, anchor, command):
    if screen is None:
        return False
    width, height, x, y = anchor.cursor
    if (screen.width, screen.height) != (width, height) or not screen.top <= y <= screen.y:
        return False
    start = y - screen.top
    if command.isascii():
        expected_row, expected_x = divmod(x + len(command), width)
        return ((screen.x, screen.y) == (expected_x, y + expected_row)
                and "".join(screen.rows[start:]) == anchor.line + command)
    if screen.y - y >= _echo_rows(anchor, command):
        return False
    expected = anchor.line + command
    for i in range(start, len(screen.rows)):
        row = screen.rows[i]
        if (not expected.startswith(row) and row.endswith(" ")
                and i + 1 < len(screen.starts_wide) and screen.starts_wide[i + 1]):
            # Ignore only the final empty cell left when a wide character
            # wraps. A space that is part of the command still matches above.
            row = row[:-1]
        if not expected.startswith(row):
            return False
        expected = expected[len(row):]
    return not expected


def _exit_prompt(screen):
    if screen is None:
        return False
    expected = "".join(EXIT_PROMPT.split())
    return any(
        "".join("".join(screen.rows[-i:]).casefold().split()).removesuffix(".") == expected
        for i in range(1, min(3, len(screen.rows)) + 1)
    )


def _run_client(argv, tool_dir, mode, commands, stop, emit, on_tick=lambda: None):
    with ExitStack() as stack:
        console = _NativeConsole(stack)
        console.mark_start()
        origin = console.snapshot()
        dotnet_root = tool_dir / "runtime" / "dotnet"
        env = None
        if (dotnet_root / "dotnet.exe").is_file():
            env = {**os.environ, "DOTNET_ROOT_X64": str(dotnet_root)}
        client = subprocess.Popen(argv, cwd=tool_dir, stdin=console.stdin,
                                  stdout=console.stdout, stderr=console.stdout, env=env)

        def reap():
            if client.poll() is None:
                client.kill()
            client.wait()

        stack.callback(reap)
        recent = origin
        submitted = None
        probe_tail = ""
        at_prompt = reached = answered = reset = found_port = False
        while True:
            if not reached:
                on_tick()
            if stop.is_set():
                break
            status = client.poll()
            screen = console.snapshot(previous=recent)
            if screen is not None:
                output = screen.transcript(recent)
                if output:
                    emit("flash_output", text=output)
                    probe_tail = "".join((probe_tail + output).split())[-64:]
                    found_port |= "找到端口" in probe_tail
                recent = screen
            if status is not None:
                return status, reached, answered, reset, found_port
            if _exit_prompt(screen) and not answered:
                console.send_keys("\r")
                answered = True
                at_prompt = False
            if submitted is not None:
                if screen is None or screen.cursor == submitted.cursor and screen.line == submitted.line:
                    stop.wait(0.02)
                    continue
                submitted = None
            at_empty_prompt = not answered and screen is not None and screen.line.rstrip() == PROMPT
            if at_empty_prompt and not at_prompt:
                at_prompt = reached = True
                emit("flash_state", state="ready", mode=mode, message="FDL2 已连接")
            if at_prompt and at_empty_prompt:
                try:
                    command = commands.get_nowait()
                except Empty:
                    pass
                else:
                    command = _validate(command)
                    echo_rows = _echo_rows(screen, command)
                    if screen.y + echo_rows > screen.height:
                        raise RuntimeError("命令回显将超过控制台缓冲区，请缩短命令或重开连接")
                    console.send_keys(command)
                    deadline = time.monotonic() + 3
                    while client.poll() is None and not stop.is_set():
                        echo = console.snapshot(row_count=echo_rows)
                        if _matches(echo, screen, command):
                            confirmed = console.snapshot(row_count=echo_rows)
                        else:
                            confirmed = None
                        if _matches(confirmed, screen, command) and not stop.is_set() and client.poll() is None:
                            console.send_keys("\r")
                            reset = command.split()[0].casefold() == "reset"
                            emit("flash_command", command=command)
                            emit("flash_output", text=confirmed.transcript(screen))
                            submitted = recent = confirmed
                            at_prompt = False
                            break
                        if time.monotonic() >= deadline:
                            raise RuntimeError("FDL2 命令回显不完全匹配，未发送回车")
                        stop.wait(0.01)
                    if not stop.is_set() and client.poll() is not None:
                        continue
            stop.wait(0.02)
        return None, reached, answered, reset, found_port


def _serve(tool_dir, mode, port, commands, stop, emit):
    selected = {} if mode == "kick" else u2s_ports()
    devices = {name: selected[name] for name in (port,) if name in selected} if port else selected
    if mode == "auto":
        mode = "direct" if devices else "kick"
    exe = str(tool_dir / "SPRDClientCore.exe")
    while not stop.is_set():
        args = DIRECT_ARGS if mode == "direct" else KICK_ARGS
        argv = [exe, *args]
        emit("flash_state", state="connecting", mode=mode, argv=argv,
             message=("直连 FDL2" if mode == "direct" else "等待设备进入 Kick 窗口"))
        removed = Event()

        def watch_direct():
            if mode == "direct" and devices and not removed.is_set():
                current = u2s_ports()
                if all(current.get(name) != device for name, device in devices.items()):
                    removed.set()

        status, reached, answered, reboot, found = _run_client(
            argv, tool_dir, mode, commands, stop, emit, watch_direct,
        )
        if stop.is_set():
            break
        if reached:
            if status == 0 and answered:
                emit("flash_state", state="exited", mode=mode, reboot=reboot, message="FDL2 已退出")
            else:
                emit("flash_state", state="error", mode=mode, reboot=False,
                     message=f"FDL2 终端意外退出 ({status})")
            return
        if mode == "direct" and devices:
            emit("flash_state", state="connecting", mode="kick", message="直连失败，等待原 U2S 端口断开")
            while not stop.is_set() and not removed.is_set():
                watch_direct()
                if not removed.is_set():
                    stop.wait(0.05)
            mode = "kick"  # Do not reclassify a device seen after removal.
        elif mode == "kick" and not found and answered:
            stop.wait(0.1)
        else:
            emit("flash_state", state="error", mode=mode, reboot=False,
                 message=f"未进入 FDL2 ({status})")
            return
    emit("flash_state", state="stopped", mode=mode, reboot=False, message="FDL2 已停止")


def _worker(tool_dir, mode, port):
    stop = Event()
    commands = Queue()

    def read_commands():
        try:
            for line in sys.stdin:
                commands.put(json.loads(line))
        finally:
            stop.set()

    def emit(kind, **data):
        print(json.dumps(dict(kind=kind, **data), ensure_ascii=True), flush=True)

    Thread(target=read_commands, name="fdl2-input", daemon=True).start()
    try:
        _serve(Path(tool_dir), mode, port, commands, stop, emit)
    except (OSError, RuntimeError, ValueError) as exc:
        emit("flash_state", state="error", mode=mode, reboot=False, message=str(exc))


if __name__ == "__main__" and sys.argv[1:2] == ["--console-worker"] and len(sys.argv) == 5:
    _worker(*sys.argv[2:])
