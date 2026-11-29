"""Verified line commands over the authenticated U2S shell PTY."""

from __future__ import annotations

import base64
import codecs
from concurrent.futures import CancelledError, Future
from contextlib import suppress
import re
import threading
import time

_ANSI = re.compile(rb"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07]*(?:\x07|\x1b\\))")
_PROMPT = re.compile(rb"(?:^|\n)\r*(\[arch [^\r\n]+@vp19 [^\r\n]+\][#$] )\Z")
_BRACKETED_PASTE_ON = b"\x1b[?2004h"
_WRITE_CHUNK = 24
_START_TIMEOUT = 8.0
_COMMAND_TIMEOUT = 12.0
_SHELL_EXITED = object()
_REBOOT_PENDING = object()


def _receive(host, request, deadline, interrupted):
    while not interrupted():
        remaining = 0.10 if deadline is None else deadline - time.monotonic()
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
        # Readline enables bracketed paste before drawing PS1, including after
        # command output without a trailing newline.
        _, _, prompt_tail = tail.rpartition(_BRACKETED_PASTE_ON)
        match = _PROMPT.search(_ANSI.sub(b"", prompt_tail))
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


def _open_prompt(host, request, deadline, interrupted):
    if _receive(host, request, deadline, interrupted) != (b"READY", b""):
        raise ValueError("U2S Shell 未确认打开")
    return _wait_for_prompt(host, request, deadline, interrupted)


def _enter(host, request, interrupted):
    if interrupted():
        raise OSError("U2S Shell 已停止或准备重启，命令未提交")
    host.send_request(request, b"IN", base64.b64encode(b"\r"))


def _shell_output(emit, interrupted):
    decoder = codecs.getincrementaldecoder("utf-8")("replace")

    def show(data, *, final=False, new_session=False):
        text = decoder.decode(data, final=final)
        if text and not interrupted():
            emit("shell_output", text=text, new_session=new_session)

    return show


def _shell(host, interrupted, emit, raw=None, displayed_prompt=None):
    if interrupted():
        raise OSError("U2S Shell 已停止或准备重启")
    host.authorize()
    show = _shell_output(emit, interrupted)

    with host.request(b"SHELL", b"24", b"512") as request:
        try:
            deadline = time.monotonic() + _START_TIMEOUT
            opening = _open_prompt(host, request, deadline, interrupted)
            if raw is not None:
                # Each command opens a fresh PTY, but the transcript already
                # ends with the previous PTY's prompt.
                if opening != displayed_prompt:
                    show((b"\n" if displayed_prompt is not None else b"") + opening)
                _stage_line(host, request, raw, interrupted, show)
            # The probe waits for the empty prompt before pressing Enter.
            _enter(host, request, interrupted)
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
    """Accept verified lines and keep the device PTY open between commands."""

    def __init__(self, link, emit, *, cradle, reboot_gate, persistent=True):
        self.link = link
        self.emit = emit
        self._cradle = cradle
        self.persistent = persistent
        self._gate = reboot_gate
        self._guard = threading.Lock()
        self._done = threading.Event()
        self._ready = False
        self._pending = None
        self._started = False
        self._displayed_prompt = None
        self._worker = None
        self._queued = None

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
        if self.persistent:
            self._worker = self.link.submit(self._run_persistent)
            self._worker.add_done_callback(self._persistent_finished)
            return self._worker
        return self._submit(None)

    def stop(self):
        self._done.set()
        with self._guard:
            pending = self._pending
            self._ready = False
        if pending is not None:
            pending.cancel()
        if self._worker is not None:
            self._worker.cancel()

    def wait_closed(self, timeout=3):
        worker = self._worker or self._pending
        if worker is not None:
            with suppress(CancelledError, OSError, ValueError):
                worker.result(timeout)

    def _interrupted(self):
        return self._done.is_set() or self._gate.rebooting.is_set()

    def send(self, command):
        if not isinstance(command, str) or not command.strip() or not command.isprintable():
            raise ValueError("只接受一行可打印的 Shell 命令")
        raw = command.encode("utf-8")
        if len(raw) > 240:
            raise ValueError("Shell 命令最多 240 字节，确保发送前可以核对完整回显")
        if self.persistent:
            with self._guard:
                if not self._ready or self._pending is not None or self._interrupted():
                    return False
                self._pending = Future()
                self._queued = raw
                return self._pending
        return self._submit(raw)

    def _restart(self, host):
        if self._done.is_set():
            return False
        if self._cradle.parallel:
            self._gate.begin()
            host.rebooted.set()
        elif not self._cradle.reboot(shell_host=host):
            return False
        self._state("rebooting", "U2S 已确认重启，等待 USB 断开")
        return True

    def _finish_command(self, value=None, *, error=None):
        with self._guard:
            future, self._pending = self._pending, None
            self._queued = None
        if error is not None and not self._done.is_set():
            self.emit("shell_output", text=f"\n[U2S Shell] {error}\n")
        if future is not None and (future.running() or future.set_running_or_notify_cancel()):
            if error is None:
                future.set_result(value)
            else:
                future.set_exception(error)

    def _persistent_finished(self, worker):
        try:
            worker.result()
        except CancelledError:
            return
        except Exception as error:
            self._finish_command(error=error)
            self._state("unavailable", f"U2S Shell 不可用：{error}")

    def _run_persistent(self, host):
        def interrupted():
            if self._cradle.parallel:
                return self._done.is_set() or host.rebooted.is_set()
            return self._interrupted()

        if interrupted():
            return
        host.authorize()
        while not interrupted():
            exiting = self._live_shell(host, interrupted)
            if interrupted():
                self._finish_command(error=OSError("U2S Shell 已停止"))
                return
            if exiting == b"exit":
                try:
                    rebooting = self._restart(host)
                except (OSError, ValueError) as error:
                    self._finish_command(error=error)
                else:
                    self._finish_command()
                    if rebooting:
                        return
            elif exiting is not None:
                self._finish_command()
            self._state("waiting", "正在重新打开 U2S Shell")

    def _live_shell(self, host, interrupted):
        show = _shell_output(self.emit, self._done.is_set)
        close_needed = True
        with host.request(b"SHELL", b"24", b"512") as request:
            try:
                deadline = time.monotonic() + _START_TIMEOUT
                _open_prompt(host, request, deadline, interrupted)
                _enter(host, request, interrupted)
                prompt = _wait_for_prompt(host, request, deadline, interrupted)
                show(prompt, new_session=True)
                with self._guard:
                    self._ready = True
                self._state("ready", "U2S Shell 已连接，可连续执行命令")

                while not interrupted():
                    with self._guard:
                        raw, self._queued = self._queued, None
                        future = self._pending if raw is not None else None
                    if raw is None:
                        try:
                            kind, value = host.receive(request, timeout=0.10)
                        except TimeoutError:
                            continue
                        if kind == b"OK" and value.isdigit():
                            close_needed = False
                            with self._guard:
                                self._ready = False
                            self._finish_command(error=OSError("U2S Shell 已结束，待提交命令已取消")
                                                 if self._pending is not None else None)
                            return None
                        if kind != b"DATA":
                            raise ValueError("U2S Shell 返回了无效响应")
                        show(base64.b64decode(value, validate=True))
                        continue
                    if not future.set_running_or_notify_cancel():
                        self._finish_command()
                        continue
                    try:
                        _stage_line(host, request, raw, interrupted, show)
                        if raw.strip() == b"exit" and self._cradle.parallel:
                            if interrupted():
                                raise OSError("U2S Shell 已停止，未提交 exit")
                            host.send_request(request, b"EXIT")
                        else:
                            _enter(host, request, interrupted)
                        prompt = _wait_for_prompt(host, request, None, interrupted, show, allow_exit=True)
                    except (OSError, ValueError) as error:
                        with self._guard:
                            self._ready = False
                        self._finish_command(error=error)
                        if not interrupted() and host.transport_present.is_set():
                            close_needed = False
                            _close(host, request)
                        return None
                    if prompt is None:
                        close_needed = False
                        return raw.strip()
                    self._finish_command(prompt)
            finally:
                with self._guard:
                    self._ready = False
                if (close_needed and not host.rebooted.is_set() and host.transport_present.is_set()
                        and host.generation == request.generation):
                    with suppress(OSError, ValueError):
                        _close(host, request)
                show(b"", final=True)
        return None

    def _submit(self, raw):
        explicit_exit = raw is not None and raw.strip() == b"exit"

        def run(host, displayed_prompt):
            prompt = _shell(host, self._interrupted, self.emit, raw, displayed_prompt)
            if prompt is not _SHELL_EXITED:
                return prompt
            return _REBOOT_PENDING if explicit_exit and self._restart(host) else None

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
