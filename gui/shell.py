"""Verified line commands over the authenticated U2S shell PTY."""

from __future__ import annotations

import base64
import codecs
from contextlib import suppress
import re
import threading
import time

from reboot import RebootGate, request_reboot


# The firmware allows a single operation. Close the PTY after each command so
# the watchdog and reboot requests can use the same link between commands.
_ANSI = re.compile(rb"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07]*(?:\x07|\x1b\\))")
_PROMPT = re.compile(rb"(?:^|\n)\r*(\[arch [^\r\n]+@vp19 [^\r\n]+\][#$] )\Z")
_WRITE_CHUNK = 24
_START_TIMEOUT = 8.0
_COMMAND_TIMEOUT = 12.0
_SHELL_EXITED = object()
_REBOOT_PENDING = object()


def _receive(host, request, deadline, interrupted):
    while not interrupted():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("等待 U2S Shell 响应超时")
        try:
            return host.receive(request, timeout=min(remaining, 0.10))
        except TimeoutError:
            continue
    raise OSError("U2S Shell 已停止或准备重启")


def _wait_for_prompt(host, request, deadline, interrupted, show=None, *, allow_exit=False):
    tail = b""
    while True:
        kind, value = _receive(host, request, deadline, interrupted)
        if kind == b"OK" and allow_exit and value.isdigit():
            return None
        if kind != b"DATA":
            raise OSError("U2S Shell 未提供可用提示符")
        data = base64.b64decode(value, validate=True)
        if show is not None:
            show(data)
        tail = (tail + data)[-4096:]
        match = _PROMPT.search(_ANSI.sub(b"", tail))
        if match:
            return match[1]


def _stage_line(host, request, raw, interrupted, show):
    echo = b""
    deadline = time.monotonic() + 4.0
    for offset in range(0, len(raw), _WRITE_CHUNK):
        end = min(len(raw), offset + _WRITE_CHUNK)
        if interrupted():
            raise OSError("U2S Shell 已停止或准备重启，命令未提交")
        host.send_request(request, b"IN", base64.b64encode(raw[offset:end]))
        while _ANSI.sub(b"", echo) != raw[:end]:
            kind, value = _receive(host, request, deadline, interrupted)
            if kind != b"DATA":
                raise OSError("U2S Shell 退出，命令未提交")
            data = base64.b64decode(value, validate=True)
            if len(echo) + len(data) > 4096:
                raise OSError("回显超出预期，命令未提交")
            echo += data
            show(data)
            cleaned = _ANSI.sub(b"", echo)
            if b"\x1b" not in cleaned and not raw[:end].startswith(cleaned):
                raise OSError("回显与输入不符，命令未提交")
    # Verify one final time before sending any key that executes the line.
    if interrupted() or _ANSI.sub(b"", echo) != raw:
        raise OSError("回显与输入不符，命令未提交")


def _shell(host, interrupted, emit, raw=None, displayed_prompt=None):
    if interrupted():
        raise OSError("U2S Shell 已停止或准备重启")
    host.authorize()
    decoder = codecs.getincrementaldecoder("utf-8")("replace")

    def show(data, *, final=False, new_session=False):
        received = decoder.decode(data, final=final)
        if received and not interrupted():
            if new_session:
                emit("shell_output", text=received, new_session=True)
            else:
                emit("shell_output", text=received)

    with host.request(b"SHELL", b"24", b"512") as request:
        try:
            deadline = time.monotonic() + _START_TIMEOUT
            if _receive(host, request, deadline, interrupted) != (b"READY", b""):
                raise ValueError("U2S Shell 未确认打开")
            opening = _wait_for_prompt(host, request, deadline, interrupted)
            if raw is not None:
                # Each command opens a fresh PTY, but the transcript already
                # ends with the previous PTY's prompt.
                if opening != displayed_prompt:
                    show((b"\n" if displayed_prompt is not None else b"") + opening)
                _stage_line(host, request, raw, interrupted, show)
            if interrupted():
                raise OSError("U2S Shell 已停止或准备重启，命令未提交")
            # The probe waits for the empty prompt before pressing Enter.
            host.send_request(request, b"IN", base64.b64encode(b"\r"))
            if raw is not None:
                deadline = time.monotonic() + _COMMAND_TIMEOUT
            prompt = _wait_for_prompt(
                host, request, deadline, interrupted, show if raw is not None else None,
                allow_exit=raw is not None,
            )
            if prompt is None:
                show(b"", final=True)
                return _SHELL_EXITED
        except Exception:
            # CLOSE discards a staged line without pressing Enter.
            with suppress(OSError, ValueError):
                _close(host, request)
            raise

        def show_close(data):
            nonlocal prompt
            if _ANSI.sub(b"", data):
                prompt = None  # The transcript may no longer end at the prompt.
            show(data)

        _close(host, request, show_close if raw is not None else None)
    if raw is None:
        show(prompt, new_session=True)
    show(b"", final=True)
    return prompt


def _close(host, request, show=None):
    host.send_request(request, b"CLOSE")
    deadline = time.monotonic() + 2
    while True:
        kind, value = _receive(host, request, deadline, lambda: False)
        if kind == b"OK" and value.isdigit():
            return
        if kind != b"DATA":
            raise OSError("U2S Shell 未确认关闭")
        if show:
            show(base64.b64decode(value, validate=True))


class ShellController:
    """Expose negotiated shell readiness and nonblocking command submission."""

    def __init__(self, link, emit, *, reboot_gate=None):
        self.link = link
        self.emit = emit
        self._gate = reboot_gate if reboot_gate is not None else RebootGate()
        self._guard = threading.Lock()
        self._done = threading.Event()
        self._ready = False
        self._pending = None
        self._started = False
        self._displayed_prompt = None

    def _state(self, state, message):
        if not self._done.is_set():
            self.emit("shell_state", state=state, ready=state == "ready",
                      message=message, text=message)

    def start(self):
        with self._guard:
            if self._started or self._done.is_set():
                return False
            self._started = True
        self._state("waiting", "正在检测 U2S Shell")
        return self._submit(None)

    def stop(self):
        self._done.set()
        with self._guard:
            pending = self._pending
            self._ready = False
        if pending is not None:
            pending.cancel()

    def send(self, command):
        if not isinstance(command, str) or not command.strip() or not command.isprintable():
            raise ValueError("只接受一行可打印的 Shell 命令")
        raw = command.encode("utf-8")
        if len(raw) > 240:
            raise ValueError("Shell 命令最多 240 字节，确保发送前可以核对完整回显")
        return self._submit(raw)

    def _submit(self, raw):
        explicit_exit = raw is not None and raw.strip() == b"exit"

        def interrupted():
            return self._done.is_set() or self._gate.rebooting.is_set()

        def run(host, displayed_prompt):
            prompt = _shell(host, interrupted, self.emit, raw, displayed_prompt)
            if prompt is not _SHELL_EXITED:
                return prompt
            if not explicit_exit or self._done.is_set():
                return None
            if not self._gate.begin():
                # A manual reboot owns the gate. If it fails, the shell can
                # accept commands again as soon as that caller releases it.
                return None
            try:
                self._state("rebooting", "U2S Shell 已退出，正在请求重启")
                request_reboot(host, self._done.is_set)
            except Exception:
                self._gate.cancel()
                raise
            self._state("rebooting", "U2S 已确认重启，等待 USB 断开")
            return _REBOOT_PENDING

        with self._guard:
            if (self._done.is_set() or self._gate.rebooting.is_set() or self._pending is not None
                    or (raw is not None and not self._ready)):
                return False
            displayed_prompt = self._displayed_prompt
            future = self.link.submit(lambda host: run(host, displayed_prompt))
            self._pending = future

        def finished(result):
            try:
                prompt = result.result()
            except Exception as exc:
                with self._guard:
                    self._pending = None
                    self._ready = raw is not None and not self._done.is_set()
                    self._displayed_prompt = None
                if raw is not None:
                    if not self._done.is_set():
                        self.emit("shell_output", text=f"\n[U2S Shell] {exc}\n")
                    if explicit_exit and not self._gate.rebooting.is_set():
                        self._state("ready", f"exit 未完成重启：{exc}")
                else:
                    self._state("unavailable", f"U2S Shell 不可用：{exc}")
            else:
                with self._guard:
                    self._pending = None
                    self._ready = not self._done.is_set() and prompt is not _REBOOT_PENDING
                    self._displayed_prompt = prompt if self._ready else None
                if raw is None:
                    self._state("ready", "U2S Shell 已连接，可提交单行命令")

        future.add_done_callback(finished)
        return future
