"""Headless controller shared by Tk and terminal automation."""

from pathlib import Path
from threading import Event, RLock, Thread

from cradle import CradleController
from flash import FlashSession
from log import U2SSession
from reboot import RebootGate
from shell import ShellController


class TesterSession:
    def __init__(self, tool_dir, emit, *, key_path=None, archive_dir=None):
        self.tool_dir = Path(tool_dir).resolve()
        if not (self.tool_dir / "SPRDClientCore.exe").is_file():
            raise FileNotFoundError(f"找不到 SPRDClientCore.exe：{self.tool_dir}")
        self.emit = emit
        self._lock = RLock()
        self._phase = "idle"
        self._generation = 0
        self._auto = True
        self._port = None
        self._flash = FlashSession(self.tool_dir, self._flash_event)
        self._link = U2SSession(self.tool_dir, self._link_event, archive_dir, key_path=key_path)
        self._cradle = self._shell = None

    @property
    def phase(self):
        with self._lock:
            return self._phase

    def start(self, mode="auto", port=None):
        with self._lock:
            if self._phase != "idle":
                return False
            self._port = port
            if mode == "u2s":
                self._phase = "u2s"
                try:
                    self._link.start(port, probe_existing=True)
                except Exception:
                    self._phase = "idle"
                    raise
                return True
            self._phase = "flash"
            try:
                return self._flash.start(mode, port)
            except Exception:
                self._phase = "idle"
                raise

    def stop(self):
        with self._lock:
            if self._phase == "stopped":
                return
            self._phase = "stopped"
            self._clear_controls()
            self._link.stop()
        self._flash.stop()
        self._link.wait_closed(3)
        self.emit("phase", phase="stopped", text="测试器已停止")

    def send_fdl(self, command):
        with self._lock:
            return self._phase == "flash" and self._flash.send(command)

    def send_shell(self, command):
        with self._lock:
            return self._shell.send(command) if self._shell is not None else False

    def set_auto_pet(self, enabled):
        with self._lock:
            self._auto = bool(enabled)
            if self._cradle is not None:
                self._cradle.set_auto(self._auto)
        return True

    def reboot(self):
        with self._lock:
            return self._cradle.reboot() if self._cradle is not None else False

    def _flash_event(self, kind, **data):
        with self._lock:
            if self._phase != "flash":
                return
            self.emit(kind, **data)
            if kind != "flash_state":
                return
            if data["state"] == "exited" and data.get("reboot"):
                self._phase = "u2s"
                self._link.start(self._port)
            elif data["state"] in ("exited", "error", "stopped"):
                self._phase = "idle"

    def _clear_controls(self):
        self._generation += 1
        if self._cradle is not None:
            self._cradle.stop()
            self._cradle = None
        if self._shell is not None:
            self._shell.stop()
            self._shell = None

    def _control_events(self, generation, cradle_checked):
        def forward(kind, **data):
            # Controller callbacks can run while a caller holds its own lock.
            # Only this generation's events are useful after link replacement.
            if self._generation == generation and self._phase == "u2s":
                self.emit(kind, **data)
                if kind == "cradle_state" and data.get("state") in ("ready", "unavailable"):
                    cradle_checked.set()
        return forward

    def _detect_controls(self, generation):
        while self._phase == "u2s" and self._generation == generation and self._link.connected.is_set():
            if not self._link.ready.wait(0.1):
                continue
            with self._lock:
                if self._phase != "u2s" or self._generation != generation:
                    return
                cradle_checked = Event()
                forward = self._control_events(generation, cradle_checked)
                reboot_gate = RebootGate()
                self._cradle = CradleController(self._link, forward, reboot_gate=reboot_gate)
                self._shell = ShellController(self._link, forward, reboot_gate=reboot_gate)
                self._cradle.set_auto(self._auto)
                self._cradle.start()
            # Give the initial pet first use of the exclusive firmware channel.
            # Keep the shell available for images that do not expose the driver.
            for _ in range(50):
                if (self._generation != generation or self._phase != "u2s" or
                        not self._link.connected.is_set()):
                    return
                if not self._auto or cradle_checked.wait(0.1):
                    break
            with self._lock:
                if self._generation == generation and self._phase == "u2s":
                    self._shell.start()
            return

    def _link_event(self, kind, **data):
        with self._lock:
            if self._phase != "u2s":
                return
            self.emit(kind, **data)
            if kind != "u2s_state":
                return
            if data["state"] == "connected":
                Thread(target=self._detect_controls, args=(self._generation,),
                       name="U2S-readiness", daemon=True).start()
            elif data["state"] == "disconnected":
                self._clear_controls()
                self._phase = "flash"
                mode = "kick" if data.get("kick") or data.get("reboot") else "auto"
                try:
                    self._flash.start(mode, self._port)
                except (OSError, ValueError) as error:
                    self._phase = "idle"
                    self.emit("error", text=str(error))
            elif data["state"] in ("error", "stopped"):
                self._clear_controls()
                self._phase = "idle"
