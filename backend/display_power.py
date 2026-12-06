"""Host display power: wake the display, and keep it awake during jobs (#606).

Two small pieces of Windows desktop plumbing, kept in one place:

- ``wake_display`` — turn the display back on after Windows has powered
  it off (idle display timeout). The mechanism is a ``SendInput`` mouse
  micro-move (+1px, then -1px, so the cursor ends where it started):
  a real input event resets the idle timer and powers the panel back
  on. ``WM_SYSCOMMAND`` / ``SC_MONITORPOWER`` broadcasts are not used —
  current Windows largely ignores the power-on broadcast, and a
  broadcast ``SendMessage`` can block on unrelated windows. The legacy
  ``mouse_event`` is not used either; ``SendInput`` is its replacement.

  This only covers "the PC is awake but the video output is off". A PC
  that is itself asleep never answers the API call at all, which is
  how callers tell the two apart. Waking means *lit*, not *unlocked*:
  on a locked machine the lock screen lights up and nothing more.

  The calls only take effect in the session Core runs in. Core is
  resident in the user's logon session (managed launcher), so the
  input reaches the interactive desktop; from session 0 the injection
  simply fails and that failure is what gets reported.

- ``acquire_job_awake`` / ``release_job_awake`` — hold
  ``SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED |
  ES_DISPLAY_REQUIRED)`` for the duration of one coding job so the
  display (and the PC) does not power down mid-run. The state is
  per-thread, so it is set and cleared by the executing thread itself
  (``coding_jobs.run_job``), never held outside a job, and both calls
  are best-effort: a failure here must never break the job.

Everything Windows-specific sits behind ``sys.platform`` and lazy
ctypes loads, in the style of the other platform modules; on other
platforms the wake reports ``supported: False`` and the keep-awake
calls are no-ops.
"""
from __future__ import annotations

import logging
import sys
from typing import Any

log = logging.getLogger(__name__)

# SetThreadExecutionState flags (winbase.h).
ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001
ES_DISPLAY_REQUIRED = 0x00000002

# SendInput constants (winuser.h).
INPUT_MOUSE = 0
MOUSEEVENTF_MOVE = 0x0001


def is_supported() -> bool:
    return sys.platform == "win32"


def _user32():
    import ctypes
    from ctypes import wintypes as w

    user = ctypes.WinDLL("user32", use_last_error=True)
    user.SendInput.argtypes = [w.UINT, ctypes.c_void_p, ctypes.c_int]
    user.SendInput.restype = w.UINT
    user.GetLastInputInfo.argtypes = [ctypes.c_void_p]
    user.GetLastInputInfo.restype = w.BOOL
    return user


def _kernel32():
    import ctypes
    from ctypes import wintypes as w

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.GetTickCount.argtypes = []
    kernel.GetTickCount.restype = w.DWORD
    kernel.SetThreadExecutionState.argtypes = [w.DWORD]
    kernel.SetThreadExecutionState.restype = w.DWORD
    return kernel


def idle_seconds() -> float | None:
    """Seconds since the last input on this desktop, or None.

    Windows only, via ``GetLastInputInfo``; returns None anywhere else
    or when the query fails — an unknown idle time is reported as
    unknown, never guessed.
    """
    if not is_supported():
        return None
    import ctypes
    from ctypes import wintypes as w

    class LastInputInfo(ctypes.Structure):
        _fields_ = [("cbSize", w.UINT), ("dwTime", w.DWORD)]

    try:
        info = LastInputInfo()
        info.cbSize = ctypes.sizeof(LastInputInfo)
        if not _user32().GetLastInputInfo(ctypes.byref(info)):
            return None
        elapsed_ms = (_kernel32().GetTickCount() - info.dwTime) & 0xFFFFFFFF
        return elapsed_ms / 1000.0
    except Exception:
        log.exception("GetLastInputInfo failed")
        return None


def _send_micro_move() -> bool:
    """Inject a +1px / -1px mouse move via SendInput (net movement zero).

    Returns True when both events were injected. From a session that
    cannot reach the interactive desktop (e.g. session 0) SendInput
    injects nothing, and False is the honest result.
    """
    import ctypes
    from ctypes import wintypes as w

    class MouseInput(ctypes.Structure):
        _fields_ = [
            ("dx", w.LONG),
            ("dy", w.LONG),
            ("mouseData", w.DWORD),
            ("dwFlags", w.DWORD),
            ("time", w.DWORD),
            ("dwExtraInfo", ctypes.c_size_t),
        ]

    class InputUnion(ctypes.Union):
        # MOUSEINPUT is the largest union member on 64-bit Windows, so
        # an INPUT built from it has the size SendInput expects.
        _fields_ = [("mi", MouseInput)]

    class Input(ctypes.Structure):
        _fields_ = [("type", w.DWORD), ("union", InputUnion)]

    events = (Input * 2)()
    for index, dx in enumerate((1, -1)):
        events[index].type = INPUT_MOUSE
        events[index].union.mi.dx = dx
        events[index].union.mi.dy = 0
        events[index].union.mi.dwFlags = MOUSEEVENTF_MOVE
    sent = _user32().SendInput(2, events, ctypes.sizeof(Input))
    return sent == 2


def wake_display() -> dict[str, Any]:
    """Try to turn the display back on and report the facts.

    ``host_awake`` is always True in a returned result: this code only
    runs because Core answered, which already proves the PC itself is
    not asleep. ``idle_seconds_before`` is measured *before* the wake
    attempt, because the injected input resets that very timer.
    """
    result: dict[str, Any] = {
        "supported": is_supported(),
        "platform": sys.platform,
        "host_awake": True,
        "idle_seconds_before": None,
        "attempted": False,
        "method": None,
        "input_injected": False,
    }
    if not result["supported"]:
        return result
    result["idle_seconds_before"] = idle_seconds()
    result["attempted"] = True
    result["method"] = "send_input_mouse_move"
    try:
        result["input_injected"] = _send_micro_move()
    except Exception:
        log.exception("SendInput failed")
        result["input_injected"] = False
    return result


def _set_execution_state(flags: int) -> bool:
    """One SetThreadExecutionState call on the current thread."""
    return _kernel32().SetThreadExecutionState(flags) != 0


def acquire_job_awake() -> bool:
    """Hold display + system awake on this thread until released.

    Called by ``coding_jobs.run_job`` at the start of a job, on the
    thread that executes it (the state is per-thread). Best-effort:
    returns False — and never raises — off Windows or on OS failure,
    so power management can never break a job.
    """
    if not is_supported():
        return False
    try:
        return _set_execution_state(ES_CONTINUOUS | ES_SYSTEM_REQUIRED | ES_DISPLAY_REQUIRED)
    except Exception:
        log.exception("SetThreadExecutionState (acquire) failed")
        return False


def release_job_awake() -> bool:
    """Clear a hold taken by :func:`acquire_job_awake` on this thread."""
    if not is_supported():
        return False
    try:
        return _set_execution_state(ES_CONTINUOUS)
    except Exception:
        log.exception("SetThreadExecutionState (release) failed")
        return False
