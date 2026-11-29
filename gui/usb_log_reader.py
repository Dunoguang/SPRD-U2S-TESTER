"""read_com_log.py - timestamped raw reader for the SPRD U2S "calibrate/log" port.

Keeps a read URB permanently armed (1-byte blocking reads, no timeouts), records
byte arrival times, and watches whether the COM port itself disappears - which is
what tells us the difference between:
    the device stopped sending        (port stays present, no bytes)
    the USB link/port went away       (port disappears from Windows)
"""
import ctypes
import ctypes.wintypes as wt
import argparse
import re
import sys
import threading
import time

k32 = ctypes.WinDLL("kernel32", use_last_error=True)
advapi = ctypes.WinDLL("advapi32", use_last_error=True)

GENERIC_READ = 0x80000000
GENERIC_WRITE = 0x40000000
OPEN_EXISTING = 3
INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
SETDTR = 5
CLRDTR = 6
CLRRTS = 7
REBOOT_LINE = b"Rebooting in 5 seconds.."
READ_ABORTED = 995
# Explicit handoff to callers that know how to resume in kick mode.
KICK_REQUIRED_EXIT = 5
KERNEL_PANIC_LINE = re.compile(
    rb"(?:\[[ \t]*\d+\.\d+\][ \t]*)?"
    rb"(?:\[[ \t]*[CT]\d+\][ \t]*)?"
    rb"Kernel panic - not syncing:[ \t]+\S[^\r\n]*\r?\n"
)
HARD_REMOVAL_ERRORS = {6, 55, 433, 1167, 1617}


class COMMTIMEOUTS(ctypes.Structure):
    _fields_ = [("ReadIntervalTimeout", wt.DWORD),
                ("ReadTotalTimeoutMultiplier", wt.DWORD),
                ("ReadTotalTimeoutConstant", wt.DWORD),
                ("WriteTotalTimeoutMultiplier", wt.DWORD),
                ("WriteTotalTimeoutConstant", wt.DWORD)]


k32.CreateFileW.argtypes = [wt.LPCWSTR, wt.DWORD, wt.DWORD, ctypes.c_void_p,
                            wt.DWORD, wt.DWORD, ctypes.c_void_p]
k32.CreateFileW.restype = wt.HANDLE
k32.SetCommTimeouts.argtypes = [wt.HANDLE, ctypes.POINTER(COMMTIMEOUTS)]
k32.ReadFile.argtypes = [wt.HANDLE, ctypes.c_void_p, wt.DWORD,
                         ctypes.POINTER(wt.DWORD), ctypes.c_void_p]
k32.EscapeCommFunction.argtypes = [wt.HANDLE, wt.DWORD]
k32.CloseHandle.argtypes = [wt.HANDLE]
k32.CancelIoEx.argtypes = [wt.HANDLE, ctypes.c_void_p]


def present_ports():
    import winreg
    out = {}
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                            r"HARDWARE\DEVICEMAP\SERIALCOMM") as k:
            i = 0
            while True:
                try:
                    name, val, _ = winreg.EnumValue(k, i)
                except OSError:
                    break
                out[val] = name
                i += 1
    except OSError:
        pass
    return out


def open_serial(port, flags=0):
    return k32.CreateFileW("\\\\.\\" + port, GENERIC_READ | GENERIC_WRITE, 0,
                           None, OPEN_EXISTING, flags, None)


def configure_serial(handle):
    t = COMMTIMEOUTS(0, 0, 0, 0, 0)  # Block until 1 byte.
    k32.SetCommTimeouts(handle, ctypes.byref(t))
    # The U2S gadget opens on wValue == 1 (DTR set and RTS clear).
    k32.EscapeCommFunction(handle, CLRRTS)
    k32.EscapeCommFunction(handle, SETDTR)


def port_disconnected(port, device):
    current_device = present_ports().get(port)
    return current_device is None or (device is not None and current_device != device)


def watch_disconnect(handle, port, device, stop, disconnected, armed):
    # ReadFile blocks when no more logs arrive. Cancel only this serial
    # handle after the selected device has disappeared.
    while not stop.wait(0.05):
        if disconnected.is_set() or port_disconnected(port, device):
            disconnected.set()
            if armed.is_set():
                k32.CancelIoEx(handle, None)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--until-reboot", action="store_true")
    parser.add_argument("--kick-handoff", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--u2s-control", action="store_true")
    parser.add_argument("--u2s-shell", action="store_true",
                        help="open the authenticated shell when U2S is ready")
    parser.add_argument("--u2s-key")
    parser.add_argument("port", nargs="?", default="COM11")
    parser.add_argument("duration_or_output", nargs="?")
    parser.add_argument("output", nargs="?")
    args = parser.parse_intermixed_args()
    port = args.port
    until_reboot = args.until_reboot
    if until_reboot and args.output is not None:
        parser.error("--until-reboot accepts a port and output file")
    if args.u2s_control and not until_reboot:
        parser.error("--u2s-control requires --until-reboot")
    if args.u2s_key and not args.u2s_control:
        parser.error("--u2s-key requires --u2s-control")
    if args.u2s_shell and (not args.u2s_key or not sys.stdin.isatty() or not sys.stdout.isatty()):
        parser.error("--u2s-shell requires a key and an interactive console")
    if until_reboot:
        secs = 90.0
        outbin = args.duration_or_output or "usblog.bin"
    else:
        secs = float(args.duration_or_output or "90")
        outbin = args.output or "usblog.bin"

    host = None
    serial_io = None
    io_lock = threading.Lock()
    if args.u2s_control:
        from u2s_host import Host, read_key
        from u2s_serial import FILE_FLAG_OVERLAPPED, SerialIO

        def capture_open(candidate):
            return open_serial(candidate, FILE_FLAG_OVERLAPPED)

        def host_send(data, generation):
            with io_lock:
                if serial_io is None or not host.transport_present.is_set() or generation != host.generation:
                    raise OSError("U2S port is unavailable")
                serial_io.write(data)

        try:
            key = read_key(args.u2s_key) if args.u2s_key else None
        except (OSError, ValueError) as error:
            parser.error(str(error))
        host = Host(host_send, key, auto_shell=True) if args.u2s_shell else Host(host_send, key)
    else:
        capture_open = open_serial

    t0 = time.time()

    def stamp():
        return "%8.3f" % (time.time() - t0)

    print("[%s] ports now: %s" % (stamp(), present_ports()), flush=True)

    auto = port.upper() == "AUTO"
    if auto:
        print("[%s] AUTO: only the SPRD U2S port ('sprd_usbcomm') is a "
              "candidate - never COM1/other COM ports" % stamp(), flush=True)

    h = INVALID_HANDLE_VALUE
    chosen_dev = ""
    deadline = t0 + max(45.0, min(secs, 180.0))   # wait for enumeration
    if until_reboot:
        print("[%s] waiting for the reboot message and USB disconnect" % stamp(),
              flush=True)

    last_snapshot = None
    while time.time() < deadline:
        ports = present_ports()
        if auto:
            cands = [p for p, dev in ports.items() if "sprd" in dev.lower()]
        else:
            cands = [port]
        if cands != last_snapshot:
            print("[%s] candidates: %s" % (stamp(), cands), flush=True)
            last_snapshot = cands
        for c in cands:
            h = capture_open(c)
            if h != INVALID_HANDLE_VALUE:
                port = c
                chosen_dev = present_ports().get(c) or ports.get(c)
                break
            h = INVALID_HANDLE_VALUE
        if h != INVALID_HANDLE_VALUE:
            break
        time.sleep(0.025)
    if h == INVALID_HANDLE_VALUE:
        print("[%s] open %s FAILED err=%d" % (stamp(), port, ctypes.get_last_error()),
              flush=True)
        return 2
    configure_serial(h)
    print("[%s] %s OPEN%s: RTS cleared, DTR set (wValue=1), "
          "blocking 1-byte reads"
          % (stamp(), port, (" [%s]" % chosen_dev) if chosen_dev else ""),
          flush=True)

    n = wt.DWORD(0)
    buf = ctypes.create_string_buffer(1)
    total = 0
    line = bytearray()
    last_poll = 0.0
    ports = present_ports()
    reboot_seen = False
    panic_seen = False
    disconnected = threading.Event()
    stop_watcher = threading.Event()
    watch_armed = threading.Event()
    watcher = None
    capture_reason = None
    read_loss_at = None
    read_aborted = False
    transient_since = None

    def expected_transition():
        if reboot_seen:
            return "kernel reboot message received"
        if host is not None:
            if host.rebooted.is_set():
                return "init acknowledged reboot"
            if host.reboot_sent.is_set():
                return "authenticated reboot command was sent"
            if host.linux_confirmed.is_set():
                return "Linux init had responded to heartbeat"
        return None

    def disconnect_transition():
        transition = expected_transition()
        if transition is None and panic_seen:
            return "kernel panic message received"
        return transition

    def start_watcher():
        nonlocal watcher
        stop_watcher.clear()
        watcher = threading.Thread(
            target=watch_disconnect,
            args=(h, port, chosen_dev, stop_watcher, disconnected, watch_armed),
            daemon=True,
        )
        watcher.start()

    def start_serial_io():
        nonlocal serial_io, panic_seen
        panic_seen = False
        disconnected.clear()
        watch_armed.clear()
        if host is not None:
            with io_lock:
                serial_io = SerialIO(h)
                host.transport_present.set()
            start_watcher()

    def close_serial():
        nonlocal h, watcher, serial_io
        if host is not None:
            host.reset_link()
        if watcher is not None:
            stop_watcher.set()
            watcher.join()
            watcher = None
        if host is not None:
            # Don't wait for the pending writer's normal 2-second timeout on
            # a handle known to be gone. The writer drains its own OVERLAPPED.
            if read_loss_at is not None and h != INVALID_HANDLE_VALUE:
                while not io_lock.acquire(blocking=False):
                    k32.CancelIoEx(h, None)
                    if io_lock.acquire(timeout=0.005):
                        break
            else:
                io_lock.acquire()
            try:
                if serial_io is not None:
                    serial_io.close()
                    serial_io = None
            finally:
                io_lock.release()
        if h != INVALID_HANDLE_VALUE:
            k32.CloseHandle(h)
            h = INVALID_HANDLE_VALUE
        line.clear()

    resume_recovery = False
    try:
        start_serial_io()
        if host is not None:
            host.start()
        with open(outbin, "wb") as f:
            while until_reboot or time.time() - t0 < secs:
                now = time.time()
                if now - last_poll > 1.0:
                    last_poll = now
                    p = present_ports()
                    if p != ports:
                        print("[%s] *** PORT SET CHANGED: %s -> %s" % (stamp(), ports, p),
                              flush=True)
                        ports = p
                if h == INVALID_HANDLE_VALUE:
                    if reboot_seen and port_disconnected(port, chosen_dev):
                        capture_reason = "kernel reboot message received, then USB disconnected"
                        break
                    current = present_ports()
                    candidates = [port]
                    if auto and host is not None:
                        candidates = sorted(
                            (candidate for candidate, device in current.items() if "sprd_usbcomm" in device.lower()),
                            key=lambda candidate: candidate != port,
                        )
                    for candidate in candidates:
                        h = capture_open(candidate)
                        if h != INVALID_HANDLE_VALUE:
                            port = candidate
                            break
                    if h == INVALID_HANDLE_VALUE:
                        time.sleep(0.025)
                        continue
                    chosen_dev = present_ports().get(port) or current.get(port)
                    configure_serial(h)
                    start_serial_io()
                    transient_since = None
                    print("[%s] reopened %s (RTS cleared, DTR set)" % (stamp(), port),
                          flush=True)

                if reboot_seen and watcher is None:
                    watch_armed.set()
                    start_watcher()

                if serial_io is None:
                    ok = k32.ReadFile(h, buf, 1, ctypes.byref(n), None)
                    err = ctypes.get_last_error() if not ok else 0
                else:
                    try:
                        n.value = serial_io.read(buf)
                        ok = True
                        err = 0
                    except OSError as error:
                        ok = False
                        err = getattr(error, "winerror", None) or error.errno or 0
                if not ok:
                    failure_at = time.perf_counter()
                    if not panic_seen or transient_since is None:
                        print("[%s] ReadFile FAILED err=%d (device removed?)" % (stamp(), err),
                              flush=True)
                    # In the cycle, this aborted read is the kick handoff. The
                    # COM map may still show the old entry or already show U-Boot.
                    reboot_committed = reboot_seen or (host is not None and host.rebooted.is_set())
                    if until_reboot and err == READ_ABORTED and (args.kick_handoff or reboot_committed):
                        read_loss_at = failure_at
                        read_aborted = True
                        transition = disconnect_transition()
                        capture_reason = f"serial read aborted (Win32 {err})"
                        if transition:
                            capture_reason = f"{transition}, then {capture_reason}"
                        break
                    port_lost = disconnected.is_set() or port_disconnected(port, chosen_dev)
                    hard_loss = host is not None and err in HARD_REMOVAL_ERRORS
                    transition = disconnect_transition() if port_lost else expected_transition()
                    if transition and (port_lost or hard_loss):
                        read_loss_at = failure_at
                        condition = "USB port disconnected" if port_lost else f"serial handle removed (Win32 {err})"
                        capture_reason = f"{transition}, then {condition}"
                        break
                    if panic_seen:
                        # The read error can precede the registry change. Keep this
                        # handle and its panic evidence while the old tuple remains.
                        if transient_since is None:
                            transient_since = time.monotonic()
                        elif time.monotonic() - transient_since >= 3:
                            print(f"[{stamp()}] serial read keeps failing without USB removal; stopping capture",
                                  file=sys.stderr, flush=True)
                            return 3
                        time.sleep(0.01)
                        continue
                    if host is not None and not (port_lost or hard_loss):
                        if transient_since is None:
                            transient_since = time.monotonic()
                        elif time.monotonic() - transient_since >= 3:
                            print(f"[{stamp()}] serial read keeps failing without USB removal; stopping capture",
                                  file=sys.stderr, flush=True)
                            return 3
                        time.sleep(0.01)
                        continue
                    close_serial()
                    continue
                if not n.value:
                    if disconnected.is_set():
                        transition = disconnect_transition()
                        if transition:
                            capture_reason = f"{transition}, then USB port disconnected"
                            break
                        close_serial()
                    continue

                transient_since = None
                b = buf.raw[:n.value]
                f.write(b)
                f.flush()
                total += len(b)
                line += b
                if line.endswith(b"\n"):
                    seg = bytes(line)
                    line.clear()
                    control_line = host is not None and host.feed(seg)
                    if not control_line and (host is None or (
                            not host.shell_active.is_set() and seg not in (b"\n", b"\r\n"))):
                        print("[%s] +%d  %s" % (stamp(), total, repr(seg)), flush=True)
                    if host is not None and host.rebooted.is_set():
                        reboot_seen = True
                    elif until_reboot and not reboot_seen and seg.rstrip(b"\r\n").endswith(REBOOT_LINE):
                        reboot_seen = True
                        print("[%s] reboot message received, waiting for %s to disconnect"
                              % (stamp(), port), flush=True)
                    if host is not None and not panic_seen and KERNEL_PANIC_LINE.fullmatch(seg):
                        panic_seen = True
                    if panic_seen or expected_transition() is not None:
                        watch_armed.set()
    finally:
        if host is not None:
            resume_recovery = args.u2s_shell and host.panic_acknowledged.is_set()
            host.stop.set()
        close_serial()
        if read_loss_at is not None:
            elapsed_ms = (time.perf_counter() - read_loss_at) * 1000
            print(f"[{stamp()}] {port} handle closed (+{elapsed_ms:.1f} ms after read failure)", flush=True)

    if reboot_seen and host is None:
        print("[%s] %s disconnected after reboot message" % (stamp(), port), flush=True)
    elif capture_reason is not None:
        print(f"[{stamp()}] {port} released: {capture_reason}", flush=True)
    print("[%s] done, %d bytes total -> %s" % (stamp(), total, outbin), flush=True)
    if args.kick_handoff and read_aborted:
        return KICK_REQUIRED_EXIT
    if resume_recovery:
        from u2s_host import PANIC_RECOVERY_EXIT

        return PANIC_RECOVERY_EXIT
    if args.kick_handoff and until_reboot and (capture_reason is not None or reboot_seen):
        return KICK_REQUIRED_EXIT
    return 0


if __name__ == "__main__":
    sys.exit(main())
