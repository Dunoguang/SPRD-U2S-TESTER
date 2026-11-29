"""Coordinate FDL2 and U2S so that only one owns the device at a time."""

from dataclasses import dataclass
import math
from queue import Empty, SimpleQueue
import time
from typing import Optional

from cradle import CradleController
from reboot import RebootGate
from shell import ShellController
from spd_dump import CONNECT_WAIT, SpdDumpSession
from u2s_files import parse_command, run_transfer
from u2s_link import U2SLink
from usb_linux import DEV_USB, Port, ports, prepare_usb_node


FDL_TIMEOUT = 25
PORT_GRACE = 0.1
RESET_GRACE = 1.5
U2S_PROBE_TIMEOUT = 1.5


@dataclass
class FlashAttempt:
    mode: str
    port: Optional[Port]
    label: str
    deadline: Optional[float]
    monitor_port: bool
    missing_since: Optional[float] = None
    remaining: Optional[int] = None
    resetting: bool = False


@dataclass
class FlashRetry:
    mode: str
    port: Optional[Port]
    due: float
    handoff: bool = False


class TesterSession:
    def __init__(self, spd_dump, tool_dir, archive_dir, key_path, *, auto_pet=True, create_nodes=False):
        self.spd_dump, self.tool_dir = spd_dump, tool_dir
        self.archive_dir, self.key_path = archive_dir, key_path
        self.auto_pet = auto_pet
        self.create_nodes = create_nodes
        self.phase = "idle"
        self._events = SimpleQueue()
        self._generation = 0
        self._active = self._cradle = self._shell = None
        self._file_job = None
        self._flash_attempt = None
        self._flash_retry = None
        self._flash_count = 0
        self._next_node_check = 0.0
        self._node_error = None

    def _begin(self, phase):
        self.phase = phase
        self._generation += 1
        generation = self._generation

        def emit(kind, **data):
            self._events.put((generation, kind, data))

        self._emit = emit
        return emit

    def _flash(self, mode, present, *, retrying=False):
        if len(present) > 1:
            raise ValueError("spd_dump 检测到多个展锐设备，请只保留目标 VP19")
        if self.create_nodes and present:
            prepare_usb_node()
        self._flash_retry = None
        self._flash_count += 1
        port = present[0] if present else None
        label = "等待 Kick" if mode == "kick" else "等待直连"
        window = FDL_TIMEOUT if port else CONNECT_WAIT[mode] + 2
        self._flash_attempt = attempt = FlashAttempt(
            mode, port, label, time.monotonic() + window, mode == "direct",
        )
        emit = self._begin("flash")
        self._active = flash = SpdDumpSession(self.spd_dump, self.tool_dir, emit)
        attempt.remaining = window
        emit("flash_state", state="retrying" if retrying else "connecting",
             message=self._flash_status(attempt, window), trace=True)
        try:
            flash.start(mode)
        except (OSError, RuntimeError, ValueError):
            flash.stop()
            self._end()
            raise

    def _flash_status(self, attempt, seconds):
        prefix = "连接" if self._flash_count == 1 else f"重试 {self._flash_count - 1}"
        return f"{prefix} · {attempt.label} {seconds}s"

    def _queue_flash(self, mode, port, message, *, handoff=False, delay=0):
        self._flash_retry = FlashRetry(mode, port, time.monotonic() + delay, handoff)
        state = "connecting" if handoff or not self._flash_count else "retrying"
        self._begin("flash")("flash_state", state=state, message=message, trace=True)

    def _resume_flash(self, present=None):
        pending = self._flash_retry
        if time.monotonic() < pending.due:
            return
        present = ports() if present is None else present
        if len(present) == 1 and present[0].u2s and not pending.handoff:
            port = present[0]
            if self.create_nodes and not port.node.exists():
                prepare_usb_node()
            timeout = None if port == pending.port else U2S_PROBE_TIMEOUT
            self._u2s(listen_port=port, listen_timeout=timeout)
        elif present and pending.port not in present:
            # A new bus address on the same physical port is a new USB instance.
            self._flash(pending.mode, present, retrying=bool(self._flash_count))

    def _watch_flash(self):
        attempt = self._flash_attempt
        now = time.monotonic()
        if self._active.interrupt_pending(now) or not self._active.running:
            return
        present = ports()
        if len(present) == 1 and (attempt.port is None or not attempt.monitor_port):
            if attempt.port is None:
                attempt.deadline = now + FDL_TIMEOUT if attempt.deadline is not None else None
            attempt.port = present[0]
        if attempt.monitor_port and attempt.port is not None and attempt.port not in present:
            if attempt.missing_since is None:
                attempt.missing_since = now
            grace = RESET_GRACE if attempt.resetting else PORT_GRACE
            if now - attempt.missing_since >= grace:
                self._interrupt_flash("USB 已断开", reboot=attempt.resetting)
                return
        else:
            attempt.missing_since = None
        if attempt.deadline is not None:
            remaining = math.ceil(attempt.deadline - now)
            if now >= attempt.deadline:
                self._interrupt_flash("连接超时")
            elif remaining != attempt.remaining:
                attempt.remaining = remaining
                self._emit("flash_state", state="progress", message=self._flash_status(attempt, remaining))

    def _interrupt_flash(self, reason, *, reboot=False):
        if self._active.interrupt(reason, reboot=reboot):
            self._emit("flash_state", state="progress", message=f"{reason}，正在释放 USB")

    def _monitor_loader_port(self, attempt):
        if not attempt.monitor_port:
            present = ports()
            if len(present) == 1:
                attempt.port = present[0]
            attempt.monitor_port = True

    def _finish_flash(self, reason, *, retry=False, reboot=False):
        attempt = self._flash_attempt
        self._end()
        if reboot:
            self._u2s()
        elif retry:
            if attempt.port is None:
                self._queue_flash(attempt.mode, None, f"{reason}，准备重试", delay=0.1)
            else:
                message = "等待旧端口断开" if attempt.port in ports() else "准备 Kick"
                self._queue_flash("kick", attempt.port, f"{reason}，{message}")

    def _u2s(self, *, probe_existing=False, previous_port=None, listen_port=None, listen_timeout=None):
        emit = self._begin("probe" if listen_port is not None else "u2s")
        if listen_port is not None:
            emit("flash_state", state="progress", message="正在检测 U2S Shell 就绪包", trace=True)
        self._active = link = U2SLink(self.archive_dir, self.key_path, emit)
        try:
            link.start(probe_existing=probe_existing, previous_port=previous_port,
                       listen_port=listen_port, listen_timeout=listen_timeout)
        except (OSError, RuntimeError, ValueError):
            link.stop()
            self._end()
            raise

    def start(self, mode):
        if self.phase != "idle":
            return False
        self._flash_count = 0
        if self.create_nodes:
            DEV_USB.mkdir(parents=True, exist_ok=True)
        present = ports() if mode != "u2s" else []
        if mode == "auto":
            if len(present) > 1:
                raise ValueError("检测到多个展锐设备，请只保留目标 VP19")
            mode = "direct" if present else "kick"
        if mode == "u2s":
            if self.create_nodes:
                prepare_usb_node()
            self._u2s(probe_existing=True)
        else:
            self._queue_flash(mode, None, "等待展锐 USB 端口")
            self._resume_flash(present)
        return True

    def send_fdl(self, text):
        return self._active.send(text) if self.phase == "flash" and self._active is not None else False

    def send_shell(self, text):
        return self._shell.send(text) if self._shell is not None else False

    def send_file(self, text):
        if self.phase != "u2s" or self._active is None:
            return False
        if self._file_job is not None and not self._file_job.done():
            raise OSError("已有文件正在传输")
        operation, local, remote = parse_command(text)
        emit = self._emit
        last_update = 0.0

        def progress(offset, total):
            nonlocal last_update
            now = time.monotonic()
            if offset in (0, total) or now - last_update >= 0.25:
                last_update = now
                emit("file_transfer", state="progress", message=f"文件 {offset:,}/{total:,} 字节")

        def finished(future):
            try:
                future.result()
            except Exception as error:
                emit("file_transfer", state="error", message=str(error) or "文件传输中断")
            else:
                emit("file_transfer", state="done", message=f"传输完成  {local.name}")

        emit("file_transfer", state="progress", message=f"准备传输  {local.name}")
        job = self._active.submit_file(lambda host: run_transfer(host, operation, local, remote, progress))
        self._file_job = job
        job.add_done_callback(finished)
        return job

    def set_auto_pet(self, enabled):
        self.auto_pet = enabled
        if self._cradle is not None:
            self._cradle.set_auto(enabled)
        if not enabled:
            self._start_shell()
        return True

    def reboot(self):
        return self._cradle.reboot() if self._cradle is not None else False

    def _controls(self, parallel_cradle):
        gate = RebootGate()
        self._cradle = CradleController(self._active, self._emit, reboot_gate=gate,
                                        parallel=parallel_cradle)
        self._reboot_gate = gate
        self._cradle.set_auto(self.auto_pet)
        self._cradle.start()
        if parallel_cradle or not self.auto_pet:
            self._start_shell()

    def _start_shell(self):
        if self._cradle is None or self._shell is not None:
            return
        # Older firmware shares its sole operation slot with cradle EXEC.
        persistent = self._cradle.parallel or not self._cradle.ready
        self._shell = ShellController(self._active, self._emit, cradle=self._cradle,
                                      reboot_gate=self._reboot_gate,
                                      persistent=persistent)
        if persistent and not self._cradle.parallel:
            self._cradle.set_shell_active(True)
        self._shell.start()

    def _end(self):
        for control in (self._shell, self._cradle):
            if control is not None:
                control.stop()
        self._cradle = self._shell = self._active = None
        self._file_job = None
        self._flash_attempt = self._flash_retry = None
        self.phase = "idle"
        self._generation += 1

    def stop(self):
        active, shell = self._active, self._shell
        self._end()
        try:
            if shell is not None:
                shell.wait_closed()
        finally:
            if active is not None:
                active.stop()

    def _advance(self, kind, data):
        state = data.get("state")
        if kind in {"flash_state", "flash_progress", "flash_command"} and self._flash_attempt is not None:
            self._advance_flash(kind, state, data)
        elif kind == "u2s_state" and self.phase == "probe":
            self._advance_probe(state, data)
        elif kind == "u2s_state" and state in {"disconnected", "error", "stopped"}:
            self._end()
            if state == "disconnected":
                if data.get("reboot"):
                    self._flash_count = 0
                    self._queue_flash("kick", data.get("port"), "等待旧 U2S 端口断开", handoff=True)
                else:
                    self._u2s(probe_existing=True, previous_port=data.get("port"))
        elif kind == "u2s_ready":
            self._controls(data.get("parallel_cradle", False))
        elif kind == "cradle_state" and state in {"ready", "unavailable"}:
            self._start_shell()
        elif kind == "shell_state" and state == "unavailable" and self._cradle is not None:
            self._cradle.set_shell_active(False)

    def _advance_probe(self, state, data):
        if state == "connected":
            self.phase = "u2s"
            self._flash_retry = None
        elif state in {"probe_missed", "disconnected", "error", "stopped"}:
            pending = self._flash_retry
            self._end()
            if state == "probe_missed" and ports() == [data["port"]]:
                self._flash(pending.mode, [data["port"]], retrying=bool(self._flash_count))
            else:
                self._queue_flash(pending.mode, pending.port, data["message"],
                                  delay=1 if state == "error" else 0)

    def _advance_flash(self, kind, state, data):
        attempt = self._flash_attempt
        if kind == "flash_progress" and attempt.deadline is not None:
            wait = data["wait"]
            if wait is None:
                self._monitor_loader_port(attempt)
                attempt.label = "FDL 握手"
                window = FDL_TIMEOUT
            elif attempt.mode == "kick":
                attempt.label = "等待下载端口"
                window = wait + 2
            else:
                return
            attempt.deadline = time.monotonic() + window
            attempt.remaining = None
        elif kind == "flash_command":
            attempt.resetting = data.get("reboot", False)
        elif state == "ready":
            self._monitor_loader_port(attempt)
            attempt.deadline = None
            attempt.resetting = False
        elif state in {"exited", "error"}:
            if data.get("host_error"):
                self._end()
                self._queue_flash(attempt.mode, None, "spd_dump 启动失败，3 秒后重试", delay=3)
            else:
                lost = data.get("usb_lost") or (attempt.port is not None and attempt.port not in ports())
                reason = "USB 已断开" if lost else ("直连失败" if attempt.mode == "direct" else "Kick 失败")
                if data.get("interrupted"):
                    reason = data["message"]
                self._finish_flash(reason, retry=lost or data.get("retry"),
                                   reboot=data.get("reboot") or (lost and attempt.resetting))

    def events(self):
        if self.create_nodes and self.phase != "idle" and time.monotonic() >= self._next_node_check:
            self._next_node_check = time.monotonic() + 0.1
            try:
                prepare_usb_node()
            except (OSError, ValueError) as error:
                message = f"USB 节点：{error}"
                if self._node_error != message:
                    yield "error", {"message": message}
                self._node_error = message
            else:
                self._node_error = None
        for _ in range(256):
            try:
                generation, kind, data = self._events.get_nowait()
            except Empty:
                break
            if generation != self._generation:
                continue
            if kind == "flash_state" and data.get("state") == "ready" and self._flash_count > 1:
                data = {**data, "retries": self._flash_count - 1}
            yield kind, data
            try:
                self._advance(kind, data)
            except (OSError, RuntimeError, ValueError) as error:
                yield "error", {"message": str(error)}
        if self._flash_attempt is not None:
            try:
                self._watch_flash()
            except (OSError, RuntimeError, ValueError) as error:
                yield "error", {"message": str(error)}
        elif self._flash_retry is not None and self.phase == "flash":
            try:
                self._resume_flash()
            except (OSError, RuntimeError, ValueError) as error:
                self._end()
                yield "error", {"message": str(error)}
