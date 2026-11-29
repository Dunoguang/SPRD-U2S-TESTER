"""Shared U2S/1 framing and response parsing from the TESTER host."""

import base64
import binascii
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
import queue
import re
import secrets
import threading


FRAME = re.compile(rb"U2S/1 ([0-9a-f]{8}) (READY|DATA|OK|ERR)(?: ([!-~]+))?")
SHELL_READY = b"U2SSHELLREADY"
PARALLEL_SHELL_FEATURES = frozenset({b"CRADLE_PARALLEL", b"INIT_EXIT"})
CHUNK_SIZE = 768
FILE_FEATURE = b"FILE_V2"
LARGE_FILE_FEATURE = b"FILE_CHUNK_65535"
LARGE_FILE_CHUNK = 65535
LARGE_FILE_ARG = str(LARGE_FILE_CHUNK).encode("ascii")
FILE_WINDOW = 16 * CHUNK_SIZE
FILE_LIMIT = 32 * 1024 * 1024
PRINTK_PREFIX = rb"\[[ \t]*\d+\.\d+\][ \t]*\[[ \t]*[CT]\d+\][ \t]+"
INTERRUPTED_DATA = re.compile(rb"U2S/1 ([0-9a-f]{8}) DATA ([A-Za-z0-9+/:=]*)" + PRINTK_PREFIX)
INTERRUPTED_TAIL = re.compile(rb"([A-Za-z0-9+/:=]*)" + PRINTK_PREFIX)
DATA_TAIL = re.compile(rb"[A-Za-z0-9+/:=]*")
MAX_LINE = 4095
MAX_FILE_LINE = 4 * ((LARGE_FILE_CHUNK + 2) // 3) + 63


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


def frame(request_id, verb, *fields, max_line=MAX_LINE):
    line = b" ".join((b"U2S/1", request_id, verb, *fields))
    # The inherited U2S endpoint reliably accepts aligned writes. Keep any
    # padding before the newline so it cannot affect the parsed fields.
    line += b" " * (-(len(line) + 1) % 4)
    if len(line) > max_line:
        raise ValueError(f"U2S request exceeds the {max_line}-byte line limit")
    return line + b"\n"


@dataclass
class Request:
    request_id: bytes
    verb: bytes
    generation: int
    responses: queue.Queue
    rejected: bool = False
    chunk_size: int = CHUNK_SIZE

    @property
    def data_limit(self):
        header = 32 if self.verb == b"GET2" else 0
        return 4 * ((self.chunk_size + 2) // 3) + header


class Host:
    def __init__(self, send, key=None):
        self.send = send
        self.key = key
        self.requests = {}
        self.lock = threading.Lock()
        self.stop = threading.Event()
        self.reboot_sent = threading.Event()
        self.rebooted = threading.Event()
        self.generation = 0
        self.authenticated = -1
        self.transport_present = threading.Event()
        self.init_seen = threading.Event()
        self.parallel_shell_ready = threading.Event()
        self.interrupted_data = None

    def reset_link(self):
        with self.lock:
            self.transport_present.clear()
            self.init_seen.clear()
            self.parallel_shell_ready.clear()
            self.reboot_sent.clear()
            self.rebooted.clear()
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
            large = verb in (b"PUT2", b"GET2") and fields[-1:] == (LARGE_FILE_ARG,)
            chunk_size = LARGE_FILE_CHUNK if large else CHUNK_SIZE
            request = Request(request_id, verb, self.generation, queue.Queue(), chunk_size=chunk_size)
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
        large = request.verb == b"PUT2" and request.chunk_size == LARGE_FILE_CHUNK and verb == b"DATA"
        limit = MAX_FILE_LINE if large else MAX_LINE
        self.send(frame(request.request_id, verb, *fields, max_line=limit), request.generation)
        if verb == b"REBOOT":
            with self.lock:
                if (not request.rejected and self.generation == request.generation and
                        self.authenticated == request.generation):
                    self.reboot_sent.set()

    def feed(self, raw):
        """Dispatch a response and return any text to display in the log."""
        line = raw.rstrip(b"\r\n")
        match = FRAME.fullmatch(line)
        with self.lock:
            if match is None:
                return self.feed_interrupted_data(line, raw)
            self.interrupted_data = None
            request_id, kind, value = match.groups()
            if request_id == b"00000000":
                if kind == b"OK" and value == b"PONG":
                    self.init_seen.set()
                elif kind == b"READY" and value:
                    marker, *features = value.split(b",")
                    if marker == SHELL_READY:
                        if PARALLEL_SHELL_FEATURES.issubset(features):
                            self.parallel_shell_ready.set()
                        self.init_seen.set()
            request = self.requests.get(request_id)
            if request:
                if request.verb == b"REBOOT" and kind == b"OK" and value is None:
                    self.rebooted.set()
                if request.verb == b"REBOOT" and kind == b"ERR":
                    request.rejected = True
                    self.reboot_sent.clear()
                request.responses.put_nowait((kind, value or b""))
        return None

    def feed_interrupted_data(self, line, raw):
        # Keep joining DATA fragments until its newline, even if several
        # timestamped printk lines arrive inside one frame.
        pending = self.interrupted_data
        self.interrupted_data = None
        if pending is not None:
            request_id, prefix = pending
            request = self.requests.get(request_id)
            if request is not None:
                interrupted = INTERRUPTED_TAIL.match(line)
                if interrupted and len(prefix) + len(interrupted[1]) <= request.data_limit:
                    prefix.extend(interrupted[1])
                    self.interrupted_data = request_id, prefix
                    return raw[interrupted.end(1):]
                if len(line) + len(prefix) <= request.data_limit and DATA_TAIL.fullmatch(line):
                    prefix.extend(line)
                    value = bytes(prefix)
                    try:
                        payload = value.rpartition(b":")[2] if request.verb == b"GET2" else value
                        block = decode_field(payload)
                    except ValueError:
                        pass
                    else:
                        if block:
                            request.responses.put_nowait((b"DATA", value))
                            return None

        match = INTERRUPTED_DATA.match(line)
        if match is not None:
            request_id, prefix = match.groups()
            request = self.requests.get(request_id)
            if request is not None and request.verb in (b"GET", b"GET2", b"EXEC", b"SHELL"):
                if len(prefix) <= request.data_limit:
                    self.interrupted_data = request_id, bytearray(prefix)
                    return raw[match.end(2):]
        return raw

    def receive(self, request, timeout=35):
        try:
            kind, value = request.responses.get(timeout=timeout)
        except queue.Empty as error:
            raise TimeoutError("no response from U2S init") from error
        if kind == b"ERR":
            raise OSError(decode_field(value).decode("utf-8", "replace"))
        return kind, value
