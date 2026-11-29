"""Run the Linux spd_dump CLI and hand off after a successful reset."""

import codecs
from contextlib import suppress
import os
import re
from shutil import which
import signal
import subprocess
from threading import Event, Lock, Thread
import time


ANSI = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\a]*(?:\a|\x1b\\))")
PROMPT = re.compile(r'(?:^|[\r\n])(?:(FDL2|FDL1|BROM)[ \t]*>|Answer "y" to confirm the "[^"\r\n]+" command:)[ \t]*\Z')
STARTUP_ERROR = re.compile(
    r"^(?:libusb_init failed|libusb_hotplug_register_callback failed|Failed to create thread)[^\r\n]*",
    re.MULTILINE,
)
DOWNLOAD_WAIT = re.compile(r"Waiting for dl_diag connection \((\d+)s\)")
USB_LOST = re.compile(r"device removed|connection closed|LIBUSB_ERROR_(?:NO_DEVICE|IO)\b", re.IGNORECASE)
CONNECT_WAIT = {"direct": 90, "kick": 10}
ARGUMENT = re.compile(r'''(?:("[^"']+")|('[^"']+')|([^ "']+))(?= |$)''')
RESTART = {"reset", "reboot", "reboot-recovery", "reboot-fastboot"}


def command_bytes(text):
    if not text.strip() or not text.isprintable():
        raise ValueError("请输入一行可打印的 FDL2 命令")
    words = []
    remaining = text.strip()
    quote = '"'
    while remaining:
        token = ARGUMENT.match(remaining)
        if token is None:
            raise ValueError("请用英文双引号括住含空格的路径")
        double, single, bare = token.groups()
        if single is not None:
            quote = "'"
        if double is not None and quote == "'":
            raise ValueError("同一条 spd_dump 命令请统一使用英文双引号")
        word = bare if bare is not None else token[0][1:-1]
        if bare is None and (word != word.strip(" ") or "  " in word):
            raise ValueError("spd_dump 无法保留参数首尾或连续的空格")
        words.append(word)
        remaining = remaining[token.end():].lstrip(" ")
    # spd_dump's interactive parser has seven 384-byte argument slots.
    if len(words) > 7 or any(not word or len(word.encode("utf-8")) >= 384 for word in words):
        raise ValueError("spd_dump 一行最多 7 个参数，每个参数需为 1–383 字节")
    raw = text.encode("utf-8")
    if len(raw) >= 7 * 384:
        raise ValueError("FDL2 命令超过 spd_dump 的输入缓冲区")
    return raw + b"\n", words[0]


class SpdDumpSession:
    def __init__(self, executable, tool_dir, emit):
        self.executable, self.tool_dir, self.emit = executable, tool_dir, emit
        self._lock = Lock()
        self._stop = Event()
        self._ready = False
        self._at_fdl = False
        self._reset = False
        self._interrupt = None
        self._kill_at = None
        self.process = None
        self.reader = None

    @property
    def running(self):
        return self.process is not None and self.process.poll() is None

    def interrupt(self, message, *, reboot=False):
        with self._lock:
            if not self.running or self._interrupt is not None:
                return False
            self._interrupt = (message, reboot)
            self._ready = False
            self._kill_at = time.monotonic() + 1
            self._signal(signal.SIGTERM)
            return True

    def interrupt_pending(self, now):
        with self._lock:
            if self._kill_at is not None and now >= self._kill_at:
                self._kill_at = None
                if self.running:
                    self._signal(signal.SIGKILL)
            return self._interrupt is not None

    def start(self, mode):
        executable = which(self.executable)
        if executable is None:
            raise FileNotFoundError(f"找不到可执行的 spd_dump：{self.executable}")
        fdl1, fdl2 = self.tool_dir / "1", self.tool_dir / "2"
        for loader in (fdl1, fdl2):
            if not loader.is_file():
                raise FileNotFoundError(f"缺少 FDL 文件 {loader}，请用 --tool-dir 指定目录")
        argv = [os.path.abspath(executable), "--wait", str(CONNECT_WAIT[mode])]
        if mode == "kick":
            argv.append("--kick")
        argv.extend(("fdl", str(fdl1), "0x5000", "fdl", str(fdl2), "0x9efffe00", "exec"))
        self.process = subprocess.Popen(argv, cwd=self.tool_dir, stdin=subprocess.PIPE,
                                        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                        start_new_session=True, bufsize=0)
        self.reader = Thread(target=self._read, args=(mode,), name="spd-dump-output", daemon=True)
        self.reader.start()

    def _read(self, mode):
        decode = codecs.getincrementaldecoder("utf-8")("replace")
        tail = ""
        partial_line = ""
        reached_prompt = False
        connection_error = None
        with self.process.stdout as output:
            for block in iter(lambda: output.read(4096), b""):
                value = decode.decode(block)
                tail = (tail + value)[-1024:]
                with self._lock:
                    self.emit("flash_output", text=value)
                    if not reached_prompt:
                        *lines, partial_line = (partial_line + value).split("\n")
                        partial_line = partial_line[-1024:]
                        for line in lines:
                            line = line.rstrip("\r")
                            if wait := DOWNLOAD_WAIT.fullmatch(line):
                                self.emit("flash_progress", wait=int(wait[1]))
                            elif line.startswith(("CHECK_BAUD ", "CMD_CONNECT ", "SEND ", "EXEC FDL")):
                                self.emit("flash_progress", wait=None)
                    if (self._interrupt is None and not self._stop.is_set()
                            and (prompt := PROMPT.search(ANSI.sub("", tail)))):
                        stage = prompt[1]
                        if stage in {"FDL1", "BROM"}:
                            if not reached_prompt:
                                connection_error = f"spd_dump 停在 {stage}"
                                break
                            continue
                        tail = ""
                        self._reset = False  # spd_dump returned to the prompt.
                        reached_prompt = self._ready = True
                        self._at_fdl = stage == "FDL2"
                        message = "FDL2 已连接" if self._at_fdl else "spd_dump 等待确认"
                        self.emit("flash_state", state="ready", message=message)
        self.emit("flash_output", text=decode.decode(b"", final=True))
        if connection_error:
            self._terminate()
        code = self.process.wait()
        with self._lock:
            self.process.stdin.close()
            reboot = self._reset and code == 0
            self._ready = False
            interrupt = self._interrupt
        if self._stop.is_set():
            return
        startup_error = STARTUP_ERROR.search(tail)
        retry = not (reached_prompt or startup_error) and (connection_error is not None or code in (0, 1))
        message = connection_error or f"spd_dump 已退出（{code}）"
        if startup_error:
            message = startup_error[0]
        if interrupt is not None:
            message, reset_disconnected = interrupt
            reboot |= reset_disconnected
            retry = not reboot
        state = "exited" if reboot or (reached_prompt and code == 0) else "error"
        self.emit("flash_state", state=state, mode=mode, reboot=reboot, retry=retry,
                  usb_lost=not startup_error and bool(USB_LOST.search(tail)),
                  host_error=bool(startup_error), interrupted=interrupt is not None, message=message)

    def send(self, command):
        raw, verb = command_bytes(command)
        with self._lock:
            if not self._ready or self._stop.is_set() or self.process.poll() is not None:
                return False
            self._ready = False
            if self.process.stdin.write(raw) != len(raw):
                raise OSError("spd_dump 命令写入不完整")
            self._reset = self._at_fdl and verb in RESTART
            self.emit("flash_output", text=(" " if self._at_fdl else "") + command + "\n")
            self.emit("flash_command", command=command, reboot=self._reset)
        return True

    def _signal(self, signum):
        with suppress(ProcessLookupError):
            os.killpg(self.process.pid, signum)

    def _terminate(self):
        if self.running:
            self._signal(signal.SIGTERM)
        try:
            self.process.wait(timeout=1)
        except subprocess.TimeoutExpired:
            self._signal(signal.SIGKILL)
            try:
                self.process.wait(timeout=1)
            except subprocess.TimeoutExpired as error:
                raise TimeoutError("spd_dump 尚未释放 USB") from error

    def stop(self):
        self._stop.set()
        if self.process is None:
            return
        self._terminate()
        if self.reader is not None and self.reader.ident is not None:
            self.reader.join(timeout=1)
        else:
            self.process.stdin.close()
            self.process.stdout.close()
