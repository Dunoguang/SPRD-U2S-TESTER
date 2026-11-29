"""Line protocol for controlling the local U2S test init during log capture."""

import base64
import binascii
import codecs
from contextlib import contextmanager, suppress
import ctypes
from ctypes import wintypes
from dataclasses import dataclass
import os
from pathlib import Path
import queue
import re
import secrets
import shlex
import sys
import tempfile
import threading
import time


FRAME = re.compile(rb"U2S/1 ([0-9a-f]{8}) (READY|DATA|OK|ERR)(?: ([!-~]+))?")
CHUNK_SIZE = 768
PRINTK_PREFIX = rb"\[[ \t]*\d+\.\d+\][ \t]*\[[ \t]*[CT]\d+\][ \t]+"
PRINTK_LINE = re.compile(PRINTK_PREFIX)
INTERRUPTED_DATA = re.compile(rb"U2S/1 ([0-9a-f]{8}) DATA ([A-Za-z0-9+/=]*)" + PRINTK_PREFIX)
BASE64_TAIL = re.compile(rb"[A-Za-z0-9+/=]+")
MAX_INTERRUPTED_LINES = 8
PING_INTERVAL = 3
MAX_LINE = 4095
MAX_FILE = 32 * 1024 * 1024
SHELL_INPUT_SIZE = 24
REBOOT_REQUESTS = (b"REBOOT", b"PANIC")
PANIC_RECOVERY_EXIT = 4
SHELL_KEYS = {
    "H": b"\x1b[A", "P": b"\x1b[B", "M": b"\x1b[C", "K": b"\x1b[D",
    "G": b"\x1b[H", "O": b"\x1b[F", "R": b"\x1b[2~", "S": b"\x1b[3~",
    "I": b"\x1b[5~", "Q": b"\x1b[6~", "\x0f": b"\x1b[Z",
    ";": b"\x1bOP", "<": b"\x1bOQ", "=": b"\x1bOR", ">": b"\x1bOS",
    "?": b"\x1b[15~", "@": b"\x1b[17~", "A": b"\x1b[18~", "B": b"\x1b[19~",
    "C": b"\x1b[20~", "D": b"\x1b[21~", "\x85": b"\x1b[23~", "\x86": b"\x1b[24~",
}


def encode_field(value):
    return base64.b64encode(value) if value else b"-"


def decode_field(value):
    if value == b"-":
        return b""
    try:
        decoded = base64.b64decode(value, validate=True)
    except binascii.Error as error:
        raise ValueError("invalid Base64 in U2S response") from error
    if base64.b64encode(decoded) != value:
        raise ValueError("noncanonical Base64 in U2S response")
    return decoded


def read_key(path):
    key = Path(path).read_bytes().strip()
    if not 16 <= len(decode_field(key)) <= 128:
        raise ValueError("U2S key must be a canonical Base64 token of 16–128 decoded bytes")
    return key


def frame(request_id, verb, *fields):
    line = b" ".join((b"U2S/1", request_id, verb, *fields))
    # The inherited U2S endpoint reliably accepts aligned writes. Keep any
    # padding before the newline so it cannot affect the parsed fields.
    line += b" " * (-(len(line) + 1) % 4)
    if len(line) > MAX_LINE:
        raise ValueError("U2S request exceeds the 4095-byte line limit")
    return line + b"\n"


def basename_field(value):
    raw = value.encode("utf-8")
    if not 0 < len(raw) <= 255 or value in (".", "..") or "/" in value or "\0" in value:
        raise ValueError("remote path must be a basename of up to 255 UTF-8 bytes")
    return encode_field(raw)


def words(line):
    # Preserve Windows backslashes while allowing quoted paths and arguments.
    lexer = shlex.shlex(line, posix=True)
    lexer.whitespace_split = True
    lexer.escape = ""
    lexer.commenters = ""
    return list(lexer)


@contextmanager
def shell_console():
    import msvcrt

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    get_mode = kernel.GetConsoleMode
    get_mode.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
    set_mode = kernel.SetConsoleMode
    set_mode.argtypes = (wintypes.HANDLE, wintypes.DWORD)

    stdin = msvcrt.get_osfhandle(sys.stdin.fileno())
    input_mode = wintypes.DWORD()
    if not get_mode(stdin, ctypes.byref(input_mode)):
        raise ctypes.WinError(ctypes.get_last_error())
    # ENABLE_PROCESSED_INPUT otherwise turns Ctrl+C into a host interrupt.
    # Leave VT input to the PTY by decoding the console's raw key events.
    if not set_mode(stdin, input_mode.value & ~0x0207):
        raise ctypes.WinError(ctypes.get_last_error())

    stdout = None
    output_mode = wintypes.DWORD()
    output_changed = False
    try:
        with suppress(OSError, ValueError):
            stdout = msvcrt.get_osfhandle(sys.stdout.fileno())
            if get_mode(stdout, ctypes.byref(output_mode)):
                # ENABLE_PROCESSED_OUTPUT | ENABLE_VIRTUAL_TERMINAL_PROCESSING.
                output_changed = bool(set_mode(stdout, output_mode.value | 0x0005))
        try:
            cols, rows = os.get_terminal_size(sys.stdout.fileno())
        except OSError:
            cols, rows = 80, 24
        yield rows, cols
    finally:
        if output_changed:
            set_mode(stdout, output_mode.value)
        set_mode(stdin, input_mode.value)


def read_shell_keys(decoder):
    import msvcrt

    data = bytearray()
    while len(data) <= SHELL_INPUT_SIZE - 5 and msvcrt.kbhit():
        key = msvcrt.getwch()
        if key == "\x1d":  # Ctrl+]
            return bytes(data), True
        if key in ("\0", "\xe0") and msvcrt.kbhit():
            scan = msvcrt.getwch()
            sequence = SHELL_KEYS.get(scan)
            if sequence is not None:
                data.extend(sequence)
                continue
            if key == "\0":
                continue
            msvcrt.ungetwch(scan)
        if key == "\b":
            data.extend(b"\x7f")
        else:
            text = decoder.decode(key.encode("utf-16-le", "surrogatepass"))
            data.extend(text.encode("utf-8"))
    return bytes(data), False


@dataclass
class Request:
    request_id: bytes
    verb: bytes
    generation: int
    responses: queue.Queue
    rejected: bool = False


class Host:
    def __init__(self, send, key=None, *, auto_shell=False):
        self.send = send
        self.key = key
        self.auto_shell = auto_shell
        self.requests = {}
        self.lock = threading.Lock()
        self.stop = threading.Event()
        self.ready = threading.Event()
        self.linux_confirmed = threading.Event()
        self.reboot_sent = threading.Event()
        self.rebooted = threading.Event()
        self.panic_acknowledged = threading.Event()
        self.last_pong = 0.0
        self.generation = 0
        self.authenticated = -1
        self.transport_present = threading.Event()
        self.init_seen = threading.Event()
        self.shell_active = threading.Event()
        self.shell_finished = threading.Event()
        self.shell_finished.set()
        self.interrupted_data = None

    def start(self):
        threading.Thread(target=self.heartbeat, daemon=True).start()
        if sys.stdin.isatty():
            threading.Thread(target=self.prompt, daemon=True).start()

    def reset_link(self):
        with self.lock:
            self.transport_present.clear()
            self.init_seen.clear()
            self.ready.clear()
            self.linux_confirmed.clear()
            self.reboot_sent.clear()
            self.rebooted.clear()
            self.panic_acknowledged.clear()
            self.last_pong = 0.0
            self.generation += 1
            self.interrupted_data = None
            for request in self.requests.values():
                request.responses.put_nowait((b"ERR", encode_field(b"U2S link closed")))

    @contextmanager
    def request(self, verb, *fields, generation=None):
        with self.lock:
            if self.stop.is_set() or not self.transport_present.is_set():
                raise OSError("U2S port is unavailable")
            if generation is not None and generation != self.generation:
                raise OSError("U2S link changed after the shell exited")
            request_id = secrets.token_hex(4).encode("ascii")
            while request_id == b"00000000" or request_id in self.requests:
                request_id = secrets.token_hex(4).encode("ascii")
            request = Request(request_id, verb, self.generation, queue.Queue())
            self.requests[request_id] = request
        try:
            self.send_request(request, verb, *fields)
            yield request
        finally:
            with self.lock:
                if self.interrupted_data is not None and self.interrupted_data[0] == request_id:
                    self.interrupted_data = None
                del self.requests[request_id]

    def send_request(self, request, verb, *fields):
        self.send(frame(request.request_id, verb, *fields), request.generation)
        if verb in REBOOT_REQUESTS:
            with self.lock:
                if (not request.rejected and self.generation == request.generation and
                        self.authenticated == request.generation):
                    self.reboot_sent.set()

    def feed(self, line):
        line = line.rstrip(b"\r\n")
        match = FRAME.fullmatch(line)
        with self.lock:
            if match is None:
                return self.feed_interrupted_data(line)
            self.interrupted_data = None
            request_id, kind, value = match.groups()
            if request_id == b"00000000" and kind == b"OK" and value == b"PONG":
                self.init_seen.set()
            request = self.requests.get(request_id)
            if request:
                if request.verb == b"PING" and kind == b"OK" and value == b"PONG":
                    self.linux_confirmed.set()
                if request.verb in REBOOT_REQUESTS and kind == b"OK" and value is None:
                    self.rebooted.set()
                    if request.verb == b"PANIC":
                        self.panic_acknowledged.set()
                if request.verb in REBOOT_REQUESTS and kind == b"ERR":
                    request.rejected = True
                    self.reboot_sent.clear()
                request.responses.put_nowait((kind, value or b""))
        return True

    def feed_interrupted_data(self, line):
        # EP5 is shared with printk. Recover a DATA frame interrupted by a
        # timestamped kernel line, while leaving those log lines visible.
        pending = self.interrupted_data
        self.interrupted_data = None
        if pending is not None:
            request_id, prefix, skipped = pending
            request = self.requests.get(request_id)
            if request is not None:
                if skipped < MAX_INTERRUPTED_LINES and PRINTK_LINE.match(line):
                    self.interrupted_data = request_id, prefix, skipped + 1
                    return False
                if len(line) + len(prefix) <= CHUNK_SIZE * 4 // 3 and BASE64_TAIL.fullmatch(line):
                    value = prefix + line
                    try:
                        block = decode_field(value)
                    except ValueError:
                        pass
                    else:
                        if block:
                            request.responses.put_nowait((b"DATA", value))
                            return True

        match = INTERRUPTED_DATA.match(line)
        if match is not None:
            request_id, prefix = match.groups()
            request = self.requests.get(request_id)
            if (request is not None and request.verb in (b"GET", b"EXEC", b"SHELL") and
                    len(prefix) < CHUNK_SIZE * 4 // 3 and b"=" not in prefix):
                self.interrupted_data = request_id, prefix, 1
        return False

    def receive(self, request, timeout=35):
        try:
            kind, value = request.responses.get(timeout=timeout)
        except queue.Empty as error:
            raise TimeoutError("no response from U2S init") from error
        if kind == b"ERR":
            raise OSError(decode_field(value).decode("utf-8", "replace"))
        return kind, value

    def expect(self, request, expected):
        kind, value = self.receive(request)
        if kind != expected:
            raise ValueError(f"expected {expected.decode()}, received {kind.decode()}")
        return value

    def question(self, verb, *fields, generation=None):
        with self.request(verb, *fields, generation=generation) as request:
            return self.expect(request, b"OK")

    def ping(self):
        with self.request(b"PING") as request:
            if self.receive(request, timeout=2) != (b"OK", b"PONG"):
                raise ValueError("unexpected U2S heartbeat response")

    def heartbeat(self):
        while not self.stop.is_set():
            if not self.init_seen.wait(0.25):
                continue
            if self.rebooted.is_set():
                self.stop.wait(0.25)
                continue
            try:
                self.ping()
            except (OSError, ValueError):
                if self.ready.is_set() and time.monotonic() - self.last_pong > 10:
                    self.ready.clear()
                    if not self.shell_active.is_set():
                        print("[U2S] heartbeat lost", flush=True)
            else:
                self.last_pong = time.monotonic()
                if not self.ready.is_set():
                    self.ready.set()
                    if not self.shell_active.is_set():
                        print("[U2S] init ready. Type help for commands.", flush=True)
            self.stop.wait(PING_INTERVAL)

    def authorize(self):
        generation = self.generation
        if self.authenticated == generation:
            return
        if self.key is None:
            raise OSError("restart with --u2s-key PATH to authorize this command")
        self.question(b"AUTH", self.key)
        self.authenticated = generation

    def put(self, local, remote):
        remote_field = basename_field(remote)
        with Path(local).open("rb") as source:
            size = source.seek(0, 2)
            if size > MAX_FILE:
                raise ValueError("upload exceeds the 32 MiB file limit")
            source.seek(0)
            with self.request(b"PUT", remote_field, str(size).encode("ascii")) as request:
                self.expect(request, b"READY")
                for block in iter(lambda: source.read(CHUNK_SIZE), b""):
                    self.send_request(request, b"DATA", encode_field(block))
                self.send_request(request, b"END")
                self.expect(request, b"OK")
        print(f"[U2S] uploaded {size} bytes to {remote}", flush=True)

    def stream(self, request, write, timeout=35):
        total = 0
        while True:
            kind, value = self.receive(request, timeout)
            if kind == b"OK":
                if not value.isdigit():
                    raise ValueError("invalid U2S stream status")
                return total, int(value)
            if kind != b"DATA":
                raise ValueError(f"unexpected U2S stream frame {kind!r}")
            block = decode_field(value)
            write(block)
            total += len(block)

    def get(self, remote, local):
        remote_field = basename_field(remote)
        target = Path(local)
        if target.exists():
            raise FileExistsError(target)
        try:
            with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as out:
                part = Path(out.name)
                with self.request(b"GET", remote_field) as request:
                    total, expected = self.stream(request, out.write)
                if total != expected:
                    raise OSError(f"download ended after {total} of {expected} bytes")
            part.rename(target)
        finally:
            if "part" in locals():
                part.unlink(missing_ok=True)
        print(f"[U2S] downloaded {total} bytes to {target}", flush=True)

    def execute(self, args):
        program, *program_args = args
        if len(program_args) > 32:
            raise ValueError("EXEC accepts at most 32 program arguments")

        def write(block):
            sys.stdout.buffer.write(block)
            sys.stdout.buffer.flush()

        with self.request(b"EXEC", basename_field(program),
                          *(encode_field(arg.encode("utf-8")) for arg in program_args)) as request:
            _, status = self.stream(request, write, timeout=65)
        print(f"\n[U2S] program exited with status {status}", flush=True)

    def shell(self):
        self.shell_finished.clear()
        self.shell_active.set()
        try:
            if self.stop.is_set():
                return
            with shell_console() as (rows, cols):
                generation = self.run_shell(rows, cols)
            if self.auto_shell and generation is not None:
                self.restart(panic=True, generation=generation)
        finally:
            self.shell_active.clear()
            self.shell_finished.set()

    def run_shell(self, rows, cols):
        input_decoder = codecs.getincrementaldecoder("utf-16-le")("replace")
        output_decoder = codecs.getincrementaldecoder("utf-8")("replace")

        def display(block, final=False):
            text = output_decoder.decode(block, final)
            if text:
                sys.stdout.buffer.write(text.encode("utf-8"))
                sys.stdout.buffer.flush()

        with self.request(b"SHELL", str(rows).encode("ascii"), str(cols).encode("ascii")) as request:
            detach_at = None
            closed = False
            try:
                self.expect(request, b"READY")
                print("[U2S] shell connected. Ctrl+] detaches.", flush=True)
                while not self.stop.is_set():
                    try:
                        kind, value = self.receive(request, timeout=0.02)
                    except TimeoutError:
                        kind, value = None, None
                    if kind == b"OK":
                        closed = True
                        if not value.isdigit():
                            raise ValueError("invalid U2S shell exit status")
                        display(b"", final=True)
                        if detach_at is not None:
                            print("\n[U2S] shell detached", flush=True)
                            return None
                        print(f"\n[U2S] shell exited with status {int(value)}", flush=True)
                        return request.generation
                    if kind == b"DATA":
                        display(decode_field(value))
                    elif kind is not None:
                        raise ValueError(f"unexpected U2S shell frame {kind!r}")
                    if detach_at is not None:
                        if time.monotonic() >= detach_at:
                            raise TimeoutError("U2S shell did not acknowledge detach")
                        continue
                    data, detach = read_shell_keys(input_decoder)
                    if data:
                        self.send_request(request, b"IN", encode_field(data))
                    if detach:
                        self.send_request(request, b"CLOSE")
                        detach_at = time.monotonic() + 5
            finally:
                if (not closed and detach_at is None and not self.stop.is_set() and
                        self.transport_present.is_set() and request.generation == self.generation):
                    with suppress(OSError):
                        self.send_request(request, b"CLOSE")

    def restart(self, *, panic=False, generation=None):
        verb = b"PANIC" if panic else b"REBOOT"
        if self.question(verb, generation=generation):
            raise ValueError(f"invalid U2S {verb.decode().lower()} response")
        print(f"[U2S] {verb.decode().lower()} acknowledged, waiting for USB disconnect",
              flush=True)

    def command(self, fields):
        verb = fields[0].lower()
        args = fields[1:]
        if verb == "help" and not args:
            print("[U2S] ping | version | put LOCAL BASENAME | get BASENAME LOCAL | "
                  "exec BASENAME [ARG ...] | shell | reboot", flush=True)
        elif verb == "ping" and not args:
            self.ping()
            print("[U2S] pong", flush=True)
        elif verb == "version" and not args:
            print("[U2S] " + decode_field(self.question(b"VERSION")).decode("utf-8", "replace"),
                  flush=True)
        elif (verb in ("put", "get") and len(args) == 2 or
              verb == "exec" and args or verb in ("reboot", "shell") and not args):
            self.authorize()
            if verb == "put":
                self.put(*args)
            elif verb == "get":
                self.get(*args)
            elif verb == "exec":
                self.execute(args)
            elif verb == "shell":
                self.shell()
            else:
                self.restart()
        else:
            raise ValueError("invalid U2S command. Type help for usage.")

    def prompt(self):
        open_shell = self.auto_shell
        while not self.stop.is_set():
            if self.rebooted.is_set():
                return
            if not self.ready.wait(0.25):
                continue
            if open_shell:
                open_shell = False
                try:
                    self.command(["shell"])
                except (OSError, ValueError) as error:
                    print(f"[U2S] {error}", flush=True)
                continue
            try:
                raw = input("u2s> ")
            except EOFError:
                return
            try:
                if fields := words(raw):
                    self.command(fields)
            except (OSError, ValueError) as error:
                print(f"[U2S] {error}", flush=True)
