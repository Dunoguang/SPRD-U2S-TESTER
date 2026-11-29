"""Authenticated, resumable file transfers over the open U2S link."""

from contextlib import suppress
import fcntl
import hashlib
import os
from pathlib import Path
import re
import shlex
import stat
import time
import zlib

from u2s_protocol import (
    CHUNK_SIZE, FILE_FEATURE, FILE_LIMIT, FILE_WINDOW, LARGE_FILE_ARG, LARGE_FILE_CHUNK,
    LARGE_FILE_FEATURE, decode_field, encode_field,
)


CHECKPOINT = re.compile(rb"([0-9]{1,8}):([0-9a-f]{8})")
RESPONSE_TIMEOUT = 10


def number(value):
    return str(value).encode("ascii")


def checksum_field(checksum):
    return f"{checksum:08x}".encode("ascii")


def remote_name(name):
    encoded = os.fsencode(name)
    if (not encoded or len(encoded) > 255 or b"/" in encoded or b"\\" in encoded
            or b"\0" in encoded or encoded in {b".", b".."}
            or encoded.startswith(b".u2s-upload-")):
        raise ValueError("设备端名称必须是 /run/u2s-test 中的单个文件名")
    return encode_field(encoded)


def parse_command(line):
    words = shlex.split(line)
    if len(words) not in (2, 3):
        raise ValueError("用法  :put 本地文件 [设备文件名]  或  :get 设备文件名 [本地文件]")
    if words[0] == ":put":
        path = Path(words[1]).expanduser()
        return put_file, path, remote_name(words[2] if len(words) == 3 else path.name)
    if words[0] == ":get":
        name = remote_name(words[1])
        path = Path(words[-1]).expanduser() if len(words) == 3 else Path(words[1])
        return get_file, path, name
    raise ValueError("未知文件传输命令")


def run_transfer(host, operation, local, remote, progress):
    with host.request(b"CAPS") as request:
        kind, features = host.receive(request, timeout=RESPONSE_TIMEOUT)
    capabilities = features.split(b",")
    if kind != b"OK" or FILE_FEATURE not in capabilities:
        raise OSError("当前 init 不支持独立文件传输，请使用新版 VP19 init")
    host.authorize()
    chunk_size = LARGE_FILE_CHUNK if LARGE_FILE_FEATURE in capabilities else CHUNK_SIZE
    operation(host, local, remote, progress, chunk_size)


def file_checksum(stream, length):
    stream.seek(0)
    checksum = 0
    while length:
        data = stream.read(min(length, 64 * 1024))
        if not data:
            raise OSError("文件长度在传输时发生变化")
        length -= len(data)
        checksum = zlib.crc32(data, checksum)
    return checksum


def receive_checkpoint(kind, value):
    match = CHECKPOINT.fullmatch(value)
    if kind != b"READY" or match is None or int(match[1]) > FILE_LIMIT:
        raise OSError("init 返回了无效的文件传输状态")
    return int(match[1]), int(match[2], 16)


def cancel(host, request):
    with suppress(OSError, ValueError):
        host.send_request(request, b"CANCEL")
        host.receive(request, timeout=1)


def put_file(host, path, name, progress, chunk_size):
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > FILE_LIMIT:
            raise ValueError("请选择 32 MiB 以内的普通文件")
        total = info.st_size
        checksum = file_checksum(stream, total)
        for _ in range(2):
            if send_file(host, stream, name, total, checksum, progress, chunk_size):
                return
    raise OSError("设备端分段校验失败，请重新发送文件")


def send_file(host, stream, name, total, checksum, progress, chunk_size):
    option = (LARGE_FILE_ARG,) if chunk_size == LARGE_FILE_CHUNK else ()
    window = chunk_size if option else FILE_WINDOW
    with host.request(b"PUT2", name, number(total), checksum_field(checksum), *option) as request:
        try:
            kind, value = host.receive(request, timeout=RESPONSE_TIMEOUT)
            if (kind, value) == (b"OK", number(total)):
                progress(total, total)
                return True
            offset, partial = receive_checkpoint(kind, value)
            if offset > total or file_checksum(stream, offset) != partial:
                host.send_request(request, b"DISCARD")
                if host.receive(request, timeout=RESPONSE_TIMEOUT)[0] != b"OK":
                    raise OSError("init 未确认清理损坏的分段")
                return False
            progress(offset, total)
            while offset < total:
                end = min(total, offset + window)
                while offset < end:
                    data = stream.read(min(chunk_size, end - offset))
                    if not data:
                        raise OSError("本地文件在上传时被截短")
                    host.send_request(request, b"DATA", number(offset),
                                      checksum_field(zlib.crc32(data)), encode_field(data))
                    offset += len(data)
                host.send_request(request, b"SYNC")
                if host.receive(request, timeout=RESPONSE_TIMEOUT) != (b"OK", number(offset)):
                    raise OSError("init 确认的上传偏移不匹配")
                progress(offset, total)
            host.send_request(request, b"END")
            if host.receive(request, timeout=RESPONSE_TIMEOUT) != (b"OK", number(total)):
                raise OSError("init 未确认保存完整文件")
            return True
        except BaseException:
            cancel(host, request)
            raise


def receive_window(host, request, stream, offset, end):
    host.send_request(request, b"READ", number(offset), number(end - offset))
    deadline = time.monotonic() + RESPONSE_TIMEOUT
    while (remaining := deadline - time.monotonic()) > 0:
        try:
            kind, value = host.receive(request, timeout=remaining)
        except TimeoutError:
            break
        if kind == b"OK" and value == number(end):
            break
        if kind != b"DATA":
            continue
        header, _, payload = value.rpartition(b":")
        block = CHECKPOINT.fullmatch(header)
        if block is None or int(block[1]) != offset:
            continue
        try:
            data = decode_field(payload)
        except ValueError:
            continue
        if not 0 < len(data) <= min(request.chunk_size, end - offset) or zlib.crc32(data) != int(block[2], 16):
            continue
        try:
            if stream.write(data) != len(data):
                raise OSError("本地文件写入不完整")
        except OSError:
            stream.truncate(offset)
            raise
        offset += len(data)
    return offset


def save_download(host, request, path, total, checksum, progress):
    suffix = hashlib.sha256(os.fsencode(path.name)).hexdigest()[:24]
    partial = path.with_name(f".u2s-download-{suffix}-{total}-{checksum:08x}")
    fd = os.open(partial, os.O_RDWR | os.O_CREAT | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    window = request.chunk_size if request.chunk_size == LARGE_FILE_CHUNK else FILE_WINDOW
    with os.fdopen(fd, "r+b", buffering=0) as stream:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or info.st_nlink != 1 or info.st_mode & 0o077 or info.st_size > total):
            raise OSError("本地续传文件不可用")
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        offset = stream.seek(0, os.SEEK_END)
        progress(offset, total)
        while offset < total:
            end = min(total, offset + window)
            for _ in range(3):
                offset = receive_window(host, request, stream, offset, end)
                progress(offset, total)
                if offset == end:
                    break
            else:
                raise OSError("下载窗口未收齐，重新执行命令可续传")
        if file_checksum(stream, total) != checksum:
            stream.truncate(0)
            raise OSError("下载校验失败，请重新下载")
        os.fsync(fd)
        os.link(partial, path, follow_symlinks=False)
        partial.unlink()


def get_file(host, path, name, progress, chunk_size):
    if os.path.lexists(path):
        raise FileExistsError(f"本地目标已存在  {path}")
    option = (LARGE_FILE_ARG,) if chunk_size == LARGE_FILE_CHUNK else ()
    with host.request(b"GET2", name, *option) as request:
        try:
            total, checksum = receive_checkpoint(*host.receive(request, timeout=RESPONSE_TIMEOUT))
            save_download(host, request, path, total, checksum, progress)
        finally:
            cancel(host, request)
