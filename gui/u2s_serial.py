"""Concurrent read and write on a single overlapped Windows serial handle."""

import ctypes
from ctypes import wintypes as wt


FILE_FLAG_OVERLAPPED = 0x40000000
ERROR_IO_PENDING = 997
WAIT_OBJECT_0 = 0
WAIT_TIMEOUT = 258

k32 = ctypes.WinDLL("kernel32", use_last_error=True)


class Overlapped(ctypes.Structure):
    _fields_ = [
        ("internal", ctypes.c_size_t), ("internal_high", ctypes.c_size_t),
        ("offset", wt.DWORD), ("offset_high", wt.DWORD), ("event", wt.HANDLE),
    ]


k32.CreateEventW.argtypes = (ctypes.c_void_p, wt.BOOL, wt.BOOL, wt.LPCWSTR)
k32.CreateEventW.restype = wt.HANDLE
k32.CloseHandle.argtypes = (wt.HANDLE,)
k32.ResetEvent.argtypes = (wt.HANDLE,)
k32.ReadFile.argtypes = (wt.HANDLE, ctypes.c_void_p, wt.DWORD,
                        ctypes.POINTER(wt.DWORD), ctypes.POINTER(Overlapped))
k32.WriteFile.argtypes = k32.ReadFile.argtypes
k32.WaitForSingleObject.argtypes = (wt.HANDLE, wt.DWORD)
k32.WaitForSingleObject.restype = wt.DWORD
k32.CancelIoEx.argtypes = (wt.HANDLE, ctypes.POINTER(Overlapped))
k32.GetOverlappedResult.argtypes = (wt.HANDLE, ctypes.POINTER(Overlapped),
                                   ctypes.POINTER(wt.DWORD), wt.BOOL)


class Operation:
    def __init__(self, handle, function):
        self.handle = handle
        self.function = function
        self.event = k32.CreateEventW(None, True, False, None)
        if not self.event:
            raise ctypes.WinError(ctypes.get_last_error())

    def close(self):
        k32.CloseHandle(self.event)

    def run(self, buffer, size, timeout=None):
        if not k32.ResetEvent(self.event):
            raise ctypes.WinError(ctypes.get_last_error())
        operation = Overlapped(event=self.event)
        count = wt.DWORD()
        if self.function(self.handle, buffer, size, ctypes.byref(count), ctypes.byref(operation)):
            return count.value
        error = ctypes.get_last_error()
        if error != ERROR_IO_PENDING:
            raise ctypes.WinError(error)
        try:
            if timeout is not None:
                result = k32.WaitForSingleObject(self.event, timeout)
                if result == WAIT_TIMEOUT:
                    raise TimeoutError("U2S write timed out")
                if result != WAIT_OBJECT_0:
                    raise ctypes.WinError(ctypes.get_last_error())
            if not k32.GetOverlappedResult(self.handle, ctypes.byref(operation),
                                           ctypes.byref(count), True):
                raise ctypes.WinError(ctypes.get_last_error())
            return count.value
        except BaseException:
            # Keep the buffer and OVERLAPPED alive until cancellation completes.
            k32.CancelIoEx(self.handle, ctypes.byref(operation))
            k32.GetOverlappedResult(self.handle, ctypes.byref(operation), ctypes.byref(count), True)
            raise


class SerialIO:
    def __init__(self, handle):
        self.reader = Operation(handle, k32.ReadFile)
        try:
            self.writer = Operation(handle, k32.WriteFile)
        except BaseException:
            self.reader.close()
            raise

    def close(self):
        self.reader.close()
        self.writer.close()

    def read(self, buffer):
        return self.reader.run(buffer, 1)

    def write(self, data):
        remaining = data
        while remaining:
            size = self.writer.run(remaining, len(remaining), timeout=2000)
            if not size:
                raise OSError("no bytes written to U2S")
            remaining = remaining[size:]
