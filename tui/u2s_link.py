"""Run log capture and authenticated controls over the same USB handle."""

import codecs
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import datetime
import os
import re
from threading import Event, Lock, Thread
import time

import u2s_protocol as protocol
from usb_linux import IO_ERROR, NO_DEVICE, SYS_USB, UsbError, open_u2s, ports, read_port


PANIC_LINE = re.compile(
    rb"(?:\[[ \t]*\d+\.\d+\][ \t]*)?(?:\[[ \t]*[CT]\d+\][ \t]*)?"
    rb"Kernel panic - not syncing:[ \t]+\S[^\r\n]*\r?\n"
)
REBOOT_LINE = b"Rebooting in 5 seconds.."
CAPTURE_BUFFER = 65536
PENDING_LINE_LIMIT = protocol.MAX_FILE_LINE + 4096


def failed(error):
    result = Future()
    result.set_exception(error)
    return result


class U2SLink:
    def __init__(self, archive_dir, key_path, emit):
        self.archive_dir, self.key_path, self.emit = archive_dir, key_path, emit
        self._stop = Event()
        self._write_lock = Lock()
        self._auth_lock = Lock()
        self._ops = ThreadPoolExecutor(max_workers=1, thread_name_prefix="U2S-control")
        self._heartbeat = ThreadPoolExecutor(max_workers=1, thread_name_prefix="U2S-ping")
        self._files = ThreadPoolExecutor(max_workers=1, thread_name_prefix="U2S-files")
        self._transport = self._host = None
        self._worker = None

    def start(self, *, probe_existing=False, previous_port=None, listen_port=None, listen_timeout=None):
        self._worker = Thread(target=self._capture,
                              args=(probe_existing, previous_port, listen_port, listen_timeout),
                              name="U2S-log", daemon=True)
        self._worker.start()

    def stop(self):
        self._stop.set()
        if self._worker is not None and self._worker.ident is not None:
            self._worker.join(timeout=3)
        else:
            self._shutdown()

    def submit(self, operation, *, parallel=False):
        return self._submit(self._heartbeat if parallel else self._ops, operation)

    def submit_file(self, operation):
        return self._submit(self._files, operation)

    def _submit(self, executor, operation):
        host = self._host
        if self._stop.is_set() or host is None or host.stop.is_set():
            return failed(OSError("U2S 连接已关闭"))
        try:
            return executor.submit(operation, host)
        except RuntimeError as error:
            return failed(error)

    def _shutdown(self):
        for executor in (self._ops, self._heartbeat, self._files):
            executor.shutdown(wait=False, cancel_futures=True)

    def request(self, verb, *fields, timeout=5, parallel=False):
        return self.submit(lambda host: self._request(host, verb, fields, timeout), parallel=parallel)

    def _write(self, payload, generation):
        with self._write_lock:
            host = self._host
            if (self._stop.is_set() or self._transport is None or host is None
                    or host.stop.is_set() or host.generation != generation):
                raise OSError("U2S 连接已关闭")
            self._transport.write(payload)

    def _authorize(self, host):
        with self._auth_lock:
            generation = host.generation
            if host.authenticated == generation:
                return
            if host.key is None:
                raise OSError("请用 --u2s-key 或 SPRD_U2S_KEY 配置控制密钥")
            with host.request(b"AUTH", host.key, generation=generation) as request:
                if host.receive(request, timeout=2) != (b"OK", b""):
                    raise OSError("U2S 密钥未获认证")
            if not host.transport_present.is_set() or host.generation != generation:
                raise OSError("认证时 U2S 连接已变更")
            host.authenticated = generation

    def _request(self, host, verb, fields=(), timeout=1):
        if verb not in {b"PING", b"CAPS"}:
            self._authorize(host)
        with host.request(verb, *fields) as request:
            deadline = time.monotonic() + timeout
            while (remaining := deadline - time.monotonic()) > 0:
                kind, value = host.receive(request, timeout=remaining)
                if kind == b"OK":
                    return kind, value
                if kind != b"DATA":
                    raise ValueError(f"无效 U2S 响应 {kind!r}")
            raise TimeoutError("等待 U2S 响应超时")

    def _ping(self, host, probe):
        pong = self._request(host, b"PING") == (b"OK", b"PONG")
        if pong and probe:
            if host.parallel_shell_ready.is_set():
                return pong, True
            try:
                _, features = self._request(host, b"CAPS")
                return pong, protocol.PARALLEL_SHELL_FEATURES.issubset(features.split(b","))
            except (OSError, ValueError):
                pass  # Older firmware only supports serialized control operations.
        return pong, False

    def _wait_port(self, previous_port):
        self.emit("u2s_state", state="waiting", message="等待 VP19 U2S 端口")
        deadline = time.monotonic() + 90
        missing = None
        node_deadline = 0
        while not self._stop.is_set():
            candidates = [port for port in ports() if port.u2s
                          and (previous_port is None or port.name == previous_port.name)]
            if previous_port is not None and previous_port in candidates:
                candidates.remove(previous_port)
            now = time.monotonic()
            if len(candidates) > 1:
                raise OSError("检测到多个 U2S 端口，请只保留目标 VP19")
            if candidates:
                port = candidates[0]
                if port.node.exists():
                    return port
                if port != missing:
                    missing, node_deadline = port, now + 1
                if now >= node_deadline:
                    raise FileNotFoundError(f"已识别 U2S，但缺少 {port.node}")
            else:
                missing = None
            if now >= deadline:
                raise TimeoutError("等待 U2S 端口超时")
            self._stop.wait(0.05)
        return None

    def _capture(self, probe_existing, previous_port, listen_port, listen_timeout):
        state, message = "stopped", "U2S 采集已停止"
        reboot = False
        port = None
        try:
            port = listen_port if listen_port is not None else self._wait_port(previous_port)
            if port is None:
                return
            try:
                key = protocol.read_key(self.key_path)
            except (OSError, ValueError):
                key = None
            with open_u2s(port) as transport:
                host = protocol.Host(self._write, key)
                host.authorize = lambda: self._authorize(host)
                host.transport_present.set()
                self._transport, self._host = transport, host
                try:
                    initial = b""
                    if listen_port is not None:
                        initial = self._listen_for_init(transport, host, listen_timeout)
                        if initial is None:
                            if not self._stop.is_set():
                                if transport.present():
                                    state, message = "probe_missed", "未收到 U2S 就绪包"
                                else:
                                    state, message = "disconnected", "U2S USB 已断开"
                            return
                        self.emit("u2s_state", state="waiting", message="已收到 U2S 就绪包，正在连接")
                    reboot = self._record(transport, host, probe_existing, initial=initial)
                    if not self._stop.is_set():
                        state, message = "disconnected", "U2S USB 已断开"
                finally:
                    host.stop.set()
                    host.reset_link()
                    with self._write_lock:
                        self._transport = self._host = None
        except OSError as error:
            if port is not None and (getattr(error, "code", None) == NO_DEVICE
                                     or read_port(SYS_USB / port.name) != port):
                state, message = "disconnected", "U2S USB 已断开"
            else:
                state, message = "error", str(error)
        finally:
            self._shutdown()
            self.emit("u2s_state", state=state, message=message, reboot=reboot, port=port)

    def _listen_for_init(self, transport, host, timeout):
        """Read advertisements without sending any U2S or FDL requests."""
        deadline = None if timeout is None else time.monotonic() + timeout
        pending = b""
        recent = bytearray()
        while not self._stop.is_set() and (deadline is None or time.monotonic() < deadline):
            block = transport.read()
            if not block:
                if not transport.present():
                    break
                continue
            recent.extend(block)
            del recent[:-CAPTURE_BUFFER]
            *lines, pending = (pending + block).split(b"\n")
            for line in lines:
                host.feed(line)
            if host.init_seen.is_set():
                return bytes(recent)
            if len(pending) > CAPTURE_BUFFER:
                pending = b""
        return None

    def _record(self, transport, host, probe_existing, *, initial=b""):
        self.archive_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        archive = self.archive_dir / datetime.now().strftime("%Y%m%d-%H%M%S-%f.bin")
        fd = os.open(archive, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        decoder = codecs.getincrementaldecoder("utf-8")("replace")
        pending = bytearray()
        reboot = control_ready = False
        ping = None
        next_ping = 0.0
        next_dtr = time.monotonic() + 2
        with os.fdopen(fd, "wb", buffering=0) as capture:
            self.emit("u2s_state", state="connected", path=str(archive),
                      message=f"USB {transport.port.name} 正在采集 U2S")
            while not self._stop.is_set():
                try:
                    block = initial or transport.read()
                    initial = b""
                except UsbError as error:
                    if error.code not in {IO_ERROR, NO_DEVICE} and transport.present():
                        raise
                    break

                now = time.monotonic()
                if block:
                    if capture.write(block) != len(block):
                        raise OSError("写入 U2S 原始日志不完整")
                    *lines, tail = block.split(b"\n")
                    if lines:
                        pending.extend(lines[0])
                        lines[0] = bytes(pending)
                        pending = bytearray(tail)
                    else:
                        pending.extend(tail)
                    visible = []
                    for line in lines:
                        log = host.feed(line + b"\n")
                        if log is not None:
                            reboot |= bool(PANIC_LINE.fullmatch(log)) or log.rstrip(b"\r\n").endswith(REBOOT_LINE)
                            visible.append(log)
                    if len(pending) > PENDING_LINE_LIMIT:
                        visible.append(pending)
                        pending = bytearray()
                    if visible:
                        self.emit("u2s_log", text=decoder.decode(b"".join(visible)))
                elif not transport.present():
                    break
                if now >= next_dtr:
                    try:
                        transport.assert_dtr()
                    except UsbError as error:
                        if error.code in {IO_ERROR, NO_DEVICE} or not transport.present():
                            break
                    next_dtr = now + 2

                if ping is not None and ping.done():
                    try:
                        pong, parallel_cradle = ping.result()
                    except (OSError, ValueError):
                        pong, parallel_cradle = False, False
                    ping = None
                    if pong and not control_ready:
                        control_ready = True
                        self.emit("u2s_ready", parallel_cradle=parallel_cradle or host.parallel_shell_ready.is_set())
                if ((probe_existing or host.init_seen.is_set()) and ping is None and now >= next_ping
                        and not (reboot or host.rebooted.is_set() or host.reboot_sent.is_set())):
                    ping = self._heartbeat.submit(self._ping, host, not control_ready)
                    next_ping = now + (3 if control_ready else 0.3)
            self.emit("u2s_log", text=decoder.decode(pending, final=True))
        return reboot or host.rebooted.is_set() or host.reboot_sent.is_set()
