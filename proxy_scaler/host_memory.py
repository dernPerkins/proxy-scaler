"""How much memory this machine can still hand out, without a dependency.

Used to refuse a render that cannot fit before it starts (routers/pdf.py's
page-image jobs): a Python MemoryError can be caught and reported, but on
most systems an allocation that doesn't fit is not refused — the machine
swaps, or the kernel kills the process — and a killed server reports
nothing. So the check has to come first.

The figure is deliberately the conservative one for each OS: memory
obtainable without swapping where the OS states it (Linux's MemAvailable,
Windows' available physical), and total physical memory where it doesn't
(macOS, whose "free" figure excludes the cache and compressed pages it
readily gives back). None when nothing can be read — callers then skip
the check rather than guess.
"""

from __future__ import annotations

import os
import sys


def _linux_available() -> int | None:
    try:
        with open("/proc/meminfo", encoding="ascii") as meminfo:
            for line in meminfo:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        pass
    return None


def _windows_available() -> int | None:
    try:
        import ctypes

        class MemoryStatusEx(ctypes.Structure):
            _fields_ = [
                ("dwLength", ctypes.c_ulong),
                ("dwMemoryLoad", ctypes.c_ulong),
                ("ullTotalPhys", ctypes.c_ulonglong),
                ("ullAvailPhys", ctypes.c_ulonglong),
                ("ullTotalPageFile", ctypes.c_ulonglong),
                ("ullAvailPageFile", ctypes.c_ulonglong),
                ("ullTotalVirtual", ctypes.c_ulonglong),
                ("ullAvailVirtual", ctypes.c_ulonglong),
                ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
            ]

        status = MemoryStatusEx()
        status.dwLength = ctypes.sizeof(MemoryStatusEx)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):  # type: ignore[attr-defined]
            return int(status.ullAvailPhys)
    except Exception:  # noqa: BLE001 — a failed probe means "unknown", never an error
        pass
    return None


def _total_physical() -> int | None:
    try:
        return int(os.sysconf("SC_PHYS_PAGES")) * int(os.sysconf("SC_PAGE_SIZE"))
    except (AttributeError, OSError, ValueError):
        return None


def available_bytes() -> int | None:
    """Memory a new allocation can reasonably count on, or None if unknown."""
    if sys.platform == "win32":
        return _windows_available()
    if sys.platform.startswith("linux"):
        return _linux_available() or _total_physical()
    return _total_physical()
