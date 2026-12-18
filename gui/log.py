"""One Windows U2S connection for raw capture, control requests, and shell."""

import codecs
from concurrent.futures import Future, ThreadPoolExecutor
import ctypes
from datetime import datetime
import importlib
import os
from pathlib import Path
import re
import sys
import threading
import time


def failed(error):
    future = Future()
    future.set_exception(error)
    return future


class U2SSession:
    def __init__(self, tool_dir, emit, archive_dir=None, *, key_path=None):
        self.tool_dir = Path(tool_dir).resolve()
        self.archive_dir = Path(archive_dir) if archive_dir else self.tool_dir / "kick-logs" / "tester"
        configured_key = key_path or os.environ.get("SPRD_U2S_KEY")
        bundled_key = self.tool_dir / "private" / "u2s-control.key"
        user_key = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "SPRD4" / "u2s-control.key"
        self.key_path = Path(configured_key) if configured_key else bundled_key
        if not configured_key and not bundled_key.is_file():
            self.key_path = user_key
        self.emit = emit
        self.connected = threading.Event()
        self.ready = threading.Event()
        self._stop = threading.Event()
        self._closed = threading.Event()
        self._closed.set()
        self._write_lock = threading.Lock()
        self._auth_lock = threading.Lock()
        self._state_lock = threading.RLock()
        self._worker = None
        self._pool = None
        self._operations = None
        self._host = None
        self._serial = None
        self.protocol = None

    def start(self, port=None, *, probe_existing=False):
        with self._state_lock:
            if not self._closed.is_set():
                raise RuntimeError("U2S capture is already active")
            self._stop.clear()
            self._closed.clear()
            self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="U2S-heartbeat")
            self._operations = ThreadPoolExecutor(max_workers=1, thread_name_prefix="U2S-operation")
            self._worker = threading.Thread(target=self._capture, args=(port, probe_existing), name="U2S-reader", daemon=True)
            self._worker.start()

    def stop(self):
        self._stop.set()

    def wait_closed(self, timeout=None):
        return self._closed.wait(timeout)

    def _schedule(self, callback, *args):
        with self._state_lock:
            if self._stop.is_set() or self._pool is None:
                return failed(OSError("U2S capture is closed"))
            try:
                return self._pool.submit(callback, *args)
            except RuntimeError as error:
                return failed(error)

    def _write(self, data, generation):
        with self._write_lock:
            host = self._host
            if (self._stop.is_set() or self._serial is None or host is None or
                    not host.transport_present.is_set() or host.generation != generation):
                raise OSError("U2S link closed")
            self._serial.write(data)

    def _authorize(self, host, timeout):
        with self._auth_lock:
            generation = host.generation
            if host.authenticated == generation:
                return
            if host.key is None:
                raise OSError("U2S authentication key is unavailable; configure SPRD_U2S_KEY")
            with host.request(b"AUTH", host.key, generation=generation) as request:
                if host.receive(request, timeout=timeout) != (b"OK", b""):
                    raise OSError("Invalid U2S authentication response")
            if not host.transport_present.is_set() or host.generation != generation:
                raise OSError("U2S link changed during authentication")
            host.authenticated = generation

    def request(self, verb, *fields, timeout=5, authorized=None, on_data=None):
        """Send a framed command; resolve to (b'OK', value) after optional DATA."""
        if not self.connected.is_set() or self._host is None:
            return failed(OSError("U2S port is unavailable"))
        if authorized is None:
            authorized = verb not in (b"PING", b"VERSION")
        if verb not in (b"PING", b"VERSION") or authorized:
            return self.submit(lambda host: self._request(host, verb, fields, timeout, authorized, on_data))
        return self._schedule(self._request, self._host, verb, fields, timeout, authorized, on_data)

    def submit(self, payload, timeout=5):
        """Serialize a Host operation, or send 'VERB FIELD ...' bytes."""
        if callable(payload):
            with self._state_lock:
                if self._stop.is_set() or not self.connected.is_set() or self._operations is None:
                    return failed(OSError("U2S port is unavailable"))
                return self._operations.submit(payload, self._host)
        if not isinstance(payload, bytes) or not re.fullmatch(rb"[A-Z]+(?: [!-~]+)*", payload):
            return failed(ValueError("expected a U2S verb and optional wire fields"))
        return self.request(*payload.split(), timeout=timeout)

    def _request(self, host, verb, fields, timeout, authorized, on_data):
        if authorized:
            self._authorize(host, timeout)
        with host.request(verb, *fields) as request:
            deadline = time.monotonic() + timeout
            while (remaining := deadline - time.monotonic()) > 0:
                kind, value = host.receive(request, timeout=remaining)
                if kind == b"OK":
                    return kind, value
                if kind != b"DATA":
                    raise ValueError(f"Unexpected U2S response: {kind!r}")
                block = self.protocol.decode_field(value)
                if on_data is not None:
                    on_data(block)
            raise TimeoutError("U2S command did not complete")

    def _modules(self):
        expected = ("usb_log_reader", "u2s_serial", "u2s_host")
        module_dir = self.tool_dir
        if not all((module_dir / f"{name}.py").is_file() for name in expected):
            module_dir = Path(__file__).resolve().parent
        for name in expected:
            if not (module_dir / f"{name}.py").is_file():
                raise FileNotFoundError(module_dir / f"{name}.py")
        sys.path.insert(0, str(module_dir))
        try:
            loaded = tuple(importlib.import_module(name) for name in expected)
            for name, module in zip(expected, loaded):
                if Path(module.__file__).resolve() != module_dir / f"{name}.py":
                    raise ImportError(f"{name} is already loaded from a different tools directory")
            return loaded
        finally:
            sys.path.remove(str(module_dir))

    def _capture(self, port, probe_existing=False):
        handle = None
        host = None
        reboot = False
        kick = False
        last_loss = None
        state, message = "stopped", "U2S capture stopped"
        selected = None
        try:
            if os.name != "nt":
                raise OSError("U2S capture requires Windows")
            reader, serial, self.protocol = self._modules()
            self.emit("u2s_state", state="waiting", port=port, message="Waiting for SPRD U2S")
            until = time.monotonic() + 90
            while not self._stop.is_set() and time.monotonic() < until:
                ports = {name: device for name, device in reader.present_ports().items()
                         if "sprd" in device.lower() and (port is None or name.upper() == port.upper())}
                for name, identity in ports.items():
                    candidate = reader.open_serial(name, serial.FILE_FLAG_OVERLAPPED)
                    if candidate != reader.INVALID_HANDLE_VALUE:
                        handle, selected = candidate, name
                        break
                if handle is not None:
                    break
                self._stop.wait(0.05)
            if handle is None:
                if not self._stop.is_set():
                    state, message = "error", "Timed out waiting for SPRD U2S"
                return

            reader.configure_serial(handle)
            # Win32 starts a read with available bytes, or waits up to 100 ms
            # for the first byte. Idle reads return zero, keeping stop bounded.
            limits = reader.COMMTIMEOUTS(0xffffffff, 0xffffffff, 100, 0, 0)
            if not reader.k32.SetCommTimeouts(handle, ctypes.byref(limits)):
                raise ctypes.WinError(ctypes.get_last_error())
            self._serial = serial.SerialIO(handle)
            try:
                key = self.protocol.read_key(self.key_path)
            except (OSError, ValueError):
                key = None
            host = self._host = self.protocol.Host(self._write, key)
            host.authorize = lambda: self._authorize(host, 2)
            host.transport_present.set()
            self.connected.set()

            self.archive_dir.mkdir(parents=True, exist_ok=True)
            archive = self.archive_dir / datetime.now().strftime("%Y%m%d-%H%M%S-%f.bin")
            self.emit("u2s_state", state="connected", port=selected, path=str(archive),
                      message=f"{selected}: log capture started")
            read_buffer = ctypes.create_string_buffer(4096)
            partial = bytearray()
            decoder = codecs.getincrementaldecoder("utf-8")("replace")
            next_probe = 0.0
            next_port_check = 0.0
            ping = None
            last_pong = 0.0
            panic = False
            first_read_error = None
            with archive.open("xb", buffering=0) as capture:
                while not self._stop.is_set():
                    try:
                        count = self._serial.reader.run(read_buffer, len(read_buffer))
                    except OSError as error:
                        err = getattr(error, "winerror", None) or error.errno
                        last_loss = time.perf_counter()
                        if self._stop.is_set():
                            break
                        committed = reboot or host.rebooted.is_set()
                        if (err == 995 or err in reader.HARD_REMOVAL_ERRORS or
                                reader.port_disconnected(selected, identity)):
                            reboot = committed or panic or host.reboot_sent.is_set() or host.linux_confirmed.is_set()
                            kick = err == 995 or reboot
                            state, message = "disconnected", f"{selected}: ReadFile {err}"
                            break
                        if ping is not None and ping.done():
                            ping = None
                        if first_read_error is None:
                            first_read_error = time.monotonic()
                        if time.monotonic() - first_read_error >= 3:
                            raise
                        self._stop.wait(0.01)
                        continue

                    first_read_error = None
                    now = time.monotonic()
                    if count:
                        block = read_buffer.raw[:count]
                        capture.write(block)
                        partial.extend(block)
                        visible = []
                        while (newline := partial.find(b"\n")) != -1:
                            line = bytes(partial[:newline + 1])
                            del partial[:newline + 1]
                            if host.feed(line):
                                continue
                            reboot |= line.rstrip(b"\r\n").endswith(reader.REBOOT_LINE)
                            panic |= bool(reader.KERNEL_PANIC_LINE.fullmatch(line))
                            visible.append(line)
                        if len(partial) > 65536:
                            visible.append(bytes(partial))
                            partial.clear()
                        if visible:
                            self.emit("u2s_log", text=decoder.decode(b"".join(visible)), path=str(archive))
                    elif now >= next_port_check:
                        next_port_check = now + 0.15
                        if reader.port_disconnected(selected, identity):
                            reboot |= panic or host.rebooted.is_set() or host.reboot_sent.is_set() or host.linux_confirmed.is_set()
                            kick = reboot
                            state, message = "disconnected", f"{selected}: USB port disconnected"
                            break

                    if ping is not None and ping.done():
                        try:
                            if ping.result() == (b"OK", b"PONG"):
                                last_pong = now
                                self.ready.set()
                        except (OSError, ValueError):
                            pass
                        ping = None
                    if self.ready.is_set() and now - last_pong > 10:
                        self.ready.clear()
                    if ((probe_existing or host.init_seen.is_set()) and ping is None and now >= next_probe and
                            not (reboot or panic or host.rebooted.is_set())):
                        ping = self.request(b"PING", timeout=1)
                        next_probe = now + (3 if self.ready.is_set() else 0.3)
                if partial:
                    self.emit("u2s_log", text=decoder.decode(bytes(partial), final=True), path=str(archive))
        except Exception as error:
            state, message = "error", f"U2S capture: {error}"
        finally:
            self.connected.clear()
            self.ready.clear()
            if host is not None:
                host.stop.set()
                host.reset_link()
            if last_loss is not None and handle is not None and state == "disconnected":
                while not self._write_lock.acquire(blocking=False):
                    reader.k32.CancelIoEx(handle, None)
                    if self._write_lock.acquire(timeout=0.005):
                        break
            else:
                self._write_lock.acquire()
            try:
                if self._serial is not None:
                    self._serial.close()
                    self._serial = None
                if handle is not None:
                    reader.k32.CloseHandle(handle)
            finally:
                self._write_lock.release()
            if last_loss is not None and state == "disconnected":
                message += f"; handle closed in {(time.perf_counter() - last_loss) * 1000:.1f} ms"
            with self._state_lock:
                self._host = None
                self._pool.shutdown(wait=False, cancel_futures=True)
                self._pool = None
                self._operations.shutdown(wait=False, cancel_futures=True)
                self._operations = None
                self._closed.set()
            self.emit("u2s_state", state=state, port=selected, message=message, reboot=reboot, kick=kick)
