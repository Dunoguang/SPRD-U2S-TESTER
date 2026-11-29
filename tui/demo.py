"""Sample events for exploring the TUI without opening USB or running spd_dump."""

from collections import deque
from concurrent.futures import Future
import time


class DemoSession:
    def __init__(self, auto_pet):
        self.auto_pet = auto_pet
        self.phase = "idle"
        self.queue = deque()

    def emit(self, kind, **data):
        self.queue.append((kind, data))

    def events(self):
        while self.queue:
            yield self.queue.popleft()

    def start(self, mode):
        if self.phase != "idle":
            return False
        if mode == "u2s":
            self.phase = "u2s"
            self.emit("u2s_state", state="waiting", message="等待 U2S 端口")
            self.emit("u2s_state", state="connected", message="演示 USB 1-1 · U2S 已连接")
            self.emit("u2s_log", text=("USB SERIAL PORT OPENED\n"
                                       "[    0.000000] Booting Linux on physical CPU 0x0\n"
                                       "[    0.000000] Linux version 7.3.5\n"
                                       "[    1.201374] Run /init as init process\n"
                                       "[   12.641082] systemd[1]: Reached target Multi-User System.\n"))
            self.emit("shell_output", text="[arch root@vp19 /]# ", new_session=True)
            self.emit("shell_state", state="ready", ready=True, message="U2S Shell 已连接")
            self.set_auto_pet(self.auto_pet)
        else:
            self.phase = "flash"
            self.emit("flash_state", state="connecting", message="演示 spd_dump 正在连接")
            self.emit("flash_output", text="spd_dump\n设备已进入 FDL2\nFDL2 >")
            self.emit("flash_state", state="ready", message="演示 FDL2 · 输入 reset 查看日志")
        return True

    def send_fdl(self, text):
        if self.phase != "flash":
            return False
        self.emit("flash_output", text=" " + text + "\n")
        if text.strip() in {"reset", "reboot", "reboot-recovery", "reboot-fastboot"}:
            self.emit("flash_state", state="exited", message="spd_dump 已退出（0）")
            self.phase = "idle"
            self.start("u2s")
        else:
            self.emit("flash_output", text="演示命令已提交\nFDL2 >")
            self.emit("flash_state", state="ready", message="演示 FDL2 已连接")
        return True

    def send_shell(self, text):
        if self.phase != "u2s":
            return False
        self.emit("shell_output", text=text + "\n")
        if text.strip() == "exit":
            self.reboot()
        else:
            self.emit("shell_output", text="演示 Shell 响应\n[arch root@vp19 /]# ")
        result = Future()
        result.set_result(None)
        return result

    def send_file(self, text):
        if self.phase != "u2s":
            return False
        self.emit("file_transfer", state="done", message=f"演示传输完成  {text}")
        return True

    def set_auto_pet(self, enabled):
        self.auto_pet = enabled
        if self.phase == "u2s":
            self.emit("cradle_state", state="ready", ready=True, message="演示摇篮已连接")
            if enabled:
                self.emit("cradle_pet", ack_at=time.time())
        return True

    def reboot(self):
        if self.phase != "u2s":
            return False
        self.emit("u2s_state", state="disconnected", message="演示 USB 已断开")
        self.phase = "idle"
        return self.start("kick")

    def stop(self):
        self.phase = "idle"
