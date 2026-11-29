"""Coordinate an ordinary U2S reboot on the active connection."""

from threading import Event, Lock


class RebootGate:
    def __init__(self):
        self.rebooting = Event()
        self._lock = Lock()

    def begin(self):
        with self._lock:
            if self.rebooting.is_set():
                return False
            self.rebooting.set()
            return True

    def cancel(self):
        with self._lock:
            self.rebooting.clear()


def request_reboot(host, stopped):
    """Ask firmware for a normal restart, separately from watchdog control."""
    if stopped():
        raise OSError("U2S 已断开，未请求重启")
    host.authorize()
    if stopped():
        raise OSError("U2S 已断开，未请求重启")
    with host.request(b"REBOOT") as request:
        if host.receive(request, timeout=2) != (b"OK", b""):
            raise OSError("U2S 返回了不匹配的重启确认")
