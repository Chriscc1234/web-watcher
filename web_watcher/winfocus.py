"""Keep the watcher's browser windows out of the way of the person using this PC.

A watch drives a real, visible Chrome window - deliberately: a hidden (headless) browser is
easier for a site to spot. But "visible" must not mean "on top of whatever you are working
on". Measured on 2026-12-06 with a real Chrome:

  * A watcher Chrome that is MINIMIZED keeps working completely: it draws at full frame rate,
    takes screenshots, loads lazy content, and accepts clicks, typing, scrolling and reloads -
    none of which bring it back up.
  * Opening a NEW TAB in a minimized window (Ctrl+click, a new page) or calling
    bring_to_front() RESTORES the window and gives it the keyboard. The watcher opened a tab
    for every listing it read, so a window the person had minimized popped back up, with
    their keystrokes going into it, a dozen times per check.
  * A newly launched window opens on top.
  * Chrome ignores --start-minimized when it is launched for automation, and restoring a
    minimized window activates it even when asked not to.

So: the window is minimized without activating anything the moment it exists, and while it is
minimized nothing opens a new tab in it (scheduler reads listings in the same tab).

  watcher_windows()   this app's own Chrome windows (by process tree - never the person's)
  minimize_quietly()  minimize without activating anything
  any_minimized()     is one of them minimized right now
  send_to_back()      behind everything, nothing activated
  restore()           give the keyboard back to a window

Windows only; every function is a quiet no-op elsewhere or on any error.
"""

from __future__ import annotations

import logging
import os
import sys

log = logging.getLogger(__name__)

_CHROME_CLASS = "Chrome_WidgetWin_1"
_HWND_BOTTOM = 1
_SWP_NOSIZE, _SWP_NOMOVE, _SWP_NOACTIVATE = 0x0001, 0x0002, 0x0010
_SW_SHOWMINNOACTIVE = 7


def _user32():
    if sys.platform != "win32":
        return None
    try:
        import ctypes
        return ctypes.windll.user32
    except Exception:
        return None


def foreground() -> int:
    u = _user32()
    try:
        return int(u.GetForegroundWindow()) if u else 0
    except Exception:
        return 0


def _pid_of(hwnd: int) -> int:
    u = _user32()
    try:
        import ctypes
        pid = ctypes.c_ulong(0)
        u.GetWindowThreadProcessId(int(hwnd), ctypes.byref(pid))
        return int(pid.value)
    except Exception:
        return 0


def foreground_is_ours() -> bool:
    """Is the window the person is in right now one of THIS process's own windows?"""
    return bool(foreground()) and _pid_of(foreground()) == os.getpid()


def _chrome_descendants(root_pid: int) -> set[int]:
    """Pids of chrome.exe processes started (directly or not) by `root_pid`."""
    try:
        import ctypes
        from ctypes import wintypes

        class _Entry(ctypes.Structure):
            _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
                        ("th32ProcessID", wintypes.DWORD),
                        ("th32DefaultHeapID", ctypes.POINTER(ctypes.c_ulong)),
                        ("th32ModuleID", wintypes.DWORD), ("cntThreads", wintypes.DWORD),
                        ("th32ParentProcessID", wintypes.DWORD),
                        ("pcPriClassBase", ctypes.c_long), ("dwFlags", wintypes.DWORD),
                        ("szExeFile", ctypes.c_wchar * 260)]

        k = ctypes.windll.kernel32
        k.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
        snap = k.CreateToolhelp32Snapshot(0x00000002, 0)
        if not snap or snap == wintypes.HANDLE(-1).value:
            return set()
        parent, exe = {}, {}
        try:
            e = _Entry()
            e.dwSize = ctypes.sizeof(_Entry)
            ok = k.Process32FirstW(wintypes.HANDLE(snap), ctypes.byref(e))
            while ok:
                parent[int(e.th32ProcessID)] = int(e.th32ParentProcessID)
                exe[int(e.th32ProcessID)] = e.szExeFile.lower()
                ok = k.Process32NextW(wintypes.HANDLE(snap), ctypes.byref(e))
        finally:
            k.CloseHandle(wintypes.HANDLE(snap))
        out = set()
        for pid, name in exe.items():
            if name != "chrome.exe":
                continue
            cur, hops = pid, 0
            while cur in parent and hops < 12:
                cur = parent[cur]
                hops += 1
                if cur == root_pid:
                    out.add(pid)
                    break
        return out
    except Exception as exc:
        log.debug("could not walk the process tree: %s", exc)
        return set()


def watcher_windows(root_pid: int | None = None) -> set[int]:
    """Top-level Chrome windows that belong to THIS app (minimized ones included). Found by
    process ancestry, so a Chrome window the person opened themselves is never touched."""
    u = _user32()
    if not u:
        return set()
    pids = _chrome_descendants(root_pid or os.getpid())
    if not pids:
        return set()
    found: set[int] = set()
    try:
        import ctypes
        from ctypes import wintypes

        proto = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

        def _each(hwnd, _lparam):
            try:
                if not u.IsWindowVisible(hwnd) or u.GetWindowTextLengthW(hwnd) <= 0:
                    return True
                buf = ctypes.create_unicode_buffer(64)
                u.GetClassNameW(hwnd, buf, 64)
                if buf.value == _CHROME_CLASS and _pid_of(hwnd) in pids:
                    found.add(int(hwnd))
            except Exception:
                pass
            return True

        u.EnumWindows(proto(_each), 0)
    except Exception as exc:
        log.debug("could not list windows: %s", exc)
    return found


def is_minimized(hwnd: int) -> bool:
    u = _user32()
    try:
        return bool(u and u.IsIconic(int(hwnd)))
    except Exception:
        return False


def any_minimized(hwnds) -> bool:
    return any(is_minimized(h) for h in (hwnds or ()))


def minimize_quietly(hwnds) -> int:
    """Minimize these windows without activating anything. If one of them had the keyboard,
    Windows hands it to the window underneath - the one the person was using."""
    u = _user32()
    done = 0
    if not u:
        return 0
    for h in hwnds or ():
        try:
            if not u.IsIconic(int(h)):
                u.ShowWindow(int(h), _SW_SHOWMINNOACTIVE)
                done += 1
        except Exception:
            pass
    return done


def send_to_back(hwnds) -> int:
    """Put these windows at the bottom of the stack. Nothing is activated or moved."""
    u = _user32()
    done = 0
    if not u:
        return 0
    for h in hwnds or ():
        try:
            if u.SetWindowPos(int(h), _HWND_BOTTOM, 0, 0, 0, 0,
                              _SWP_NOSIZE | _SWP_NOMOVE | _SWP_NOACTIVATE):
                done += 1
        except Exception:
            pass
    return done


def restore(hwnd: int) -> bool:
    """Hand the keyboard back to `hwnd` (the window the person was using). No fake key
    presses: our thread briefly shares input state with whoever holds the foreground, which
    is what lets Windows accept the hand-back."""
    u = _user32()
    if not u or not hwnd:
        return False
    try:
        import ctypes
        if int(u.GetForegroundWindow()) == int(hwnd):
            return True
        if not u.IsWindow(int(hwnd)):
            return False
        holder = u.GetForegroundWindow()
        holder_tid = u.GetWindowThreadProcessId(holder, None) if holder else 0
        my_tid = ctypes.windll.kernel32.GetCurrentThreadId()
        attached = bool(holder_tid and holder_tid != my_tid
                        and u.AttachThreadInput(my_tid, holder_tid, True))
        try:
            u.SetForegroundWindow(int(hwnd))
        finally:
            if attached:
                u.AttachThreadInput(my_tid, holder_tid, False)
        return int(u.GetForegroundWindow()) == int(hwnd)
    except Exception:
        return False
