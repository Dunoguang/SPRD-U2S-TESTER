"""VP19 USB port discovery and Linux libusb bulk transport."""

from contextlib import contextmanager
import ctypes as c
from dataclasses import dataclass
import os
from pathlib import Path
import stat


SYS_USB = Path("/sys/bus/usb/devices")
DEV_USB = Path("/dev/bus/usb")
VID, PID = 0x1782, 0x4D00
U2S_REVISION = 0x2416
INTERFACE, EP_IN, EP_OUT = 0, 0x85, 0x06
IO_ERROR, NO_DEVICE, BUSY, TIMEOUT, PIPE = -1, -4, -6, -7, -9
WRITE_SLICE = 8192


@dataclass(frozen=True)
class Port:
    name: str
    bus: int
    address: int
    revision: int

    @property
    def node(self):
        return DEV_USB / f"{self.bus:03d}" / f"{self.address:03d}"

    @property
    def u2s(self):
        return self.revision == U2S_REVISION


def read_port(path):
    try:
        vendor = int((path / "idVendor").read_text().strip(), 16)
        product = int((path / "idProduct").read_text().strip(), 16)
        if (vendor, product) == (VID, PID):
            return Port(path.name, int((path / "busnum").read_text()),
                        int((path / "devnum").read_text()),
                        int((path / "bcdDevice").read_text().strip(), 16))
    except (OSError, ValueError):
        pass  # The kernel may remove the entry while we read it.
    return None


def ports():
    return [port for path in sorted(SYS_USB.glob("*")) if (port := read_port(path))]


def prepare_usb_node():
    """In a restricted /dev tree, supply the node for the enumerated device."""
    present = ports()
    if len(present) != 1:
        return
    port = present[0]
    node = port.node
    if node.exists():
        return
    sysfs = SYS_USB / port.name
    try:
        major, minor = map(int, (sysfs / "dev").read_text().strip().split(":"))
    except FileNotFoundError:
        return  # The device re-enumerated between the two sysfs reads.
    if major != 189 or read_port(sysfs) != port:
        return
    node.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.mknod(node, stat.S_IFCHR | 0o600, os.makedev(major, minor))
    except FileExistsError:
        pass  # udev may have created it in the meantime.


class UsbError(OSError):
    def __init__(self, library, operation, code):
        self.code = code
        name = library.libusb_error_name(code).decode("ascii", "replace")
        hint = {-3: "，请检查 USB 设备节点权限", -6: "，接口可能正被其他程序占用"}.get(code, "")
        super().__init__(f"{operation}：{name}{hint}")


class Descriptor(c.Structure):
    _fields_ = [
        ("length", c.c_uint8), ("type", c.c_uint8), ("usb_version", c.c_uint16),
        ("device_class", c.c_uint8), ("subclass", c.c_uint8),
        ("protocol", c.c_uint8), ("packet_size", c.c_uint8),
        ("vendor", c.c_uint16), ("product", c.c_uint16), ("revision", c.c_uint16),
        ("manufacturer", c.c_uint8), ("product_string", c.c_uint8),
        ("serial", c.c_uint8), ("configurations", c.c_uint8),
    ]


def load_libusb():
    lib = c.CDLL("libusb-1.0.so.0")
    ptr, integer = c.c_void_p, c.c_int
    pointer = c.POINTER
    signatures = {
        "init": (integer, pointer(ptr)),
        "exit": (None, ptr),
        "get_device_list": (c.c_ssize_t, ptr, pointer(pointer(ptr))),
        "free_device_list": (None, pointer(ptr), integer),
        "get_device_descriptor": (integer, ptr, pointer(Descriptor)),
        "get_bus_number": (c.c_uint8, ptr),
        "get_device_address": (c.c_uint8, ptr),
        "open": (integer, ptr, pointer(ptr)),
        "close": (None, ptr),
        "set_auto_detach_kernel_driver": (integer, ptr, integer),
        "kernel_driver_active": (integer, ptr, integer),
        "detach_kernel_driver": (integer, ptr, integer),
        "attach_kernel_driver": (integer, ptr, integer),
        "claim_interface": (integer, ptr, integer),
        "release_interface": (integer, ptr, integer),
        "error_name": (c.c_char_p, integer),
        "control_transfer": (integer, ptr, c.c_uint8, c.c_uint8, c.c_uint16,
                             c.c_uint16, ptr, c.c_uint16, c.c_uint),
        "bulk_transfer": (integer, ptr, c.c_ubyte, ptr, integer, pointer(integer), c.c_uint),
        "clear_halt": (integer, ptr, c.c_ubyte),
    }
    for name, (result, *args) in signatures.items():
        function = getattr(lib, f"libusb_{name}")
        function.restype, function.argtypes = result, args
    return lib


def check(lib, operation, result):
    if result < 0:
        raise UsbError(lib, operation, result)
    return result


def open_device(lib, context, port):
    devices = c.POINTER(c.c_void_p)()
    count = check(lib, "枚举 USB", lib.libusb_get_device_list(context, c.byref(devices)))
    try:
        for index in range(count):
            device = devices[index]
            if (lib.libusb_get_bus_number(device), lib.libusb_get_device_address(device)) != (port.bus, port.address):
                continue
            descriptor = Descriptor()
            check(lib, "读取 USB 描述符", lib.libusb_get_device_descriptor(device, c.byref(descriptor)))
            if (descriptor.vendor, descriptor.product, descriptor.revision) != (VID, PID, U2S_REVISION):
                break
            handle = c.c_void_p()
            check(lib, f"打开 {port.node}", lib.libusb_open(device, c.byref(handle)))
            return handle
    finally:
        lib.libusb_free_device_list(devices, 1)
    raise UsbError(lib, "查找 U2S 设备", NO_DEVICE)


@contextmanager
def open_u2s(port):
    if not port.node.exists():
        raise FileNotFoundError(f"sysfs 已识别 U2S，当前 Linux 环境缺少 {port.node}")
    lib = load_libusb()
    context = c.c_void_p()
    check(lib, "初始化 libusb", lib.libusb_init(c.byref(context)))
    try:
        handle = open_device(lib, context, port)
        detached = False
        try:
            lib.libusb_set_auto_detach_kernel_driver(handle, 1)
            result = lib.libusb_claim_interface(handle, INTERFACE)
            if result == BUSY and lib.libusb_kernel_driver_active(handle, INTERFACE) == 1:
                check(lib, "分离 U2S 内核驱动", lib.libusb_detach_kernel_driver(handle, INTERFACE))
                detached = True
                result = lib.libusb_claim_interface(handle, INTERFACE)
            check(lib, "占用 U2S 接口", result)
            try:
                pipe = BulkPort(lib, handle, port)
                pipe.assert_dtr()
                yield pipe
            finally:
                lib.libusb_release_interface(handle, INTERFACE)
        finally:
            if detached:
                lib.libusb_attach_kernel_driver(handle, INTERFACE)
            lib.libusb_close(handle)
    finally:
        lib.libusb_exit(context)


class BulkPort:
    def __init__(self, lib, handle, port):
        self.lib, self.handle, self.port = lib, handle, port
        self.buffer = c.create_string_buffer(4096)
        self.cleared_halt = False
        self.write_needs_sync = False

    def present(self):
        return read_port(SYS_USB / self.port.name) == self.port

    def assert_dtr(self):
        result = self.lib.libusb_control_transfer(self.handle, 0x21, 0x22, 1,
                                                  INTERFACE, None, 0, 200)
        # Linux can inherit working bulk endpoints without answering EP0.
        if result == TIMEOUT:
            return
        check(self.lib, "打开 U2S 日志端口 (DTR=1)", result)

    def read(self):
        size = c.c_int()
        result = self.lib.libusb_bulk_transfer(self.handle, EP_IN, self.buffer,
                                               len(self.buffer), c.byref(size), 500)
        if result == PIPE and not self.cleared_halt:
            self.cleared_halt = True
            check(self.lib, "恢复 U2S 读端点", self.lib.libusb_clear_halt(self.handle, EP_IN))
        elif result != TIMEOUT:
            check(self.lib, "读取 U2S", result)
        return self.buffer[:size.value]

    def write(self, payload):
        # Keep each USB write within the timeout budget. The caller holds the
        # link's write lock across all slices of this protocol frame.
        if self.write_needs_sync:
            self._write_slice(b"   \n")
        for offset in range(0, len(payload), WRITE_SLICE):
            self.write_needs_sync = True
            self._write_slice(payload[offset:offset + WRITE_SLICE])
        self.write_needs_sync = False

    def _write_slice(self, payload):
        size = c.c_int()
        result = self.lib.libusb_bulk_transfer(self.handle, EP_OUT, c.c_char_p(payload),
                                               len(payload), c.byref(size), 500)
        check(self.lib, "写入 U2S", result)
        if size.value != len(payload):
            raise OSError(f"U2S 写入不完整（{size.value}/{len(payload)} 字节）")
