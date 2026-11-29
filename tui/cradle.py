"""Watchdog control over the existing authenticated U2S connection."""

from __future__ import annotations

import base64
import threading
import time


from reboot import RebootGate, request_reboot


class CradleController:
    """Report actual feed acknowledgements and stop sending when auto is off."""

    def __init__(self, link, emit, *, interval=5.0, reboot_gate=None, parallel=False):
        if not 0 < interval < 30:
            raise ValueError("cradle interval must be shorter than 30 seconds")
        self.link, self.emit, self.interval = link, emit, interval
        self.parallel = parallel
        self._gate = reboot_gate if reboot_gate is not None else RebootGate()
        self._guard = threading.Lock()
        self._wake = threading.Event()
        self._done = threading.Event()
        self._thread = None
        self._auto = True
        self._ready = False
        self._restart = False
        self._shell_active = False
        self._inflight = None
        self._ack_at = None

    @property
    def auto(self):
        with self._guard:
            return self._auto

    @property
    def ready(self):
        with self._guard:
            return self._ready

    def _state(self, state, message):
        if self._done.is_set():
            return
        with self._guard:
            ready, auto, ack_at = self._ready, self._auto, self._ack_at
        self.emit("cradle_state", state=state, auto=auto, ready=ready,
                  message=message, text=message, ack_at=ack_at)

    def start(self):
        with self._guard:
            if self._thread is not None or self._done.is_set():
                return False
            self._thread = threading.Thread(target=self._run, name="cradle", daemon=True)
            self._thread.start()
        return True

    def stop(self):
        self._done.set()
        self._wake.set()
        with self._guard:
            pending = self._inflight
        if pending is not None:
            pending.cancel()

    def set_auto(self, enabled):
        with self._guard:
            self._auto = bool(enabled)
            active = self._ready
            pending = self._inflight
            restarting = self._restart
            shell_active = self._shell_active
        if not enabled and pending is not None:
            pending.cancel()
        self._wake.set()
        if not restarting:
            message = "自动续期已开启" if enabled else "自动续期已关闭"
            if enabled and shell_active:
                message = "显式摇篮续期等待 Shell 释放"
            self._state("ready" if active else "waiting", message)
        return True

    def set_shell_active(self, active):
        with self._guard:
            self._shell_active = active
            pending = self._inflight
        if active and pending is not None:
            pending.cancel()
        self._wake.set()

    def _run(self):
        self._state("waiting", "等待摇篮驱动确认续期")
        while not self._done.is_set():
            self._wake.clear()
            if self._done.is_set():
                break
            with self._guard:
                enabled = self._auto and not self._restart and not self._shell_active
            if not enabled:
                self._wake.wait()
                continue
            if self._gate.rebooting.is_set():
                self._wake.wait(self.interval)
                continue
            try:
                with self._guard:
                    if not self._auto or self._restart or self._shell_active or self._done.is_set():
                        continue
                    pending = self.link.request(b"EXEC", base64.b64encode(b"cradlectl"),
                                                base64.b64encode(b"pet"), timeout=2,
                                                parallel=self.parallel)
                    self._inflight = pending
                if pending.result() != (b"OK", b"0"):
                    raise OSError("cradlectl 未确认续期")
            except Exception as exc:
                with self._guard:
                    active = self._auto and not self._restart and not self._shell_active
                    if active:
                        self._ready = False
                if active:
                    self._state("unavailable", f"摇篮尚未确认续期：{exc}")
            else:
                now = time.time()
                with self._guard:
                    active = not self._restart and not self._shell_active
                    if active:
                        self._ready = True
                        self._ack_at = now
                if active and not self._done.is_set():
                    self._state("ready", "摇篮驱动已确认续期")
                    self.emit("cradle_pet", ack_at=now, text="摇篮驱动已确认续期")
            finally:
                with self._guard:
                    self._inflight = None
            self._wake.wait(self.interval)

    def reboot(self, *, shell_host=None):
        """Send the firmware's explicit REBOOT command and wait for its ACK."""
        with self._guard:
            if (self._done.is_set() or (shell_host is None and not self._ready)
                    or self._restart or not self._gate.begin()):
                return False
            self._restart = True
            pending = self._inflight
        if pending is not None:
            pending.cancel()
        self._wake.set()
        self._state("rebooting", "已请求重启，等待 U2S 确认")

        # A legacy Shell has released its PTY but still owns the control worker.
        if shell_host is not None:
            try:
                request_reboot(shell_host, self._done.is_set)
            except Exception as error:
                self._reboot_finished(error)
                raise
            self._reboot_finished()
            return True

        result = self.link.submit(lambda host: request_reboot(host, self._done.is_set),
                                  parallel=self.parallel)

        def finished(future):
            try:
                future.result()
            except Exception as error:
                self._reboot_finished(error)
            else:
                self._reboot_finished()

        result.add_done_callback(finished)
        return result

    def _reboot_finished(self, error=None):
        with self._guard:
            if error is None:
                self._ready = False
            else:
                self._restart = False
                self._gate.cancel()
            ready = self._ready
        if error is None:
            self._state("waiting", "U2S 已确认重启，等待 USB 断开")
        else:
            self._state("ready" if ready else "error", f"重启未获确认：{error}")
            self._wake.set()
