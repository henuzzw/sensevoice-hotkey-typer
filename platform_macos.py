from __future__ import annotations

import ctypes
import io
import os
import queue
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable

# macOS virtual keycodes (Carbon HIToolbox/Events.h)
MAC_VK_MAP: dict[str, int] = {
    "cmd_r": 0x36,       # 54 Right Command
    "cmd_l": 0x37,       # 55 Left Command
    "shift_l": 0x38,     # 56 Left Shift
    "caps_lock": 0x39,   # 57 Caps Lock
    "alt_l": 0x3A,       # 58 Left Option
    "ctrl_l": 0x3B,      # 59 Left Control
    "shift_r": 0x3C,     # 60 Right Shift
    "alt_r": 0x3D,       # 61 Right Option
    "ctrl_r": 0x3E,      # 62 Right Control
    "fn": 0x3F,          # 63 Fn / Globe
    "space": 0x31,       # 49 Space
    "tilde": 0x32,       # 50 ` / ~
    "esc": 0x35,         # 53 Escape
    "return": 0x24,      # 36 Return
    "delete": 0x33,      # 51 Backspace (Delete)
    "v": 0x09,           # 9  V
}

# Common non-modifier keys for chord-cancellation detection (e.g. Fn + Arrow / F1-F12 / letters)
_FN_IMPLICIT_KEYCODES: tuple[int, ...] = (
    115, 116, 117, 119, 121,  # Home, PgUp, ForwardDelete, End, PgDn
    123, 124, 125, 126,       # Left, Right, Down, Up arrows
    122, 120, 99, 118, 96, 97, 98, 100, 101, 109, 103, 111,  # F1-F12
)
_CHORD_CHECK_KEYCODES: tuple[int, ...] = tuple(range(0, 54)) + _FN_IMPLICIT_KEYCODES

# Modifier keys whose physical hold breaks synthetic Cmd+V in macOS apps
MAC_DANGEROUS_HOLD_MODIFIERS: set[str] = {
    "alt_l", "alt_r", "cmd_l", "cmd_r", "ctrl_l", "ctrl_r", "shift_l", "shift_r",
}

# Holding Fn turns Backspace into Forward-Delete on Mac, while Cmd+V stays safe -> use zero-backspace live append!
MAC_BACKSPACE_CONFLICT_MODIFIERS: set[str] = {"fn"}


_AX_TRUST_CACHE: tuple[float, bool] | None = None
_AX_TRUST_TTL_SECONDS: float = 5.0


def is_accessibility_trusted(prompt: bool = False) -> bool:
    global _AX_TRUST_CACHE
    if sys.platform != "darwin":
        return True
    now = time.monotonic()
    if not prompt and _AX_TRUST_CACHE is not None and (now - _AX_TRUST_CACHE[0]) < _AX_TRUST_TTL_SECONDS:
        return _AX_TRUST_CACHE[1]
    try:
        import ApplicationServices

        options = {ApplicationServices.kAXTrustedCheckOptionPrompt: bool(prompt)}
        trusted = bool(ApplicationServices.AXIsProcessTrustedWithOptions(options))
        _AX_TRUST_CACHE = (now, trusted)
        return trusted
    except Exception:
        return False


def is_input_monitoring_trusted() -> bool:
    if sys.platform != "darwin":
        return True
    try:
        import Quartz

        return bool(Quartz.CGPreflightListenEventAccess())
    except Exception:
        return False


def request_input_monitoring() -> bool:
    if sys.platform != "darwin":
        return True
    try:
        import Quartz

        return bool(Quartz.CGRequestListenEventAccess())
    except Exception:
        return False


def get_python_app_path() -> str:
    """Return the actual .app bundle path macOS TCC uses for permissions (e.g. Python.app)."""
    if sys.platform != "darwin":
        return sys.executable
    try:
        from AppKit import NSBundle

        bp = NSBundle.mainBundle().bundlePath()
        if bp:
            return str(bp)
    except Exception:
        pass
    return os.path.realpath(sys.executable)


def reveal_python_app_in_finder() -> None:
    if sys.platform != "darwin":
        return
    try:
        subprocess.Popen(
            ["open", "-R", get_python_app_path()],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except Exception:
        pass


# Thread-safe cache of main-thread NSEvent.modifierFlags() sampled at 25Hz
_LAST_MAINTHREAD_MOD_FLAGS: int = 0


def set_mainthread_modifier_flags(flags: int) -> None:
    global _LAST_MAINTHREAD_MOD_FLAGS
    _LAST_MAINTHREAD_MOD_FLAGS = int(flags)


def open_accessibility_settings() -> None:
    if sys.platform != "darwin":
        return
    try:
        subprocess.Popen(
            ["open", "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except Exception:
        pass


def open_input_monitoring_settings() -> None:
    if sys.platform != "darwin":
        return
    try:
        subprocess.Popen(
            ["open", "x-apple.systempreferences:com.apple.preference.security?Privacy_ListenEvent"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except Exception:
        pass


def open_directory(path: Path) -> None:
    if sys.platform != "darwin":
        return
    path.mkdir(parents=True, exist_ok=True)
    subprocess.Popen(["open", str(path)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def get_frontmost_app_pid() -> int | None:
    if sys.platform != "darwin":
        return None
    try:
        from AppKit import NSWorkspace

        app = NSWorkspace.sharedWorkspace().frontmostApplication()
        if app is not None:
            return int(app.processIdentifier())
    except Exception:
        pass
    return None


def get_frontmost_app_bundle_id() -> str:
    if sys.platform != "darwin":
        return ""
    try:
        from AppKit import NSWorkspace

        app = NSWorkspace.sharedWorkspace().frontmostApplication()
        if app is not None and app.bundleIdentifier():
            return str(app.bundleIdentifier())
    except Exception:
        pass
    return ""


_AX_EDITABLE_ROLES: set[str] = {
    "AXTextField",
    "AXTextArea",
    "AXComboBox",
    "AXSearchField",
}

_AX_NON_EDITABLE_ROLES: set[str] = {
    "AXButton",
    "AXMenuItem",
    "AXMenu",
    "AXMenuBar",
    "AXMenuBarItem",
    "AXCheckBox",
    "AXRadioButton",
    "AXPopUpButton",
    "AXSlider",
    "AXImage",
    "AXToolbar",
    "AXTabGroup",
    "AXList",
    "AXOutline",
    "AXTable",
    "AXRow",
    "AXCell",
    "AXScrollArea",
    "AXStaticText",
    "AXLink",
    "AXIcon",
    "AXSplitter",
    "AXSplitGroup",
    "AXSheet",
    "AXPopover",
}


def detect_focused_input_state() -> str:
    """
    Detect whether the current macOS focused UI element is an editable text input box.
    Returns:
      - 'editable'     : clearly inside a text input / editor / terminal / chat box
      - 'non_editable' : clearly NOT in an editable text box (e.g. Desktop, Finder, button, static view)
      - 'unknown'      : cannot determine (e.g. Accessibility not granted or custom Qt/Electron view);
                         callers should remain safe and allow normal paste when Accessibility is granted.
    """
    if sys.platform != "darwin":
        return "unknown"
    if not is_accessibility_trusted(prompt=False):
        return "unknown"
    try:
        import ApplicationServices as AX

        sw = AX.AXUIElementCreateSystemWide()
        try:
            AX.AXUIElementSetMessagingTimeout(sw, 0.08)
        except Exception:
            pass
        err, focused = AX.AXUIElementCopyAttributeValue(sw, "AXFocusedUIElement", None)
        if err != 0 or focused is None:
            # Desktop / Finder with no focused text box
            if get_frontmost_app_bundle_id() == "com.apple.finder":
                return "non_editable"
            return "unknown"
        try:
            AX.AXUIElementSetMessagingTimeout(focused, 0.08)
        except Exception:
            pass

        err_role, role_val = AX.AXUIElementCopyAttributeValue(focused, "AXRole", None)
        role = str(role_val) if (err_role == 0 and role_val is not None) else ""

        if role in _AX_EDITABLE_ROLES:
            return "editable"

        # Check whether AXValue or AXSelectedTextRange is settable (catches rich web contenteditable / custom editors)
        err_val_set, val_settable = AX.AXUIElementIsAttributeSettable(focused, "AXValue", None)
        if err_val_set == 0 and bool(val_settable):
            return "editable"

        err_sel_set, sel_settable = AX.AXUIElementIsAttributeSettable(focused, "AXSelectedTextRange", None)
        if err_sel_set == 0 and bool(sel_settable):
            # Static text in browsers sometimes allows selection without being editable; check AXEditable if present
            err_ed, is_ed = AX.AXUIElementCopyAttributeValue(focused, "AXEditable", None)
            if err_ed == 0 and bool(is_ed):
                return "editable"
            if role not in ("AXStaticText", "AXWebArea"):
                return "editable"

        err_ed2, is_ed2 = AX.AXUIElementCopyAttributeValue(focused, "AXEditable", None)
        if err_ed2 == 0 and bool(is_ed2):
            return "editable"

        if role in _AX_NON_EDITABLE_ROLES:
            return "non_editable"

        if role == "AXWindow" and get_frontmost_app_bundle_id() == "com.apple.finder":
            return "non_editable"

        return "unknown"
    except Exception:
        return "unknown"


def is_fn_key_down() -> bool:
    """
    Reliably detect physical macOS Fn (Globe) key hold via three sources:
      1. Quartz CGEventSourceKeyState(kVK_Function=63)
      2. Quartz CGEventSourceFlagsState (HID + Combined) & kCGEventFlagMaskSecondaryFn
      3. Main-thread AppKit NSEvent.modifierFlags() & NSEventModifierFlagFunction (0x800000)
    Arrow/Nav/F-keys also set SecondaryFn on macOS, so those are filtered out cleanly.
    """
    if sys.platform != "darwin":
        return False
    try:
        import Quartz

        src_comb = Quartz.kCGEventSourceStateCombinedSessionState
        src_hid = Quartz.kCGEventSourceStateHIDSystemState
        if bool(Quartz.CGEventSourceKeyState(src_comb, MAC_VK_MAP["fn"])) or bool(
            Quartz.CGEventSourceKeyState(src_hid, MAC_VK_MAP["fn"])
        ):
            return True
        flags = (
            int(Quartz.CGEventSourceFlagsState(src_comb))
            | int(Quartz.CGEventSourceFlagsState(src_hid))
            | int(_LAST_MAINTHREAD_MOD_FLAGS)
        )
        if flags & int(Quartz.kCGEventFlagMaskSecondaryFn):
            if not any(Quartz.CGEventSourceKeyState(src_comb, kc) for kc in _FN_IMPLICIT_KEYCODES):
                return True
        return False
    except Exception:
        return False


def is_key_down(keycode: int) -> bool:
    if sys.platform != "darwin":
        return False
    if int(keycode) == MAC_VK_MAP["fn"]:
        return is_fn_key_down()
    try:
        import Quartz

        return bool(Quartz.CGEventSourceKeyState(Quartz.kCGEventSourceStateCombinedSessionState, int(keycode)))
    except Exception:
        return False


def is_key_name_down(key_name: str) -> bool:
    """Verify whether a normalized key name (e.g. 'ctrl_l' or 'mac_kc:13') is physically held down right now."""
    if sys.platform != "darwin":
        return False
    if key_name in MAC_VK_MAP:
        return is_key_down(MAC_VK_MAP[key_name])
    if key_name.startswith("mac_kc:"):
        try:
            return is_key_down(int(key_name.split(":", 1)[1]))
        except ValueError:
            return False
    return False


def any_other_key_down(exclude_keycodes: set[int]) -> bool:
    """Fast check whether any non-excluded keyboard key is currently pressed (chord cancellation)."""
    if sys.platform != "darwin":
        return False
    try:
        import Quartz

        src = Quartz.kCGEventSourceStateCombinedSessionState
        for kc in _CHORD_CHECK_KEYCODES:
            if kc not in exclude_keycodes and Quartz.CGEventSourceKeyState(src, kc):
                return True
        return False
    except Exception:
        return False


# Magic tag stamped onto our own synthetic CGEvents so our CGEventTap ignores self-generated Cmd+V / Backspace!
SYNTHETIC_EVENT_TAG = 0x53565459


def any_modifier_physically_down() -> bool:
    """
    Return True if Command / Option / Control / Shift is physically held down.
    Intentionally excludes SecondaryFn (0x800000), which macOS CombinedSessionState leaves latched
    after releasing physical Fn on Apple Silicon (previously causing a 550ms timeout stall on every Fn release!).
    """
    if sys.platform != "darwin":
        return False
    try:
        import Quartz

        flags = Quartz.CGEventSourceFlagsState(Quartz.kCGEventSourceStateCombinedSessionState)
        mask = (
            Quartz.kCGEventFlagMaskCommand
            | Quartz.kCGEventFlagMaskAlternate
            | Quartz.kCGEventFlagMaskControl
            | Quartz.kCGEventFlagMaskShift
        )
        return bool(flags & mask)
    except Exception:
        return False


def wait_modifiers_released(timeout: float = 0.6) -> None:
    if sys.platform != "darwin":
        return
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not any_modifier_physically_down():
            return
        time.sleep(0.015)


def get_clipboard_text() -> str | None:
    if sys.platform != "darwin":
        return None
    try:
        from AppKit import NSPasteboard, NSPasteboardTypeString

        pb = NSPasteboard.generalPasteboard()
        val = pb.stringForType_(NSPasteboardTypeString)
        return str(val) if val is not None else None
    except Exception:
        try:
            proc = subprocess.run(["pbpaste"], capture_output=True, text=True, timeout=1.5, check=False)
            return proc.stdout if proc.returncode == 0 else None
        except Exception:
            return None


def set_clipboard_text(text: str, *, transient: bool = False) -> bool:
    if sys.platform != "darwin":
        return False
    try:
        from AppKit import NSPasteboard, NSPasteboardItem, NSPasteboardTypeString
        from Foundation import NSData

        pb = NSPasteboard.generalPasteboard()
        pb.clearContents()
        item = NSPasteboardItem.alloc().init()
        item.setString_forType_(text, NSPasteboardTypeString)
        if transient:
            empty = NSData.data()
            item.setData_forType_(empty, "org.nspasteboard.TransientType")
            item.setData_forType_(empty, "org.nspasteboard.AutoGeneratedType")
        return bool(pb.writeObjects_([item]))
    except Exception:
        try:
            proc = subprocess.run(["pbcopy"], input=text, text=True, timeout=1.5, check=False)
            return proc.returncode == 0
        except Exception:
            return False


def _post_key_event(keycode: int, flags: int = 0) -> bool:
    if sys.platform != "darwin":
        return False
    try:
        import Quartz

        src = Quartz.CGEventSourceCreate(Quartz.kCGEventSourceStatePrivate)
        ev_down = Quartz.CGEventCreateKeyboardEvent(src, int(keycode), True)
        ev_up = Quartz.CGEventCreateKeyboardEvent(src, int(keycode), False)
        if ev_down is None or ev_up is None:
            return False
        Quartz.CGEventSetFlags(ev_down, int(flags))
        Quartz.CGEventSetFlags(ev_up, int(flags))
        Quartz.CGEventSetIntegerValueField(ev_down, Quartz.kCGEventSourceUserData, SYNTHETIC_EVENT_TAG)
        Quartz.CGEventSetIntegerValueField(ev_up, Quartz.kCGEventSourceUserData, SYNTHETIC_EVENT_TAG)
        Quartz.CGEventPost(Quartz.kCGSessionEventTap, ev_down)
        time.sleep(0.004)
        Quartz.CGEventPost(Quartz.kCGSessionEventTap, ev_up)
        return True
    except Exception:
        return False


def send_backspaces(count: int) -> bool:
    if count <= 0 or sys.platform != "darwin":
        return True
    ok = True
    for _ in range(count):
        if not _post_key_event(MAC_VK_MAP["delete"], flags=0):
            ok = False
        time.sleep(0.008)
    return ok


def send_cmd_v() -> bool:
    if sys.platform != "darwin":
        return False
    try:
        import Quartz

        return _post_key_event(MAC_VK_MAP["v"], flags=int(Quartz.kCGEventFlagMaskCommand))
    except Exception:
        return False


def send_enter() -> bool:
    return _post_key_event(MAC_VK_MAP["return"], flags=0)


def inject_unicode_text(text: str) -> bool:
    """
    Direct Quartz Unicode text injection (bypasses clipboard completely).
    Note: Some Qt/Electron apps (like WeChat 4.x) may ignore CGEventKeyboardSetUnicodeString;
    default `clipboard` mode (with transient NSPasteboard tag) is recommended for universal compatibility.
    """
    if not text or sys.platform != "darwin":
        return False
    try:
        import Quartz

        src = Quartz.CGEventSourceCreate(Quartz.kCGEventSourceStatePrivate)
        # CGEventKeyboardSetUnicodeString supports up to 20 UTF-16 code units per event
        chunk_size = 12
        for i in range(0, len(text), chunk_size):
            chunk = text[i : i + chunk_size]
            utf16_len = len(chunk.encode("utf-16-le")) // 2
            ev_down = Quartz.CGEventCreateKeyboardEvent(src, 0, True)
            ev_up = Quartz.CGEventCreateKeyboardEvent(src, 0, False)
            Quartz.CGEventSetFlags(ev_down, 0)
            Quartz.CGEventSetFlags(ev_up, 0)
            Quartz.CGEventSetIntegerValueField(ev_down, Quartz.kCGEventSourceUserData, SYNTHETIC_EVENT_TAG)
            Quartz.CGEventSetIntegerValueField(ev_up, Quartz.kCGEventSourceUserData, SYNTHETIC_EVENT_TAG)
            Quartz.CGEventKeyboardSetUnicodeString(ev_down, utf16_len, chunk)
            Quartz.CGEventKeyboardSetUnicodeString(ev_up, utf16_len, chunk)
            Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev_down)
            time.sleep(0.003)
            Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev_up)
            time.sleep(0.005)
        return True
    except Exception:
        return False


def apply_live_patch_macos(
    backspaces: int,
    insert_text: str,
    *,
    typing_method: str = "clipboard",
) -> bool:
    """
    Apply a real-time diff patch (optional Backspaces + text insertion) into the active macOS app.
    Does NOT restore the clipboard on every delta — caller saves once on session start and restores once on session end!
    """
    if sys.platform != "darwin":
        return False
    if backspaces > 0:
        if not send_backspaces(backspaces):
            return False
        time.sleep(0.028)
    if not insert_text:
        return True
    if typing_method == "unicode":
        return inject_unicode_text(insert_text)
    if not set_clipboard_text(insert_text, transient=True):
        return False
    time.sleep(0.020)
    ok = send_cmd_v()
    if ok:
        # Let Electron/Chrome/IDEA/WeChat consume Cmd+V from NSPasteboard before any subsequent patch overwrites it!
        time.sleep(0.075)
    return ok


def paste_text_macos(
    text: str,
    *,
    auto_press_enter: bool = False,
    restore_clipboard: bool = True,
    typing_method: str = "clipboard",
) -> bool:
    """One-shot text paste at current cursor on macOS (non-destructive clipboard backup + transient tag)."""
    if not text or sys.platform != "darwin":
        return False
    wait_modifiers_released(0.55)
    if typing_method == "unicode":
        ok = inject_unicode_text(text)
        if ok and auto_press_enter:
            time.sleep(0.05)
            send_enter()
        return ok

    previous = get_clipboard_text() if restore_clipboard else None
    if not set_clipboard_text(text, transient=True):
        return False
    time.sleep(0.018)
    ok = send_cmd_v()
    if not ok:
        return False
    if auto_press_enter:
        time.sleep(0.06)
        send_enter()
    if restore_clipboard and previous is not None and previous != text:
        def _restore() -> None:
            time.sleep(0.45)
            if get_clipboard_text() == text:
                set_clipboard_text(previous, transient=False)

        threading.Thread(target=_restore, daemon=True).start()
    return True


_MAC_SOUND_MAP: dict[str, str] = {
    "start": "/System/Library/Sounds/Tink.aiff",
    "stop": "/System/Library/Sounds/Pop.aiff",
    "done": "/System/Library/Sounds/Glass.aiff",
    "cancel": "/System/Library/Sounds/Basso.aiff",
}


def play_sound_async(kind: str, enabled: bool) -> None:
    if not enabled or sys.platform != "darwin":
        return
    sound_path = _MAC_SOUND_MAP.get(kind, _MAC_SOUND_MAP["start"])
    if not os.path.exists(sound_path):
        return

    def _run() -> None:
        try:
            subprocess.run(
                ["afplay", "-v", "0.28", sound_path],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=1.5,
                check=False,
            )
        except Exception:
            pass

    threading.Thread(target=_run, daemon=True).start()


def acquire_macos_lock(lock_path: Path) -> Any:
    """Single-instance advisory flock on macOS/POSIX."""
    import fcntl

    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fp = open(lock_path, "a+", encoding="utf-8")
    try:
        fcntl.flock(fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        fp.seek(0)
        fp.truncate()
        fp.write(f"{os.getpid()}\n")
        fp.flush()
        return fp
    except BlockingIOError:
        fp.close()
        return None


# ---------------- Native macOS AudioToolbox AudioQueue Input Stream ----------------

_AUDIO_TOOLBOX_LIB: Any = None
_AUDIO_TOOLBOX_LOCK = threading.Lock()


class _AudioStreamBasicDescription(ctypes.Structure):
    _fields_ = [
        ("mSampleRate", ctypes.c_double),
        ("mFormatID", ctypes.c_uint32),
        ("mFormatFlags", ctypes.c_uint32),
        ("mBytesPerPacket", ctypes.c_uint32),
        ("mFramesPerPacket", ctypes.c_uint32),
        ("mBytesPerFrame", ctypes.c_uint32),
        ("mChannelsPerFrame", ctypes.c_uint32),
        ("mBitsPerChannel", ctypes.c_uint32),
        ("mReserved", ctypes.c_uint32),
    ]


class _AudioQueueBuffer(ctypes.Structure):
    _fields_ = [
        ("mAudioDataBytesCapacity", ctypes.c_uint32),
        ("mAudioData", ctypes.c_void_p),
        ("mAudioDataByteSize", ctypes.c_uint32),
        ("mUserData", ctypes.c_void_p),
        ("mPacketDescriptionCapacity", ctypes.c_uint32),
        ("mPacketDescriptions", ctypes.c_void_p),
        ("mPacketDescriptionCount", ctypes.c_uint32),
    ]


_AQBufferRef = ctypes.POINTER(_AudioQueueBuffer)
_AQInputCallback = ctypes.CFUNCTYPE(
    None,
    ctypes.c_void_p,
    ctypes.c_void_p,
    _AQBufferRef,
    ctypes.c_void_p,
    ctypes.c_uint32,
    ctypes.c_void_p,
)


def _get_audio_toolbox() -> Any:
    """Lazy-load Apple's native AudioToolbox.framework C ABI once with argtypes configured."""
    global _AUDIO_TOOLBOX_LIB
    if _AUDIO_TOOLBOX_LIB is not None:
        return _AUDIO_TOOLBOX_LIB
    with _AUDIO_TOOLBOX_LOCK:
        if _AUDIO_TOOLBOX_LIB is not None:
            return _AUDIO_TOOLBOX_LIB
        at = ctypes.CDLL("/System/Library/Frameworks/AudioToolbox.framework/AudioToolbox")
        at.AudioQueueNewInput.argtypes = [
            ctypes.POINTER(_AudioStreamBasicDescription),
            _AQInputCallback,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.POINTER(ctypes.c_void_p),
        ]
        at.AudioQueueNewInput.restype = ctypes.c_int32
        at.AudioQueueAllocateBuffer.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.POINTER(_AQBufferRef)]
        at.AudioQueueAllocateBuffer.restype = ctypes.c_int32
        at.AudioQueueEnqueueBuffer.argtypes = [ctypes.c_void_p, _AQBufferRef, ctypes.c_uint32, ctypes.c_void_p]
        at.AudioQueueEnqueueBuffer.restype = ctypes.c_int32
        at.AudioQueueStart.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        at.AudioQueueStart.restype = ctypes.c_int32
        at.AudioQueueStop.argtypes = [ctypes.c_void_p, ctypes.c_bool]
        at.AudioQueueStop.restype = ctypes.c_int32
        at.AudioQueueDispose.argtypes = [ctypes.c_void_p, ctypes.c_bool]
        at.AudioQueueDispose.restype = ctypes.c_int32
        _AUDIO_TOOLBOX_LIB = at
        return at


class MacAudioQueueInputStream:
    """
    Native macOS AudioToolbox AudioQueue PCM16 input stream (~19ms start, ~1.6ms stop+dispose).
    Completely bypasses PortAudio/AUHAL's macOS startStopCallback <-> AudioOutputUnitStop ABBA mutex deadlock.
    Exposes the same `.start()` / `.stop()` / `.close()` interface as `sounddevice.RawInputStream`.
    """

    is_fast_sync_close: bool = True

    def __init__(
        self,
        *,
        samplerate: int = 16000,
        channels: int = 1,
        blocksize: int = 800,
        callback: Callable[[bytes, int, Any, Any], None],
    ) -> None:
        self.samplerate = int(samplerate)
        self.channels = max(1, int(channels))
        self.blocksize = max(160, int(blocksize))
        self._callback = callback
        self._bytes_per_frame = self.channels * 2
        self._buf_bytes = max(320, self.blocksize * self._bytes_per_frame)
        self._queue: ctypes.c_void_p | None = None
        self._buffers: list[Any] = []
        self._cb_ref: Any = None
        self._stopped: bool = False
        self._stop_called: bool = False
        self._closed: bool = False

    def start(self) -> None:
        if sys.platform != "darwin":
            raise RuntimeError("MacAudioQueueInputStream is macOS-only")
        at = _get_audio_toolbox()
        k_lpcm = int.from_bytes(b"lpcm", "big")
        # kLinearPCMFormatFlagIsSignedInteger (0x04) | kLinearPCMFormatFlagIsPacked (0x08) = 0x0C
        asbd = _AudioStreamBasicDescription(
            float(self.samplerate),
            k_lpcm,
            0x0C,
            self._bytes_per_frame,
            1,
            self._bytes_per_frame,
            self.channels,
            16,
            0,
        )
        bytes_per_frame = self._bytes_per_frame
        user_cb = self._callback

        def _aq_cb(
            user_data: Any,
            aq: Any,
            buf_ptr: Any,
            start_time: Any,
            num_pkts: int,
            pkt_desc: Any,
        ) -> None:
            try:
                if not buf_ptr:
                    return
                buf = buf_ptr.contents
                nbytes = int(buf.mAudioDataByteSize)
                if buf.mAudioData and nbytes > 0:
                    raw = ctypes.string_at(buf.mAudioData, nbytes)
                    user_cb(raw, nbytes // bytes_per_frame, None, None)
                if not self._stopped and aq:
                    at.AudioQueueEnqueueBuffer(aq, buf_ptr, 0, None)
            except Exception:
                pass

        cb_ref = _AQInputCallback(_aq_cb)
        q = ctypes.c_void_p()
        status = int(at.AudioQueueNewInput(ctypes.byref(asbd), cb_ref, None, None, None, 0, ctypes.byref(q)))
        if status != 0 or not q.value:
            raise RuntimeError(f"AudioQueueNewInput failed (OSStatus={status})")

        self._queue = q
        self._cb_ref = cb_ref
        self._buffers = []
        self._stopped = False
        self._stop_called = False
        self._closed = False
        try:
            for _ in range(3):
                bp = _AQBufferRef()
                st_alloc = int(at.AudioQueueAllocateBuffer(q, self._buf_bytes, ctypes.byref(bp)))
                if st_alloc != 0:
                    raise RuntimeError(f"AudioQueueAllocateBuffer failed (OSStatus={st_alloc})")
                st_enq = int(at.AudioQueueEnqueueBuffer(q, bp, 0, None))
                if st_enq != 0:
                    raise RuntimeError(f"AudioQueueEnqueueBuffer failed (OSStatus={st_enq})")
                self._buffers.append(bp)
            st_start = int(at.AudioQueueStart(q, None))
            if st_start != 0:
                raise RuntimeError(f"AudioQueueStart failed (OSStatus={st_start})")
        except Exception:
            self.close()
            raise

    def stop(self) -> None:
        self._stopped = True
        if self._stop_called or self._queue is None or not self._queue.value:
            return
        self._stop_called = True
        try:
            at = _get_audio_toolbox()
            at.AudioQueueStop(self._queue, True)
        except Exception:
            pass

    def close(self) -> None:
        if self._closed:
            return
        self.stop()
        q = self._queue
        self._closed = True
        if q is not None and q.value:
            try:
                at = _get_audio_toolbox()
                at.AudioQueueDispose(q, True)
            except Exception:
                pass
        # Only release ctypes references AFTER AudioQueueDispose returns so the C audio thread is guaranteed gone
        self._queue = None
        self._buffers.clear()
        self._cb_ref = None


# ---------------- Native macOS AppKit Floating Subtitle HUD + Menu Bar ----------------


def _rgba(hex_color: str, alpha: float = 1.0) -> Any:
    from AppKit import NSColor

    s = hex_color.lstrip("#")
    r = int(s[0:2], 16) / 255.0
    g = int(s[2:4], 16) / 255.0
    b = int(s[4:6], 16) / 255.0
    return NSColor.colorWithCalibratedRed_green_blue_alpha_(r, g, b, alpha)


def _make_menubar_nsimage(color_hex: str) -> Any:
    from AppKit import NSImage
    from Foundation import NSData, NSMakeSize
    from PIL import Image, ImageDraw

    # 44x36 px (@2x Retina -> 22x18 pt) supersampled sleek keyboard + bottom-right mini-microphone icon
    out_w, out_h = 44, 36
    scale = 4
    W, H = out_w * scale, out_h * scale
    img = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    is_idle = color_hex.lower() == "#22c55e"
    kb_border = (203, 213, 225, 255) if is_idle else color_hex
    kb_fill = (15, 23, 42, 240)
    key_fill = (241, 245, 249, 250) if is_idle else color_hex

    # Main horizontal keyboard body
    kx0, ky0 = int(W * 0.04), int(H * 0.14)
    kx1, ky1 = int(W * 0.86), int(H * 0.78)
    rad = max(6, int(H * 0.13))
    stroke = max(4, int(H * 0.06))
    draw.rounded_rectangle((kx0, ky0, kx1, ky1), radius=rad, fill=kb_fill, outline=kb_border, width=stroke)

    kw, kh = kx1 - kx0, ky1 - ky0
    # Row 1: 4 keycaps
    r1_y0, r1_y1 = ky0 + int(kh * 0.21), ky0 + int(kh * 0.36)
    for i in range(4):
        x0 = kx0 + int(kw * (0.11 + i * 0.21))
        draw.rounded_rectangle((x0, r1_y0, x0 + int(kw * 0.15), r1_y1), radius=3, fill=key_fill)
    # Row 2: 3 keycaps (bottom-right leaves space for mini mic)
    r2_y0, r2_y1 = ky0 + int(kh * 0.45), ky0 + int(kh * 0.60)
    for i in range(3):
        x0 = kx0 + int(kw * (0.11 + i * 0.21))
        draw.rounded_rectangle((x0, r2_y0, x0 + int(kw * 0.15), r2_y1), radius=3, fill=key_fill)
    # Row 3: spacebar
    r3_y0, r3_y1 = ky0 + int(kh * 0.69), ky0 + int(kh * 0.82)
    draw.rounded_rectangle((kx0 + int(kw * 0.16), r3_y0, kx0 + int(kw * 0.56), r3_y1), radius=3, fill=key_fill)

    # Bottom-right mini microphone badge
    cx, cy = int(W * 0.79), int(H * 0.70)
    halo_r = int(H * 0.255)
    draw.ellipse(
        (cx - halo_r, cy - halo_r, cx + halo_r, cy + halo_r),
        fill=(15, 23, 42, 255),
        outline=color_hex,
        width=max(3, int(H * 0.035)),
    )
    mw = max(4, int(H * 0.068))
    draw.rounded_rectangle((cx - mw, cy - int(H * 0.155), cx + mw, cy + int(H * 0.02)), radius=mw, fill=color_hex)
    aw = int(H * 0.125)
    arc_w = max(3, int(H * 0.042))
    draw.arc((cx - aw, cy - int(H * 0.075), cx + aw, cy + int(H * 0.095)), start=0, end=180, fill=color_hex, width=arc_w)
    stem_top, stem_bot = cy + int(H * 0.09), cy + int(H * 0.165)
    draw.line((cx, stem_top, cx, stem_bot), fill=color_hex, width=arc_w)
    draw.line((cx - int(H * 0.075), stem_bot, cx + int(H * 0.075), stem_bot), fill=color_hex, width=arc_w)

    img = img.resize((out_w, out_h), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    data = NSData.dataWithBytes_length_(buf.getvalue(), len(buf.getvalue()))
    ns_img = NSImage.alloc().initWithData_(data)
    ns_img.setSize_(NSMakeSize(22, 18))
    return ns_img


def _active_screen_visible_frame() -> Any:
    from AppKit import NSEvent, NSScreen

    mouse = NSEvent.mouseLocation()
    for scr in NSScreen.screens():
        f = scr.frame()
        if (
            f.origin.x <= mouse.x <= f.origin.x + f.size.width
            and f.origin.y <= mouse.y <= f.origin.y + f.size.height
        ):
            return scr.visibleFrame()
    main_scr = NSScreen.mainScreen()
    return main_scr.visibleFrame()


def _format_tail_subtitle(committed: str, live: str, max_chars: int = 34) -> tuple[str, str]:
    """Keep the most recent characters visible in the floating live subtitle pill."""
    full_len = len(committed) + len(live)
    if full_len <= max_chars:
        return committed, live
    if len(live) >= max_chars:
        return "", "…" + live[-(max_chars - 1) :]
    rem = max_chars - len(live) - 1
    if rem <= 0:
        return "…", live
    return "…" + committed[-rem:], live


class MacNativeHUDAndTray:
    """
    Unified main-thread macOS Cocoa app (NSApplicationActivationPolicyAccessory):
      1. Native Menu Bar icon & dropdown menu (zero Dock icon, zero pystray thread crash!)
      2. Native NSPanel floating live-subtitle capsule with NSWindowStyleMaskNonactivatingPanel
         (100% guaranteed zero focus steal, floats over full-screen apps, click-through!)
    """

    def __init__(self, enabled: bool = True, callbacks: dict[str, Callable[..., Any]] | None = None) -> None:
        self.enabled = enabled
        self._callbacks = callbacks or {}
        self._cmd_q: queue.Queue[tuple[str, dict[str, Any]]] = queue.Queue()
        self._delegate: Any = None

    def post(self, cmd: str, **kwargs: Any) -> None:
        # Always allow tray & quit commands even when HUD visual capsule is disabled
        if self.enabled or cmd in ("quit", "tray_color", "menu_refresh"):
            self._cmd_q.put((cmd, kwargs))

    def run_mainloop(self) -> None:
        import objc
        from AppKit import (
            NSApplication,
            NSApplicationActivationPolicyAccessory,
            NSAttributedString,
            NSBackingStoreBuffered,
            NSBezierPath,
            NSColor,
            NSFont,
            NSFontAttributeName,
            NSForegroundColorAttributeName,
            NSLineBreakByTruncatingHead,
            NSMenu,
            NSMenuItem,
            NSMutableAttributedString,
            NSPanel,
            NSPopUpMenuWindowLevel,
            NSStatusBar,
            NSTextField,
            NSVariableStatusItemLength,
            NSView,
            NSWindowCollectionBehaviorCanJoinAllSpaces,
            NSWindowCollectionBehaviorFullScreenAuxiliary,
            NSWindowCollectionBehaviorStationary,
            NSWindowStyleMaskBorderless,
            NSWindowStyleMaskNonactivatingPanel,
        )
        from Foundation import NSMakeRect, NSObject, NSTimer

        outer = self

        class _GlassContainerView(NSView):
            def initWithFrame_(self, frame: Any) -> Any:
                self = objc.super(_GlassContainerView, self).initWithFrame_(frame)
                if self is None:
                    return None
                return self

            def drawRect_(self, dirtyRect: Any) -> None:
                b = self.bounds()
                inset = NSMakeRect(0.5, 0.5, b.size.width - 1.0, b.size.height - 1.0)
                path = NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(inset, 15.0, 15.0)
                _rgba("#0f172a", 0.94).setFill()
                path.fill()
                _rgba("#64748b", 0.36).setStroke()
                path.setLineWidth_(1.0)
                path.stroke()

        class _DotView(NSView):
            def initWithFrame_(self, frame: Any) -> Any:
                self = objc.super(_DotView, self).initWithFrame_(frame)
                if self is None:
                    return None
                self._color_hex = "#22c55e"
                return self

            def drawRect_(self, dirtyRect: Any) -> None:
                _rgba(self._color_hex, 1.0).setFill()
                b = self.bounds()
                NSBezierPath.bezierPathWithOvalInRect_(NSMakeRect(1, 1, b.size.width - 2, b.size.height - 2)).fill()

        class _WaveformView(NSView):
            def initWithFrame_(self, frame: Any) -> Any:
                self = objc.super(_WaveformView, self).initWithFrame_(frame)
                if self is None:
                    return None
                self._levels = [0.1] * 14
                self._color_hex = "#38bdf8"
                return self

            def drawRect_(self, dirtyRect: Any) -> None:
                _rgba(self._color_hex, 0.95).setFill()
                mid_y = self.bounds().size.height / 2.0
                for idx, lv in enumerate(self._levels):
                    clamped = max(0.08, min(1.0, float(lv)))
                    half_h = max(2.0, clamped * 11.0)
                    bx = idx * 6.0 + 1.0
                    rect = NSMakeRect(bx, mid_y - half_h, 3.2, half_h * 2.0)
                    NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(rect, 1.5, 1.5).fill()

        class _CocoaHost(NSObject):
            def initWithOwner_(self, owner_ref: Any) -> Any:
                self = objc.super(_CocoaHost, self).init()
                if self is None:
                    return None
                self._owner = owner_ref
                self._visible = False
                self._expanded = False
                self._mode = "idle"
                self._rec_started_at = 0.0
                self._rec_hint = ""
                self._hide_at: float | None = None
                self._levels = [0.1] * 14
                self._panel = None
                self._container = None
                self._dot = None
                self._status_lbl = None
                self._sub_lbl = None
                self._wave = None
                self._status_item = None
                self._menu = None
                self._history_submenu = None
                self._timer = None
                self._event_tap = None
                self._tap_source = None
                self._tap_cb_ref = None
                self._hid_mgr = None
                self._hid_cb_ref = None
                self._fn_is_down = False
                self._menu_items: dict[str, Any] = {}
                return self

            @objc.python_method
            def setup_ui(self) -> None:
                # 1. Menu Bar Status Item
                self._status_item = NSStatusBar.systemStatusBar().statusItemWithLength_(NSVariableStatusItemLength)
                btn = self._status_item.button()
                if btn is not None:
                    btn.setImage_(_make_menubar_nsimage("#22c55e"))
                    btn.setToolTip_("SenseVoice 极速语音输入（按住 Fn 说话松开停止 / ⌥+~ 开关长录）")

                menu = NSMenu.alloc().init()
                menu.setDelegate_(self)
                self._menu = menu

                def _add_item(key: str, title: str, action: str | None, *, enabled: bool = True, tag: int = 0) -> Any:
                    item = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(title, action, "")
                    if action:
                        item.setTarget_(self)
                    item.setEnabled_(enabled)
                    item.setTag_(tag)
                    menu.addItem_(item)
                    self._menu_items[key] = item
                    return item

                _add_item("toggle", "🎙️ 开始 / 停止实时语音输入 (⌥+~ / ⌃+⌥+Space)", "onToggleRecording:")
                _add_item("hint", "⌨️ 按住【Fn (🌐)】开始说话，松开停止 · Esc 取消", None, enabled=False)
                menu.addItem_(NSMenuItem.separatorItem())

                _add_item("mode_diff", "⚡ 实时模式：逐字边说边写（类微信，推荐）", "onSelectLiveMode:", tag=1)
                _add_item("mode_stable", "🛡️ 实时模式：稳妥前缀边说边写（零回删）", "onSelectLiveMode:", tag=2)
                _add_item("mode_sub", "💬 实时模式：仅悬浮字幕 + 松手整句上屏", "onSelectLiveMode:", tag=3)
                _add_item("mode_off", "🚀 经典模式：松手 0.1s 极速整句上屏", "onSelectLiveMode:", tag=4)
                menu.addItem_(NSMenuItem.separatorItem())

                _add_item("copy_last", "📋 复制上次识别文本", "onCopyLast:")
                hist_parent = _add_item("history", "🕒 最近语音历史（15条）", None, enabled=True)
                hist_sub = NSMenu.alloc().init()
                hist_parent.setSubmenu_(hist_sub)
                self._history_submenu = hist_sub

                _add_item("ai_polish_last", "✨ AI 一键润色上次内容 → 剪贴板", "onAIPolishLast:")
                menu.addItem_(NSMenuItem.separatorItem())

                _add_item("fillers", "🧹 口语顺滑（自动去「嗯/呃/那个」）", "onToggleFillers:")
                _add_item("spacing", "🔤 中英混排自动加空格", "onToggleSpacing:")
                _add_item("voice_cmds", "🗣️ 轻量语音指令（「换行」「发送」「撤销」）", "onToggleVoiceCommands:")
                _add_item("ai_polish_auto", "🤖 录音后自动 AI 润色（0 本地负载）", "onToggleAIPolishAuto:")
                menu.addItem_(NSMenuItem.separatorItem())

                _add_item("engine", "🚀 优先本地 SenseVoice 极速识别 (~0.05s)", "onToggleEngine:")
                _add_item("enter", "↩️ 上屏后自动按回车发送", "onToggleEnter:")
                _add_item("beeps", "🔔 录音提示音", "onToggleBeeps:")
                _add_item("logs", "📂 打开日志目录", "onOpenLogs:")
                _add_item("ax_perm", "🔐 1. 辅助功能权限检查 / 打开设置", "onOpenAccessibility:")
                _add_item("im_perm", "⌨️ 2. 输入监控权限检查 / 打开设置", "onOpenInputMonitoring:")
                _add_item("reveal_py", "📁 在 Finder 中定位 Python.app（可拖进权限列表）", "onRevealPythonApp:")
                _add_item("restart", "🔄 重启语音输入（授权后点此立即生效）", "onRestartSelf:")
                menu.addItem_(NSMenuItem.separatorItem())
                _add_item("quit", "❌ 退出语音输入", "onQuit:")

                self._status_item.setMenu_(menu)

                # 2. Floating Non-Activating Subtitle Capsule NSPanel
                if self._owner.enabled:
                    w, h = 440.0, 50.0
                    style = NSWindowStyleMaskBorderless | NSWindowStyleMaskNonactivatingPanel
                    panel = NSPanel.alloc().initWithContentRect_styleMask_backing_defer_(
                        NSMakeRect(200.0, 120.0, w, h),
                        style,
                        NSBackingStoreBuffered,
                        False,
                    )
                    panel.setOpaque_(False)
                    panel.setBackgroundColor_(NSColor.clearColor())
                    panel.setHasShadow_(True)
                    panel.setFloatingPanel_(True)
                    panel.setWorksWhenModal_(True)
                    panel.setLevel_(NSPopUpMenuWindowLevel)
                    panel.setCollectionBehavior_(
                        NSWindowCollectionBehaviorCanJoinAllSpaces
                        | NSWindowCollectionBehaviorFullScreenAuxiliary
                        | NSWindowCollectionBehaviorStationary
                    )
                    panel.setHidesOnDeactivate_(False)
                    panel.setIgnoresMouseEvents_(True)

                    container = _GlassContainerView.alloc().initWithFrame_(NSMakeRect(0, 0, w, h))
                    panel.setContentView_(container)

                    dot = _DotView.alloc().initWithFrame_(NSMakeRect(16, 18, 12, 12))
                    container.addSubview_(dot)

                    status_lbl = NSTextField.alloc().initWithFrame_(NSMakeRect(36, 14, 296, 22))
                    status_lbl.setEditable_(False)
                    status_lbl.setSelectable_(False)
                    status_lbl.setBordered_(False)
                    status_lbl.setDrawsBackground_(False)
                    status_lbl.setTextColor_(_rgba("#f8fafc", 1.0))
                    status_lbl.setFont_(NSFont.systemFontOfSize_weight_(13.0, 0.25))
                    status_lbl.setStringValue_("准备就绪")
                    container.addSubview_(status_lbl)

                    sub_lbl = NSTextField.alloc().initWithFrame_(NSMakeRect(18, 10, 564, 48))
                    sub_lbl.setEditable_(False)
                    sub_lbl.setSelectable_(False)
                    sub_lbl.setBordered_(False)
                    sub_lbl.setDrawsBackground_(False)
                    sub_lbl.setUsesSingleLineMode_(False)
                    sub_lbl.setLineBreakMode_(NSLineBreakByTruncatingHead)
                    sub_lbl.setMaximumNumberOfLines_(2)
                    sub_lbl.setTextColor_(_rgba("#ffffff", 1.0))
                    sub_lbl.setFont_(NSFont.systemFontOfSize_weight_(15.5, 0.22))
                    sub_lbl.setHidden_(True)
                    container.addSubview_(sub_lbl)

                    wave = _WaveformView.alloc().initWithFrame_(NSMakeRect(340, 12, 86, 26))
                    container.addSubview_(wave)

                    self._panel = panel
                    self._container = container
                    self._dot = dot
                    self._status_lbl = status_lbl
                    self._sub_lbl = sub_lbl
                    self._wave = wave
                    self._layout_panel(expanded=False)

                # 3. Native IOKit IOHIDManager (primary Fn hardware source) + CGEventTap on main CFRunLoop
                self._setup_hid_fn_monitor()
                self._setup_event_tap()

                # 4. 50Hz main-thread timer draining UI command queue for instant HUD response
                self._timer = NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(
                    0.02, self, "pollTimer:", None, True
                )

            @objc.python_method
            def _emit_fn_state(self, is_down: bool, code: int) -> None:
                if is_down == self._fn_is_down:
                    return
                self._fn_is_down = is_down
                on_key_event = self._owner._callbacks.get("on_key_event")
                if on_key_event:
                    on_key_event("fn", is_down, code)

            @objc.python_method
            def _setup_hid_fn_monitor(self) -> None:
                """
                Direct IOKit IOHIDManager listener for Apple Silicon built-in & Magic Keyboard Fn/Globe key:
                  - UsagePage 0xFF (255), Usage 0x03 (3): Apple Internal Keyboard Fn/Globe
                  - UsagePage 0x0C (12),  Usage 0x029D (669): External Apple Magic Keyboard Globe
                Works on macOS Sonoma/Sequoia/27 even when CGEventTap filters out raw Globe events!
                """
                on_hid_status = self._owner._callbacks.get("on_hid_status")
                try:
                    import ctypes

                    iokit = ctypes.cdll.LoadLibrary("/System/Library/Frameworks/IOKit.framework/IOKit")
                    cf = ctypes.cdll.LoadLibrary("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")

                    IOHIDValueCallback = ctypes.CFUNCTYPE(
                        None, ctypes.c_void_p, ctypes.c_int32, ctypes.c_void_p, ctypes.c_void_p
                    )
                    iokit.IOHIDManagerCreate.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
                    iokit.IOHIDManagerCreate.restype = ctypes.c_void_p
                    iokit.IOHIDManagerSetDeviceMatching.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
                    iokit.IOHIDManagerSetDeviceMatching.restype = None
                    iokit.IOHIDManagerRegisterInputValueCallback.argtypes = [
                        ctypes.c_void_p,
                        IOHIDValueCallback,
                        ctypes.c_void_p,
                    ]
                    iokit.IOHIDManagerRegisterInputValueCallback.restype = None
                    iokit.IOHIDManagerScheduleWithRunLoop.argtypes = [
                        ctypes.c_void_p,
                        ctypes.c_void_p,
                        ctypes.c_void_p,
                    ]
                    iokit.IOHIDManagerScheduleWithRunLoop.restype = None
                    iokit.IOHIDManagerOpen.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
                    iokit.IOHIDManagerOpen.restype = ctypes.c_int32
                    iokit.IOHIDValueGetElement.argtypes = [ctypes.c_void_p]
                    iokit.IOHIDValueGetElement.restype = ctypes.c_void_p
                    iokit.IOHIDElementGetUsagePage.argtypes = [ctypes.c_void_p]
                    iokit.IOHIDElementGetUsagePage.restype = ctypes.c_uint32
                    iokit.IOHIDElementGetUsage.argtypes = [ctypes.c_void_p]
                    iokit.IOHIDElementGetUsage.restype = ctypes.c_uint32
                    iokit.IOHIDValueGetIntegerValue.argtypes = [ctypes.c_void_p]
                    iokit.IOHIDValueGetIntegerValue.restype = ctypes.c_long
                    cf.CFRunLoopGetCurrent.argtypes = []
                    cf.CFRunLoopGetCurrent.restype = ctypes.c_void_p

                    kCFRunLoopCommonModes = ctypes.c_void_p.in_dll(cf, "kCFRunLoopCommonModes")

                    def _hid_cb(ctx: Any, res: int, sender: Any, value: Any) -> None:
                        try:
                            if not value:
                                return
                            elem = iokit.IOHIDValueGetElement(value)
                            if not elem:
                                return
                            page = int(iokit.IOHIDElementGetUsagePage(elem))
                            usage = int(iokit.IOHIDElementGetUsage(elem))
                            if (page == 0xFF and usage == 0x03) or (page == 0x0C and usage == 0x029D):
                                pressed = int(iokit.IOHIDValueGetIntegerValue(value)) != 0
                                self._emit_fn_state(pressed, (page << 16) | usage)
                        except Exception:
                            pass

                    cb_ref = IOHIDValueCallback(_hid_cb)
                    mgr = iokit.IOHIDManagerCreate(None, 0)
                    if not mgr:
                        if on_hid_status:
                            on_hid_status(False, "IOHIDManagerCreate returned NULL")
                        return
                    iokit.IOHIDManagerSetDeviceMatching(mgr, None)
                    iokit.IOHIDManagerRegisterInputValueCallback(mgr, cb_ref, None)
                    iokit.IOHIDManagerScheduleWithRunLoop(mgr, cf.CFRunLoopGetCurrent(), kCFRunLoopCommonModes)
                    ret = int(iokit.IOHIDManagerOpen(mgr, 0))
                    if ret == 0:
                        self._hid_mgr = mgr
                        self._hid_cb_ref = cb_ref
                        if on_hid_status:
                            on_hid_status(True, "kIOReturnSuccess (0xFF/0x03 + 0x0C/0x029D)")
                    else:
                        if on_hid_status:
                            on_hid_status(False, f"IOHIDManagerOpen ret={hex(ret & 0xFFFFFFFF)}")
                except Exception as exc:
                    if on_hid_status:
                        on_hid_status(False, str(exc))

            @objc.python_method
            def _setup_event_tap(self) -> None:
                on_key_event = self._owner._callbacks.get("on_key_event")
                on_tap_status = self._owner._callbacks.get("on_tap_status")
                if not on_key_event:
                    return
                try:
                    import Quartz

                    fn_mask = int(Quartz.kCGEventFlagMaskSecondaryFn)
                    mod_kc_map: dict[int, tuple[str, int]] = {
                        59: ("ctrl_l", int(Quartz.kCGEventFlagMaskControl)),
                        62: ("ctrl_r", int(Quartz.kCGEventFlagMaskControl)),
                        58: ("alt_l", int(Quartz.kCGEventFlagMaskAlternate)),
                        61: ("alt_r", int(Quartz.kCGEventFlagMaskAlternate)),
                        55: ("cmd_l", int(Quartz.kCGEventFlagMaskCommand)),
                        54: ("cmd_r", int(Quartz.kCGEventFlagMaskCommand)),
                    }
                    key_kc_map: dict[int, str] = {
                        49: "space",
                        50: "tilde",
                        53: "esc",
                    }
                    mod_state: dict[str, bool] = {
                        "fn": False,
                        "ctrl_l": False,
                        "ctrl_r": False,
                        "alt_l": False,
                        "alt_r": False,
                        "cmd_l": False,
                        "cmd_r": False,
                        "caps_lock": False,
                    }

                    def _tap_cb(proxy: Any, ev_type: int, event: Any, refcon: Any) -> Any:
                        try:
                            if ev_type in (
                                Quartz.kCGEventTapDisabledByTimeout,
                                Quartz.kCGEventTapDisabledByUserInput,
                            ):
                                if self._event_tap is not None:
                                    Quartz.CGEventTapEnable(self._event_tap, True)
                                return event

                            # Ignore our own synthetic Cmd+V / Backspace / Return events!
                            if int(Quartz.CGEventGetIntegerValueField(event, Quartz.kCGEventSourceUserData)) == SYNTHETIC_EVENT_TAG:
                                return event

                            if ev_type == Quartz.kCGEventFlagsChanged:
                                flags = int(Quartz.CGEventGetFlags(event))
                                kc = int(Quartz.CGEventGetIntegerValueField(event, Quartz.kCGKeyboardEventKeycode))
                                # Only emit Fn from CGEventTap when IOHIDManager isn't active (prevents 5ms double-bounce)
                                if self._hid_mgr is None:
                                    fn_now = bool(flags & fn_mask)
                                    if fn_now != mod_state["fn"]:
                                        mod_state["fn"] = fn_now
                                        self._emit_fn_state(fn_now, kc)
                                if kc in mod_kc_map:
                                    name, bit = mod_kc_map[kc]
                                    down = bool(flags & bit)
                                    if down != mod_state[name]:
                                        mod_state[name] = down
                                        on_key_event(name, down, kc)
                            elif ev_type == Quartz.kCGEventKeyDown:
                                kc = int(Quartz.CGEventGetIntegerValueField(event, Quartz.kCGKeyboardEventKeycode))
                                kname = key_kc_map.get(kc, f"mac_kc:{kc}")
                                on_key_event(kname, True, kc)
                            elif ev_type == Quartz.kCGEventKeyUp:
                                kc = int(Quartz.CGEventGetIntegerValueField(event, Quartz.kCGKeyboardEventKeycode))
                                kname = key_kc_map.get(kc, f"mac_kc:{kc}")
                                on_key_event(kname, False, kc)
                        except Exception:
                            pass
                        return event

                    mask = (
                        Quartz.CGEventMaskBit(Quartz.kCGEventFlagsChanged)
                        | Quartz.CGEventMaskBit(Quartz.kCGEventKeyDown)
                        | Quartz.CGEventMaskBit(Quartz.kCGEventKeyUp)
                    )
                    tap = Quartz.CGEventTapCreate(
                        Quartz.kCGSessionEventTap,
                        Quartz.kCGHeadInsertEventTap,
                        Quartz.kCGEventTapOptionListenOnly,
                        mask,
                        _tap_cb,
                        None,
                    )
                    if tap is None:
                        if on_tap_status:
                            on_tap_status(False, "CGEventTapCreate returned None")
                        return

                    src = Quartz.CFMachPortCreateRunLoopSource(None, tap, 0)
                    Quartz.CFRunLoopAddSource(Quartz.CFRunLoopGetCurrent(), src, Quartz.kCFRunLoopCommonModes)
                    Quartz.CGEventTapEnable(tap, True)
                    self._event_tap = tap
                    self._tap_source = src
                    self._tap_cb_ref = _tap_cb
                    if on_tap_status:
                        on_tap_status(True, "ok")
                except Exception as exc:
                    if on_tap_status:
                        on_tap_status(False, str(exc))

            @objc.python_method
            def _layout_panel(self, expanded: bool) -> None:
                if self._panel is None:
                    return
                self._expanded = expanded
                vf = _active_screen_visible_frame()
                if expanded:
                    w, h = 600.0, 102.0
                else:
                    w, h = 440.0, 50.0
                x = vf.origin.x + (vf.size.width - w) / 2.0
                y = vf.origin.y + 68.0
                self._panel.setFrame_display_(NSMakeRect(x, y, w, h), True)
                self._container.setFrame_(NSMakeRect(0, 0, w, h))
                if expanded:
                    # Top compact bar + bottom 2-line crisp live subtitle row
                    self._dot.setFrame_(NSMakeRect(18, h - 28, 11, 11))
                    self._status_lbl.setFrame_(NSMakeRect(36, h - 33, w - 140, 20))
                    self._status_lbl.setFont_(NSFont.systemFontOfSize_weight_(12.0, 0.2))
                    self._wave.setFrame_(NSMakeRect(w - 102, h - 35, 86, 24))
                    self._sub_lbl.setFrame_(NSMakeRect(18, 10, w - 36, 48))
                    self._sub_lbl.setHidden_(False)
                else:
                    self._dot.setFrame_(NSMakeRect(16, 19, 12, 12))
                    self._status_lbl.setFrame_(NSMakeRect(36, 14, w - 140, 22))
                    self._status_lbl.setFont_(NSFont.systemFontOfSize_weight_(13.0, 0.25))
                    self._wave.setFrame_(NSMakeRect(w - 100, 12, 86, 26))
                    self._sub_lbl.setHidden_(True)

            @objc.python_method
            def _show_panel(self) -> None:
                if self._panel is None:
                    return
                self._hide_at = None
                if not self._visible:
                    self._layout_panel(expanded=self._expanded)
                    self._panel.orderFrontRegardless()
                    self._visible = True

            @objc.python_method
            def _hide_panel(self) -> None:
                self._hide_at = None
                if self._panel is not None and self._visible:
                    self._panel.orderOut_(None)
                    self._visible = False
                self._mode = "idle"
                if self._expanded:
                    self._layout_panel(expanded=False)

            @objc.python_method
            def _set_subtitle_text(self, committed: str, live: str) -> None:
                if self._panel is None:
                    return
                if not committed and not live:
                    if self._expanded:
                        self._layout_panel(expanded=False)
                    return
                if not self._expanded:
                    self._layout_panel(expanded=True)
                c_disp, l_disp = _format_tail_subtitle(committed, live, max_chars=58)
                attr = NSMutableAttributedString.alloc().init()
                font = NSFont.systemFontOfSize_weight_(15.5, 0.22)
                if c_disp:
                    part1 = NSAttributedString.alloc().initWithString_attributes_(
                        c_disp,
                        {NSFontAttributeName: font, NSForegroundColorAttributeName: _rgba("#f8fafc", 1.0)},
                    )
                    attr.appendAttributedString_(part1)
                if l_disp:
                    part2 = NSAttributedString.alloc().initWithString_attributes_(
                        l_disp,
                        {NSFontAttributeName: font, NSForegroundColorAttributeName: _rgba("#38bdf8", 1.0)},
                    )
                    attr.appendAttributedString_(part2)
                self._sub_lbl.setAttributedStringValue_(attr)

            def menuWillOpen_(self, menu: Any) -> None:
                if menu != self._menu:
                    return
                get_state = self._owner._callbacks.get("get_state")
                if not get_state:
                    return
                st = get_state()
                live_mode = st.get("live_mode", "diff_patch")
                self._menu_items["mode_diff"].setState_(1 if live_mode == "diff_patch" else 0)
                self._menu_items["mode_stable"].setState_(1 if live_mode == "stable_prefix" else 0)
                self._menu_items["mode_sub"].setState_(1 if live_mode == "subtitle_only" else 0)
                self._menu_items["mode_off"].setState_(1 if live_mode == "off" else 0)
                self._menu_items["fillers"].setState_(1 if st.get("remove_fillers", True) else 0)
                self._menu_items["spacing"].setState_(1 if st.get("cjk_english_spacing", True) else 0)
                self._menu_items["voice_cmds"].setState_(1 if st.get("voice_commands", True) else 0)
                self._menu_items["ai_polish_auto"].setState_(1 if st.get("ai_polish_auto", False) else 0)
                self._menu_items["engine"].setState_(1 if st.get("asr_engine", "auto") != "cloud" else 0)
                self._menu_items["enter"].setState_(1 if st.get("auto_press_enter", False) else 0)
                self._menu_items["beeps"].setState_(1 if st.get("play_beeps", True) else 0)
                trusted = is_accessibility_trusted(prompt=False)
                self._menu_items["ax_perm"].setTitle_(
                    "✅ 1. 辅助功能权限已授权" if trusted else "⚠️ 1. 辅助功能未授权（点击授权）"
                )
                im_ok = is_input_monitoring_trusted()
                self._menu_items["im_perm"].setTitle_(
                    "✅ 2. 输入监控权限已授权" if im_ok else "⚠️ 2. 输入监控未授权（按 Fn 必开，点击授权）"
                )

                # Rebuild recent 15-item history submenu dynamically
                if self._history_submenu is not None:
                    self._history_submenu.removeAllItems()
                    history = st.get("history") or []
                    self._menu_items["history"].setTitle_(f"🕒 最近语音历史（{len(history)} 条）")
                    if not history:
                        empty_it = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_("（暂无历史记录）", None, "")
                        empty_it.setEnabled_(False)
                        self._history_submenu.addItem_(empty_it)
                    else:
                        for idx, txt in enumerate(history[:15]):
                            one_line = str(txt).replace("\n", "↵")
                            preview = one_line if len(one_line) <= 28 else one_line[:27] + "…"
                            it = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
                                f"{idx + 1}. {preview}", "onSelectHistoryItem:", ""
                            )
                            it.setTarget_(self)
                            it.setTag_(idx)
                            self._history_submenu.addItem_(it)

            def onToggleRecording_(self, sender: Any) -> None:
                cb = self._owner._callbacks.get("toggle_recording")
                if cb:
                    threading.Thread(target=cb, daemon=True).start()

            def onSelectLiveMode_(self, sender: Any) -> None:
                tag_map = {1: "diff_patch", 2: "stable_prefix", 3: "subtitle_only", 4: "off"}
                mode = tag_map.get(int(sender.tag()), "diff_patch")
                cb = self._owner._callbacks.get("set_live_mode")
                if cb:
                    cb(mode)

            def onSelectHistoryItem_(self, sender: Any) -> None:
                cb = self._owner._callbacks.get("copy_history_item")
                if cb:
                    cb(int(sender.tag()))

            def onAIPolishLast_(self, sender: Any) -> None:
                cb = self._owner._callbacks.get("ai_polish_last")
                if cb:
                    threading.Thread(target=cb, daemon=True).start()

            def onToggleFillers_(self, sender: Any) -> None:
                cb = self._owner._callbacks.get("toggle_fillers")
                if cb:
                    cb()

            def onToggleSpacing_(self, sender: Any) -> None:
                cb = self._owner._callbacks.get("toggle_spacing")
                if cb:
                    cb()

            def onToggleVoiceCommands_(self, sender: Any) -> None:
                cb = self._owner._callbacks.get("toggle_voice_commands")
                if cb:
                    cb()

            def onToggleAIPolishAuto_(self, sender: Any) -> None:
                cb = self._owner._callbacks.get("toggle_ai_polish_auto")
                if cb:
                    cb()

            def onCopyLast_(self, sender: Any) -> None:
                cb = self._owner._callbacks.get("copy_last")
                if cb:
                    cb()

            def onToggleEngine_(self, sender: Any) -> None:
                cb = self._owner._callbacks.get("toggle_engine")
                if cb:
                    cb()

            def onToggleEnter_(self, sender: Any) -> None:
                cb = self._owner._callbacks.get("toggle_enter")
                if cb:
                    cb()

            def onToggleBeeps_(self, sender: Any) -> None:
                cb = self._owner._callbacks.get("toggle_beeps")
                if cb:
                    cb()

            def onOpenLogs_(self, sender: Any) -> None:
                cb = self._owner._callbacks.get("open_logs")
                if cb:
                    cb()

            def onOpenAccessibility_(self, sender: Any) -> None:
                is_accessibility_trusted(prompt=True)
                open_accessibility_settings()

            def onOpenInputMonitoring_(self, sender: Any) -> None:
                request_input_monitoring()
                open_input_monitoring_settings()

            def onRevealPythonApp_(self, sender: Any) -> None:
                reveal_python_app_in_finder()

            def onRestartSelf_(self, sender: Any) -> None:
                cb = self._owner._callbacks.get("restart")
                if cb:
                    threading.Thread(target=cb, daemon=True).start()

            def onQuit_(self, sender: Any) -> None:
                cb = self._owner._callbacks.get("quit")
                if cb:
                    cb()

            def pollTimer_(self, timer: Any) -> None:
                from AppKit import NSEvent

                set_mainthread_modifier_flags(int(NSEvent.modifierFlags()))
                now = time.monotonic()
                try:
                    while True:
                        cmd, kw = self._owner._cmd_q.get_nowait()
                        if cmd == "quit":
                            if self._timer is not None:
                                self._timer.invalidate()
                            if self._panel is not None:
                                self._panel.orderOut_(None)
                            app_inst = NSApplication.sharedApplication()
                            app_inst.stop_(None)
                            # Post a wake-up event so app.run() returns cleanly to Python
                            from AppKit import NSEvent, NSEventTypeApplicationDefined
                            from Foundation import NSMakePoint

                            ev = NSEvent.otherEventWithType_location_modifierFlags_timestamp_windowNumber_context_subtype_data1_data2_(
                                NSEventTypeApplicationDefined, NSMakePoint(0, 0), 0, 0.0, 0, None, 0, 0, 0
                            )
                            app_inst.postEvent_atStart_(ev, True)
                            return
                        elif cmd == "tray_color":
                            color = str(kw.get("color", "#22c55e"))
                            if self._status_item is not None and self._status_item.button() is not None:
                                self._status_item.button().setImage_(_make_menubar_nsimage(color))
                        elif cmd == "recording" and self._panel is not None:
                            self._mode = "recording"
                            self._rec_started_at = float(kw.get("started_at", now))
                            self._levels = [0.12] * 14
                            self._rec_hint = str(kw.get("hint", "松开上屏"))
                            self._dot._color_hex = "#ef4444"
                            self._dot.setNeedsDisplay_(True)
                            self._status_lbl.setTextColor_(_rgba("#f8fafc", 1.0))
                            self._status_lbl.setStringValue_(f"聆听中 0.0s · {self._rec_hint}")
                            self._wave._levels = list(self._levels)
                            self._wave._color_hex = "#38bdf8"
                            self._wave.setNeedsDisplay_(True)
                            self._set_subtitle_text("", "")
                            self._show_panel()
                        elif cmd == "subtitle" and self._panel is not None:
                            if self._mode == "recording":
                                committed = str(kw.get("committed", ""))
                                live = str(kw.get("live", ""))
                                self._set_subtitle_text(committed, live)
                                self._show_panel()
                        elif cmd == "level":
                            lv = float(kw.get("level", 0.1))
                            self._levels = self._levels[1:] + [lv]
                        elif cmd == "transcribing" and self._panel is not None:
                            self._mode = "transcribing"
                            self._dot._color_hex = "#f59e0b"
                            self._dot.setNeedsDisplay_(True)
                            self._status_lbl.setTextColor_(_rgba("#fde68a", 1.0))
                            self._status_lbl.setStringValue_("⚡ SenseVoice 极速定稿中...")
                            self._levels = [0.25, 0.5, 0.75, 0.45, 0.25, 0.6, 0.8, 0.5, 0.3, 0.65, 0.4, 0.2, 0.5, 0.3]
                            self._wave._levels = list(self._levels)
                            self._wave._color_hex = "#f59e0b"
                            self._wave.setNeedsDisplay_(True)
                            self._show_panel()
                        elif cmd == "done" and self._panel is not None:
                            self._mode = "done"
                            txt = str(kw.get("text", ""))
                            self._dot._color_hex = "#22c55e"
                            self._dot.setNeedsDisplay_(True)
                            self._status_lbl.setTextColor_(_rgba("#86efac", 1.0))
                            if len(txt) > 16:
                                self._status_lbl.setStringValue_(f"✅ 已上屏（{len(txt)}字）")
                                self._set_subtitle_text(txt, "")
                            else:
                                self._set_subtitle_text("", "")
                                self._status_lbl.setStringValue_(f"✅ {txt}")
                            self._wave._levels = [0.22] * 14
                            self._wave._color_hex = "#22c55e"
                            self._wave.setNeedsDisplay_(True)
                            self._show_panel()
                            self._hide_at = now + 1.45
                        elif cmd == "info" and self._panel is not None:
                            self._mode = "info"
                            color = str(kw.get("color", "#94a3b8"))
                            self._set_subtitle_text("", "")
                            self._dot._color_hex = color
                            self._dot.setNeedsDisplay_(True)
                            self._status_lbl.setTextColor_(_rgba("#e2e8f0", 1.0))
                            self._status_lbl.setStringValue_(str(kw.get("text", "")))
                            self._wave._levels = [0.1] * 14
                            self._wave._color_hex = "#64748b"
                            self._wave.setNeedsDisplay_(True)
                            self._show_panel()
                            self._hide_at = now + (int(kw.get("duration_ms", 1800)) / 1000.0)
                        elif cmd == "hide":
                            self._hide_panel()
                except queue.Empty:
                    pass

                if self._hide_at is not None and now >= self._hide_at:
                    self._hide_panel()
                elif self._mode == "recording" and self._visible and self._panel is not None:
                    elapsed = max(0.0, now - self._rec_started_at)
                    self._status_lbl.setStringValue_(f"聆听中 {elapsed:.1f}s · {self._rec_hint}")
                    self._wave._levels = list(self._levels)
                    self._wave.setNeedsDisplay_(True)
                elif self._mode == "transcribing" and self._visible and self._panel is not None:
                    self._levels = self._levels[1:] + self._levels[:1]
                    self._wave._levels = list(self._levels)
                    self._wave.setNeedsDisplay_(True)

        app = NSApplication.sharedApplication()
        app.setActivationPolicy_(NSApplicationActivationPolicyAccessory)
        host = _CocoaHost.alloc().initWithOwner_(self)
        self._delegate = host
        host.setup_ui()
        app.run()
