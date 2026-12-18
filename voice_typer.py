from __future__ import annotations

import argparse
import array
import ctypes
from ctypes import wintypes
import io
import json
import logging
import math
import os
import queue
import re
import subprocess
import sys
import threading
import time
import wave
from pathlib import Path
from typing import Any

import httpx

SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_TYPER_CONFIG = SCRIPT_DIR / "config.json"
DEFAULT_LOCAL_MODEL_DIR = SCRIPT_DIR / "models" / "sense-voice-int8"
LOG_DIR = SCRIPT_DIR / "logs"

DEFAULT_SETTINGS: dict[str, Any] = {
    "asr_engine": "auto",  # "auto" (prefer local sherpa-onnx, fallback cloud) | "local" | "cloud"
    "local_model_dir": str(DEFAULT_LOCAL_MODEL_DIR),
    "local_num_threads": 4,
    "siliconflow_api_key": "",
    "asr_base_url": "https://api.siliconflow.cn/v1/audio/transcriptions",
    "asr_model": "FunAudioLLM/SenseVoiceSmall",
    "sample_rate": 16000,
    "channels": 1,
    "input_device": None,
    "hold_key": "caps_lock",
    "toggle_hotkey": "alt+` / ctrl+alt+space",
    "hold_delay_seconds": 0.20,
    "min_duration_seconds": 0.30,
    "max_duration_seconds": 180.0,
    "min_rms": 75.0,
    "auto_press_enter": False,
    "restore_clipboard": True,
    "play_beeps": True,
    "show_hud": True,
}

# Win32 constants
GWL_EXSTYLE = -20
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_TOPMOST = 0x00000008
WS_EX_NOACTIVATE = 0x08000000
SW_SHOWNOACTIVATE = 4
SW_HIDE = 0
HWND_TOPMOST = -1
SWP_NOMOVE = 0x0002
SWP_NOSIZE = 0x0001
SWP_NOACTIVATE = 0x0010
SWP_SHOWWINDOW = 0x0040

CF_UNICODETEXT = 13
GMEM_MOVEABLE = 0x0002

INPUT_KEYBOARD = 1
KEYEVENTF_KEYUP = 0x0002
VK_CONTROL = 0x11
VK_LCONTROL = 0xA2
VK_RCONTROL = 0xA3
VK_MENU = 0x12
VK_LMENU = 0xA4
VK_RMENU = 0xA5
VK_SHIFT = 0x10
VK_LSHIFT = 0xA0
VK_RSHIFT = 0xA1
VK_V = 0x56
VK_RETURN = 0x0D
VK_CAPITAL = 0x14
VK_SPACE = 0x20
VK_ESCAPE = 0x1B
VK_OEM_3 = 0xC0  # ` / ~ key below Esc


def setup_logging(log_path: Path) -> logging.Logger:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("voice_typer")
    logger.setLevel(logging.INFO)
    logger.handlers.clear()
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
    fh = logging.FileHandler(log_path, encoding="utf-8")
    fh.setFormatter(fmt)
    logger.addHandler(fh)
    if sys.stdout is not None:
        sh = logging.StreamHandler(sys.stdout)
        sh.setFormatter(fmt)
        logger.addHandler(sh)
    return logger


def load_config(typer_cfg_path: Path = DEFAULT_TYPER_CONFIG) -> dict[str, Any]:
    cfg = dict(DEFAULT_SETTINGS)
    if typer_cfg_path.exists():
        try:
            user_cfg = json.loads(typer_cfg_path.read_text(encoding="utf-8"))
            if isinstance(user_cfg, dict):
                for k, v in user_cfg.items():
                    if k == "siliconflow_api_key" and not v:
                        continue
                    cfg[k] = v
        except Exception:
            pass
    env_key = os.getenv("SILICONFLOW_API_KEY", "").strip()
    if env_key and not cfg.get("siliconflow_api_key"):
        cfg["siliconflow_api_key"] = env_key
    return cfg


def save_user_prefs(cfg: dict[str, Any], typer_cfg_path: Path = DEFAULT_TYPER_CONFIG) -> None:
    """Save non-secret user preferences to config.json."""
    to_save = {
        k: v for k, v in cfg.items()
        if k != "siliconflow_api_key" and k in DEFAULT_SETTINGS
    }
    typer_cfg_path.parent.mkdir(parents=True, exist_ok=True)
    typer_cfg_path.write_text(json.dumps(to_save, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def compute_pcm16_rms(pcm_bytes: bytes) -> float:
    """Compute RMS amplitude of 16-bit signed little-endian PCM bytes using stdlib array."""
    if len(pcm_bytes) < 2:
        return 0.0
    usable = len(pcm_bytes) - (len(pcm_bytes) % 2)
    samples = array.array("h")
    samples.frombytes(pcm_bytes[:usable])
    if sys.byteorder != "little":
        samples.byteswap()
    if not samples:
        return 0.0
    sq_sum = sum(s * s for s in samples)
    return math.sqrt(sq_sum / len(samples))


def pcm_to_wav_bytes(pcm_bytes: bytes, sample_rate: int = 16000, channels: int = 1) -> bytes:
    """Wrap raw int16 PCM audio into an in-memory WAV buffer (zero temp files)."""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm_bytes)
    return buf.getvalue()


def pcm16_to_float32_samples(pcm_bytes: bytes) -> Any:
    """Convert raw int16 little-endian PCM bytes to float32 numpy array in [-1.0, 1.0]."""
    import numpy as np

    usable = len(pcm_bytes) - (len(pcm_bytes) % 2)
    if usable <= 0:
        return np.zeros(0, dtype=np.float32)
    return np.frombuffer(pcm_bytes[:usable], dtype="<i2").astype(np.float32) / 32768.0


class LocalSenseVoiceEngine:
    """
    Ultra-fast local offline SenseVoiceSmall ONNX engine via sherpa-onnx (~0.1-0.25s per utterance on CPU).
    Warm-loads once into RAM so every subsequent voice input has ZERO network latency & ZERO cloud queue!
    """

    def __init__(self, model_dir: Path, *, num_threads: int = 4) -> None:
        self.model_dir = Path(model_dir)
        self.num_threads = max(1, int(num_threads))
        self._recognizer: Any = None
        self._lock = threading.Lock()
        self.load_error: str | None = None

    def model_files(self) -> tuple[Path, Path]:
        model_path = self.model_dir / "model.int8.onnx"
        if not model_path.exists():
            alt = self.model_dir / "model.onnx"
            if alt.exists():
                model_path = alt
        tokens_path = self.model_dir / "tokens.txt"
        return model_path, tokens_path

    def is_available(self) -> bool:
        model_path, tokens_path = self.model_files()
        return model_path.exists() and model_path.stat().st_size > 1_000_000 and tokens_path.exists()

    def ensure_loaded(self) -> bool:
        if self._recognizer is not None:
            return True
        if not self.is_available():
            return False
        with self._lock:
            if self._recognizer is not None:
                return True
            try:
                import sherpa_onnx

                model_path, tokens_path = self.model_files()
                self._recognizer = sherpa_onnx.OfflineRecognizer.from_sense_voice(
                    model=str(model_path),
                    tokens=str(tokens_path),
                    num_threads=self.num_threads,
                    use_itn=True,
                    language="auto",
                    provider="cpu",
                )
                self.load_error = None
                return True
            except Exception as exc:
                self.load_error = str(exc)
                return False

    def transcribe_pcm16(self, pcm_bytes: bytes, sample_rate: int = 16000) -> str:
        if not self.ensure_loaded():
            raise RuntimeError(f"本地 SenseVoice 模型未就绪: {self.load_error or '缺少模型文件'}")
        samples = pcm16_to_float32_samples(pcm_bytes)
        if len(samples) == 0:
            return ""
        stream = self._recognizer.create_stream()
        stream.accept_waveform(sample_rate, samples)
        self._recognizer.decode_stream(stream)
        return clean_transcript(str(stream.result.text or ""))


_SENSEVOICE_TAG_RE = re.compile(r"<\|[^|>]+?\|>")
_MULTISPACE_RE = re.compile(r"[ \t]{2,}")


def clean_transcript(text: str) -> str:
    """Strip SenseVoice special tokens (<|zh|>, <|NEUTRAL|>, etc.) and tidy whitespace."""
    if not text:
        return ""
    cleaned = _SENSEVOICE_TAG_RE.sub("", text)
    cleaned = _MULTISPACE_RE.sub(" ", cleaned).strip()
    return cleaned


def transcribe_wav_siliconflow(
    wav_bytes: bytes,
    api_key: str,
    *,
    model: str = "FunAudioLLM/SenseVoiceSmall",
    base_url: str = "https://api.siliconflow.cn/v1/audio/transcriptions",
    retries: int = 3,
) -> str:
    """Send in-memory WAV to SiliconFlow SenseVoiceSmall with direct domestic HTTPS (proxy-safe)."""
    if not api_key:
        raise RuntimeError("未配置 siliconflow_api_key，请检查 sync_client/config.json")
    last_exc: Exception | None = None
    for attempt in range(1, retries + 1):
        try:
            with httpx.Client(
                timeout=httpx.Timeout(30.0, connect=8.0),
                trust_env=False,
                http2=False,
            ) as client:
                resp = client.post(
                    base_url,
                    headers={
                        "Authorization": f"Bearer {api_key}",
                        "Connection": "close",
                    },
                    data={"model": model},
                    files={"file": ("voice.wav", wav_bytes, "audio/wav")},
                )
            if resp.status_code >= 500 or resp.status_code == 429:
                raise RuntimeError(f"SiliconFlow HTTP {resp.status_code}: {resp.text[:160]}")
            resp.raise_for_status()
            data = resp.json()
            return clean_transcript(str(data.get("text") or ""))
        except Exception as exc:
            last_exc = exc
            if attempt < retries:
                time.sleep(0.35 * attempt)
    raise RuntimeError(f"语音识别失败: {last_exc}")


# ---------------- Win32 Clipboard & SendInput Helpers ----------------

if sys.platform == "win32":
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32

    user32.OpenClipboard.argtypes = [wintypes.HWND]
    user32.OpenClipboard.restype = wintypes.BOOL
    user32.CloseClipboard.argtypes = []
    user32.CloseClipboard.restype = wintypes.BOOL
    user32.EmptyClipboard.argtypes = []
    user32.EmptyClipboard.restype = wintypes.BOOL
    user32.IsClipboardFormatAvailable.argtypes = [wintypes.UINT]
    user32.IsClipboardFormatAvailable.restype = wintypes.BOOL
    user32.GetClipboardData.argtypes = [wintypes.UINT]
    user32.GetClipboardData.restype = wintypes.HANDLE
    user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
    user32.SetClipboardData.restype = wintypes.HANDLE

    kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
    kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalUnlock.restype = wintypes.BOOL
    kernel32.GlobalFree.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalFree.restype = wintypes.HGLOBAL

    ULONG_PTR = ctypes.c_uint64 if ctypes.sizeof(ctypes.c_void_p) == 8 else ctypes.c_uint32

    class KEYBDINPUT(ctypes.Structure):
        _fields_ = [
            ("wVk", wintypes.WORD),
            ("wScan", wintypes.WORD),
            ("dwFlags", wintypes.DWORD),
            ("time", wintypes.DWORD),
            ("dwExtraInfo", ULONG_PTR),
        ]

    class MOUSEINPUT(ctypes.Structure):
        _fields_ = [
            ("dx", wintypes.LONG),
            ("dy", wintypes.LONG),
            ("mouseData", wintypes.DWORD),
            ("dwFlags", wintypes.DWORD),
            ("time", wintypes.DWORD),
            ("dwExtraInfo", ULONG_PTR),
        ]

    class HARDWAREINPUT(ctypes.Structure):
        _fields_ = [
            ("uMsg", wintypes.DWORD),
            ("wParamL", wintypes.WORD),
            ("wParamH", wintypes.WORD),
        ]

    class _INPUT_UNION(ctypes.Union):
        _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT), ("hi", HARDWAREINPUT)]

    class INPUT(ctypes.Structure):
        _fields_ = [("type", wintypes.DWORD), ("union", _INPUT_UNION)]

    user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int]
    user32.SendInput.restype = wintypes.UINT
    user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
    user32.GetAsyncKeyState.restype = ctypes.c_short
    user32.GetKeyState.argtypes = [ctypes.c_int]
    user32.GetKeyState.restype = ctypes.c_short


def is_process_admin() -> bool:
    if sys.platform != "win32":
        return False
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def is_vk_down(vk: int) -> bool:
    if sys.platform != "win32":
        return False
    return bool(user32.GetAsyncKeyState(vk) & 0x8000)


def get_clipboard_text() -> str | None:
    if sys.platform != "win32":
        return None
    for _ in range(5):
        if user32.OpenClipboard(None):
            try:
                if not user32.IsClipboardFormatAvailable(CF_UNICODETEXT):
                    return None
                handle = user32.GetClipboardData(CF_UNICODETEXT)
                if not handle:
                    return None
                ptr = kernel32.GlobalLock(handle)
                if not ptr:
                    return None
                try:
                    return ctypes.wstring_at(ptr)
                finally:
                    kernel32.GlobalUnlock(handle)
            finally:
                user32.CloseClipboard()
        time.sleep(0.02)
    return None


def set_clipboard_text(text: str) -> bool:
    if sys.platform != "win32":
        return False
    encoded = (text + "\x00").encode("utf-16-le")
    for _ in range(6):
        if user32.OpenClipboard(None):
            try:
                user32.EmptyClipboard()
                hmem = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(encoded))
                if not hmem:
                    return False
                ptr = kernel32.GlobalLock(hmem)
                if not ptr:
                    kernel32.GlobalFree(hmem)
                    return False
                ctypes.memmove(ptr, encoded, len(encoded))
                kernel32.GlobalUnlock(hmem)
                if not user32.SetClipboardData(CF_UNICODETEXT, hmem):
                    kernel32.GlobalFree(hmem)
                    return False
                return True
            finally:
                user32.CloseClipboard()
        time.sleep(0.025)
    return False


def _send_vk_sequence(events: list[tuple[int, int]]) -> int:
    if sys.platform != "win32":
        return 0
    arr = (INPUT * len(events))()
    for i, (vk, flags) in enumerate(events):
        arr[i].type = INPUT_KEYBOARD
        arr[i].union.ki = KEYBDINPUT(wVk=vk, wScan=0, dwFlags=flags, time=0, dwExtraInfo=0)
    return int(user32.SendInput(len(events), arr, ctypes.sizeof(INPUT)))


def wait_modifiers_released(timeout: float = 0.6) -> None:
    """Wait briefly until user physically releases Ctrl/Alt/Shift before synthetic Ctrl+V."""
    if sys.platform != "win32":
        return
    vks = (VK_CONTROL, VK_LCONTROL, VK_RCONTROL, VK_MENU, VK_LMENU, VK_RMENU, VK_SHIFT, VK_LSHIFT, VK_RSHIFT)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not any(user32.GetAsyncKeyState(vk) & 0x8000 for vk in vks):
            break
        time.sleep(0.015)


def paste_text_to_active_window(text: str, *, auto_press_enter: bool = False, restore_clipboard: bool = True) -> bool:
    """Paste UTF-8 text cleanly at the current cursor in any Windows app via clipboard + Ctrl+V."""
    if not text or sys.platform != "win32":
        return False
    wait_modifiers_released(0.55)
    previous = get_clipboard_text() if restore_clipboard else None
    if not set_clipboard_text(text):
        return False
    time.sleep(0.02)
    sent = _send_vk_sequence([
        (VK_CONTROL, 0),
        (VK_V, 0),
        (VK_V, KEYEVENTF_KEYUP),
        (VK_CONTROL, KEYEVENTF_KEYUP),
    ])
    if sent == 0:
        return False
    if auto_press_enter:
        time.sleep(0.06)
        _send_vk_sequence([
            (VK_RETURN, 0),
            (VK_RETURN, KEYEVENTF_KEYUP),
        ])
    if restore_clipboard and previous is not None and previous != text:
        def _restore() -> None:
            time.sleep(0.45)
            # Only restore if user hasn't copied something else in the meantime
            if get_clipboard_text() == text:
                set_clipboard_text(previous)
        threading.Thread(target=_restore, daemon=True).start()
    return True


def get_caps_lock_on() -> bool:
    if sys.platform != "win32":
        return False
    return bool(user32.GetKeyState(VK_CAPITAL) & 0x0001)


def restore_caps_lock_state(target_on: bool) -> None:
    """Restore CapsLock LED state after using CapsLock hold-to-talk so user never stays stuck in UPPERCASE."""
    if sys.platform != "win32":
        return
    if get_caps_lock_on() != target_on:
        _send_vk_sequence([
            (VK_CAPITAL, 0),
            (VK_CAPITAL, KEYEVENTF_KEYUP),
        ])


def play_beep_async(freq: int, duration_ms: int, enabled: bool) -> None:
    if not enabled or sys.platform != "win32":
        return
    def _run() -> None:
        try:
            import winsound
            winsound.Beep(freq, duration_ms)
        except Exception:
            pass
    threading.Thread(target=_run, daemon=True).start()


# ---------------- Hold-Key State Machine (Testable Pure Logic) ----------------

class HotkeyStateMachine:
    """
    Clean state machine designed for laptops WITH OR WITHOUT Right Ctrl:
      1. Hold CapsLock (>= 0.25s) -> speak -> release to transcribe (short tap CapsLock still toggles case!)
      2. Press Alt + ` (~) OR Ctrl + Alt + Space -> hands-free toggle start / stop
      3. Press Esc while recording -> cancel
    """

    def __init__(self, hold_key_name: str = "caps_lock", hold_delay: float = 0.25) -> None:
        self.hold_key_name = hold_key_name
        self.hold_delay = hold_delay
        self.pressed: set[str] = set()
        self.hold_armed: bool = False
        self.hold_armed_at: float = 0.0
        self.recording_mode: str | None = None  # "hold" | "toggle" | None
        self._toggle_latched: bool = False

    def on_key_down(self, key_name: str, now: float) -> str | None:
        """Returns action: 'cancel' | 'toggle' | None."""
        is_new = key_name not in self.pressed
        self.pressed.add(key_name)

        if key_name == "esc" and self.recording_mode is not None:
            self.hold_armed = False
            self.recording_mode = None
            return "cancel"

        # Any other key pressed while hold key is armed cancels hold-to-talk (allows normal shortcuts!)
        if self.hold_armed and key_name != self.hold_key_name:
            self.hold_armed = False

        # Toggle hotkeys: Alt + ` (~) OR Ctrl + Alt + Space
        has_ctrl = "ctrl_l" in self.pressed or "ctrl_r" in self.pressed
        has_alt = "alt_l" in self.pressed or "alt_r" in self.pressed or "alt_gr" in self.pressed
        is_alt_tilde = key_name == "tilde" and has_alt and not has_ctrl
        is_ctrl_alt_space = key_name == "space" and has_ctrl and has_alt
        if is_alt_tilde or is_ctrl_alt_space:
            if not self._toggle_latched:
                self._toggle_latched = True
                self.hold_armed = False
                return "toggle"
            return None

        # Arm hold-to-talk only when hold_key is pressed completely alone while idle
        if (
            is_new
            and key_name == self.hold_key_name
            and self.recording_mode is None
            and len(self.pressed) == 1
        ):
            self.hold_armed = True
            self.hold_armed_at = now
        return None

    def check_hold_ready(self, now: float) -> bool:
        """Call periodically; returns True once when hold key has been held cleanly past hold_delay."""
        if (
            self.hold_armed
            and self.recording_mode is None
            and self.hold_key_name in self.pressed
            and (now - self.hold_armed_at) >= self.hold_delay
        ):
            self.hold_armed = False
            self.recording_mode = "hold"
            return True
        return False

    def on_key_up(self, key_name: str) -> str | None:
        """Returns action: 'stop_hold' | None."""
        self.pressed.discard(key_name)
        if key_name in ("space", "tilde"):
            self._toggle_latched = False
        if key_name == self.hold_key_name:
            self.hold_armed = False
            if self.recording_mode == "hold":
                self.recording_mode = None
                return "stop_hold"
        return None


# ---------------- Non-Focus-Stealing Floating Capsule HUD ----------------

class NonActivatingHUD:
    """
    Sleek bottom-center floating voice capsule using WS_EX_NOACTIVATE so popping up
    NEVER steals cursor focus from DingTalk / WeChat / IDE / Chrome!
    Must run on the main thread (Tkinter requirement).
    """

    def __init__(self, enabled: bool = True) -> None:
        self.enabled = enabled
        self._cmd_q: queue.Queue[tuple[str, dict[str, Any]]] = queue.Queue()
        self._root: Any = None
        self._hwnd: int = 0
        self._visible: bool = False
        self._hide_after_id: Any = None
        self._levels: list[float] = [0.08] * 12
        self._mode: str = "idle"
        self._rec_started_at: float = 0.0

    def post(self, cmd: str, **kwargs: Any) -> None:
        if self.enabled:
            self._cmd_q.put((cmd, kwargs))

    def run_mainloop(self) -> None:
        if not self.enabled:
            while True:
                cmd, _ = self._cmd_q.get()
                if cmd == "quit":
                    return
        import tkinter as tk

        root = tk.Tk()
        self._root = root
        root.overrideredirect(True)
        root.attributes("-topmost", True)
        try:
            root.attributes("-alpha", 0.94)
        except Exception:
            pass
        root.configure(bg="#1e293b")

        w, h = 340, 48
        sw = root.winfo_screenwidth()
        sh = root.winfo_screenheight()
        x = (sw - w) // 2
        y = sh - h - 72
        root.geometry(f"{w}x{h}+{x}+{y}")

        inner = tk.Frame(root, bg="#0f172a")
        inner.place(x=1, y=1, width=w - 2, height=h - 2)

        self._dot = tk.Canvas(inner, width=14, height=14, bg="#0f172a", highlightthickness=0)
        self._dot.place(x=14, y=16)
        self._dot_oval = self._dot.create_oval(2, 2, 12, 12, fill="#ef4444", outline="")

        self._label = tk.Label(
            inner,
            text="准备就绪",
            bg="#0f172a",
            fg="#f8fafc",
            font=("Microsoft YaHei UI", 10, "bold"),
            anchor="w",
        )
        self._label.place(x=34, y=11, width=215, height=24)

        self._wave = tk.Canvas(inner, width=74, height=26, bg="#0f172a", highlightthickness=0)
        self._wave.place(x=254, y=10)
        self._bars = []
        for i in range(12):
            bx = i * 6 + 2
            rect = self._wave.create_rectangle(bx, 11, bx + 3, 15, fill="#38bdf8", outline="")
            self._bars.append(rect)

        root.update_idletasks()
        if sys.platform == "win32":
            hwnd = user32.GetParent(root.winfo_id()) or root.winfo_id()
            self._hwnd = int(hwnd)
            ex = user32.GetWindowLongW(self._hwnd, GWL_EXSTYLE)
            user32.SetWindowLongW(
                self._hwnd,
                GWL_EXSTYLE,
                ex | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW | WS_EX_TOPMOST,
            )
            user32.ShowWindow(self._hwnd, SW_HIDE)
        else:
            root.withdraw()

        self._poll()
        root.mainloop()

    def _show_no_activate(self) -> None:
        if self._hide_after_id is not None:
            try:
                self._root.after_cancel(self._hide_after_id)
            except Exception:
                pass
            self._hide_after_id = None
        if not self._visible:
            if sys.platform == "win32" and self._hwnd:
                user32.SetWindowPos(
                    self._hwnd,
                    HWND_TOPMOST,
                    0, 0, 0, 0,
                    SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_SHOWWINDOW,
                )
                user32.ShowWindow(self._hwnd, SW_SHOWNOACTIVATE)
            else:
                self._root.deiconify()
            self._visible = True

    def _hide_now(self) -> None:
        self._hide_after_id = None
        if self._visible:
            if sys.platform == "win32" and self._hwnd:
                user32.ShowWindow(self._hwnd, SW_HIDE)
            else:
                self._root.withdraw()
            self._visible = False
        self._mode = "idle"

    def _schedule_hide(self, delay_ms: int) -> None:
        if self._hide_after_id is not None:
            try:
                self._root.after_cancel(self._hide_after_id)
            except Exception:
                pass
        self._hide_after_id = self._root.after(delay_ms, self._hide_now)

    def _draw_bars(self, color: str) -> None:
        for idx, bar in enumerate(self._bars):
            lv = max(0.08, min(1.0, self._levels[idx]))
            half_h = max(2, int(lv * 12))
            bx = idx * 6 + 2
            self._wave.coords(bar, bx, 13 - half_h, bx + 3, 13 + half_h)
            self._wave.itemconfig(bar, fill=color)

    def _poll(self) -> None:
        try:
            while True:
                cmd, kw = self._cmd_q.get_nowait()
                if cmd == "quit":
                    self._root.destroy()
                    return
                elif cmd == "recording":
                    self._mode = "recording"
                    self._rec_started_at = kw.get("started_at", time.monotonic())
                    self._levels = [0.12] * 12
                    self._dot.itemconfig(self._dot_oval, fill="#ef4444")
                    mode_hint = "松开上屏" if kw.get("mode") == "hold" else "再按停 · Esc取消"
                    self._rec_hint = mode_hint
                    self._label.config(text=f"聆听中 0.0s · {mode_hint}", fg="#f8fafc")
                    self._draw_bars("#38bdf8")
                    self._show_no_activate()
                elif cmd == "level":
                    lv = float(kw.get("level", 0.1))
                    self._levels = self._levels[1:] + [lv]
                elif cmd == "transcribing":
                    self._mode = "transcribing"
                    self._dot.itemconfig(self._dot_oval, fill="#f59e0b")
                    self._label.config(text="⚡ SenseVoice 极速识别中...", fg="#fde68a")
                    self._levels = [0.25, 0.5, 0.75, 0.45, 0.25, 0.6, 0.8, 0.5, 0.3, 0.65, 0.4, 0.2]
                    self._draw_bars("#f59e0b")
                    self._show_no_activate()
                elif cmd == "done":
                    self._mode = "done"
                    txt = str(kw.get("text", ""))
                    preview = txt if len(txt) <= 13 else txt[:12] + "…"
                    self._dot.itemconfig(self._dot_oval, fill="#22c55e")
                    self._label.config(text=f"✅ {preview}", fg="#86efac")
                    self._levels = [0.2] * 12
                    self._draw_bars("#22c55e")
                    self._show_no_activate()
                    self._schedule_hide(1500)
                elif cmd == "info":
                    self._mode = "info"
                    self._dot.itemconfig(self._dot_oval, fill=kw.get("color", "#94a3b8"))
                    self._label.config(text=str(kw.get("text", "")), fg="#e2e8f0")
                    self._levels = [0.1] * 12
                    self._draw_bars("#64748b")
                    self._show_no_activate()
                    self._schedule_hide(int(kw.get("duration_ms", 1800)))
                elif cmd == "hide":
                    self._hide_now()
        except queue.Empty:
            pass

        if self._mode == "recording" and self._visible:
            elapsed = max(0.0, time.monotonic() - self._rec_started_at)
            hint = getattr(self, "_rec_hint", "松开上屏")
            self._label.config(text=f"聆听中 {elapsed:.1f}s · {hint}")
            self._draw_bars("#38bdf8")
        elif self._mode == "transcribing" and self._visible:
            # Gentle shimmer animation while waiting for ASR
            self._levels = self._levels[1:] + self._levels[:1]
            self._draw_bars("#f59e0b")

        self._root.after(45, self._poll)


# ---------------- Main Voice Typer Controller ----------------

def _normalize_pynput_key(key: Any) -> str | None:
    from pynput import keyboard

    special = {
        keyboard.Key.ctrl_l: "ctrl_l",
        keyboard.Key.ctrl_r: "ctrl_r",
        keyboard.Key.ctrl: "ctrl_l",
        keyboard.Key.alt_l: "alt_l",
        keyboard.Key.alt_r: "alt_r",
        keyboard.Key.alt_gr: "alt_gr",
        keyboard.Key.alt: "alt_l",
        keyboard.Key.shift: "shift_l",
        keyboard.Key.shift_l: "shift_l",
        keyboard.Key.shift_r: "shift_r",
        keyboard.Key.space: "space",
        keyboard.Key.esc: "esc",
        keyboard.Key.caps_lock: "caps_lock",
    }
    if key in special:
        return special[key]
    vk = getattr(key, "vk", None)
    if vk == 32:
        return "space"
    if vk == 192:  # VK_OEM_3 (` / ~)
        return "tilde"
    if vk == 20:
        return "caps_lock"
    ch = getattr(key, "char", None)
    if ch in ("`", "~"):
        return "tilde"
    if ch:
        return f"char:{ch.lower()}"
    if vk is not None:
        return f"vk:{vk}"
    return str(key)


def _make_tray_icon_image(color_hex: str) -> Any:
    from PIL import Image, ImageDraw

    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    # Dark badge circle
    draw.ellipse((4, 4, 60, 60), fill=(15, 23, 42, 255), outline=color_hex, width=4)
    # Minimalist microphone glyph
    draw.rounded_rectangle((24, 15, 40, 38), radius=8, fill=color_hex)
    draw.arc((18, 24, 46, 46), start=0, end=180, fill=color_hex, width=4)
    draw.line((32, 46, 32, 53), fill=color_hex, width=4)
    draw.line((24, 53, 40, 53), fill=color_hex, width=4)
    return img


class VoiceTyperApp:
    def __init__(self, cfg: dict[str, Any], logger: logging.Logger) -> None:
        self.cfg = cfg
        self.logger = logger
        self.hud = NonActivatingHUD(enabled=bool(cfg.get("show_hud", True)))
        self.sm = HotkeyStateMachine(
            hold_key_name=str(cfg.get("hold_key", "caps_lock")),
            hold_delay=float(cfg.get("hold_delay_seconds", 0.25)),
        )
        self._lock = threading.Lock()
        self._stream: Any = None
        self._chunks: list[bytes] = []
        self._rec_started_at: float = 0.0
        self._is_recording: bool = False
        self._is_transcribing: bool = False
        self._stop_event = threading.Event()
        self._last_text: str = ""
        self._tray: Any = None
        self._kbd_listener: Any = None
        self._caps_lock_before_hold: bool | None = None
        self._ignore_caps_synthetic_until: float = 0.0
        self._local_engine = LocalSenseVoiceEngine(
            Path(str(cfg.get("local_model_dir") or DEFAULT_LOCAL_MODEL_DIR)),
            num_threads=int(cfg.get("local_num_threads", 4)),
        )

    def _set_tray_color(self, color: str) -> None:
        if self._tray is not None:
            try:
                self._tray.icon = _make_tray_icon_image(color)
            except Exception:
                pass

    def start_recording(self, mode: str) -> None:
        import sounddevice as sd

        with self._lock:
            if self._is_recording or self._is_transcribing:
                return
            self._chunks = []
            sr = int(self.cfg.get("sample_rate", 16000))
            ch = int(self.cfg.get("channels", 1))
            dev = self.cfg.get("input_device", None)

            def _audio_cb(indata: bytes, frames: int, time_info: Any, status: Any) -> None:
                raw = bytes(indata)
                self._chunks.append(raw)
                rms = compute_pcm16_rms(raw)
                norm = min(1.0, math.log1p(rms / 120.0) / 3.8)
                self.hud.post("level", level=max(0.1, norm))

            try:
                self._stream = sd.RawInputStream(
                    samplerate=sr,
                    channels=ch,
                    dtype="int16",
                    blocksize=int(sr * 0.05),
                    device=dev,
                    callback=_audio_cb,
                )
                self._stream.start()
            except Exception as exc:
                self.logger.error("打开麦克风失败: %s", exc)
                self.sm.recording_mode = None
                self.hud.post("info", text=f"麦克风启动失败: {exc}"[:28], color="#ef4444", duration_ms=2500)
                return

            self._is_recording = True
            self._rec_started_at = time.monotonic()
            self.logger.info("开始语音录入 (mode=%s)", mode)
            self._set_tray_color("#ef4444")
            play_beep_async(680, 40, bool(self.cfg.get("play_beeps", True)))
            self.hud.post("recording", mode=mode, started_at=self._rec_started_at)

    def cancel_recording(self) -> None:
        with self._lock:
            if not self._is_recording:
                return
            self._close_stream_locked()
            self._chunks = []
            self._is_recording = False
            self.sm.recording_mode = None
        self.logger.info("已取消本次语音录入")
        self._set_tray_color("#22c55e")
        play_beep_async(380, 50, bool(self.cfg.get("play_beeps", True)))
        self.hud.post("info", text="已取消本次录音", color="#94a3b8", duration_ms=1000)

    def stop_and_transcribe(self) -> None:
        with self._lock:
            if not self._is_recording:
                return
            self._close_stream_locked()
            pcm = b"".join(self._chunks)
            self._chunks = []
            elapsed = time.monotonic() - self._rec_started_at
            self._is_recording = False
            self._is_transcribing = True
            self.sm.recording_mode = None

        play_beep_async(520, 40, bool(self.cfg.get("play_beeps", True)))
        threading.Thread(target=self._process_audio_worker, args=(pcm, elapsed), daemon=True).start()

    def _close_stream_locked(self) -> None:
        if self._stream is not None:
            try:
                self._stream.stop()
                self._stream.close()
            except Exception:
                pass
            self._stream = None

    def _process_audio_worker(self, pcm: bytes, elapsed: float) -> None:
        try:
            min_dur = float(self.cfg.get("min_duration_seconds", 0.35))
            min_rms = float(self.cfg.get("min_rms", 110.0))
            if elapsed < min_dur or not pcm:
                self.logger.info("录音过短 (%.2fs)，忽略", elapsed)
                self.hud.post("hide")
                return
            rms = compute_pcm16_rms(pcm)
            if rms < min_rms:
                self.logger.info("静音/音量过低 (rms=%.1f < %.1f)，跳过识别", rms, min_rms)
                self.hud.post("info", text="未检测到清晰人声", color="#94a3b8", duration_ms=1300)
                return

            self._set_tray_color("#f59e0b")
            self.hud.post("transcribing")
            sr = int(self.cfg.get("sample_rate", 16000))
            ch = int(self.cfg.get("channels", 1))
            engine_pref = str(self.cfg.get("asr_engine", "auto")).lower()

            t0 = time.monotonic()
            used_engine = "cloud"
            if engine_pref in ("auto", "local") and self._local_engine.is_available():
                try:
                    text = self._local_engine.transcribe_pcm16(pcm, sample_rate=sr)
                    used_engine = "local"
                except Exception as exc:
                    if engine_pref == "local":
                        raise
                    self.logger.warning("本地识别失败，自动降级云端 SiliconFlow: %s", exc)
                    wav_bytes = pcm_to_wav_bytes(pcm, sample_rate=sr, channels=ch)
                    text = transcribe_wav_siliconflow(
                        wav_bytes,
                        str(self.cfg.get("siliconflow_api_key", "")),
                        model=str(self.cfg.get("asr_model", "FunAudioLLM/SenseVoiceSmall")),
                        base_url=str(self.cfg.get("asr_base_url", DEFAULT_SETTINGS["asr_base_url"])),
                    )
            else:
                wav_bytes = pcm_to_wav_bytes(pcm, sample_rate=sr, channels=ch)
                text = transcribe_wav_siliconflow(
                    wav_bytes,
                    str(self.cfg.get("siliconflow_api_key", "")),
                    model=str(self.cfg.get("asr_model", "FunAudioLLM/SenseVoiceSmall")),
                    base_url=str(self.cfg.get("asr_base_url", DEFAULT_SETTINGS["asr_base_url"])),
                )
            dt = time.monotonic() - t0
            if not text:
                self.logger.info("SenseVoice (%s) 返回空文本 (%.2fs)", used_engine, dt)
                self.hud.post("info", text="未识别出有效文字", color="#94a3b8", duration_ms=1400)
                return

            self._last_text = text
            ok = paste_text_to_active_window(
                text,
                auto_press_enter=bool(self.cfg.get("auto_press_enter", False)),
                restore_clipboard=bool(self.cfg.get("restore_clipboard", True)),
            )
            self.logger.info(
                "识别上屏成功 [%s] (音频 %.1fs / 识别 %.2fs / %d 字): %s",
                used_engine,
                elapsed,
                dt,
                len(text),
                text[:60],
            )
            play_beep_async(880, 35, bool(self.cfg.get("play_beeps", True)))
            if ok:
                self.hud.post("done", text=text)
            else:
                set_clipboard_text(text)
                self.hud.post("info", text="已复制到剪贴板，请 Ctrl+V", color="#38bdf8", duration_ms=2000)
        except Exception as exc:
            self.logger.exception("语音识别上屏异常: %s", exc)
            self.hud.post("info", text=f"识别失败: {exc}"[:28], color="#ef4444", duration_ms=2500)
        finally:
            with self._lock:
                self._is_transcribing = False
            self._set_tray_color("#22c55e")

    def toggle_recording(self) -> None:
        if self._is_recording:
            self.stop_and_transcribe()
        else:
            self.sm.recording_mode = "toggle"
            self.start_recording("toggle")

    def _hotkey_watchdog(self) -> None:
        """
        Native Win32 GetAsyncKeyState poller (30Hz) + max-duration watchdog.
        Zero fragile WH_KEYBOARD_LL hook timeouts, works seamlessly across elevated Admin & normal windows!
        """
        max_dur = float(self.cfg.get("max_duration_seconds", 180.0))
        prev_down: dict[str, bool] = {}
        tracked_vks: list[tuple[str, int]] = [
            ("caps_lock", VK_CAPITAL),
            ("ctrl_l", VK_LCONTROL),
            ("ctrl_r", VK_RCONTROL),
            ("alt_l", VK_LMENU),
            ("alt_r", VK_RMENU),
            ("space", VK_SPACE),
            ("tilde", VK_OEM_3),
            ("esc", VK_ESCAPE),
        ]
        while not self._stop_event.is_set():
            now = time.monotonic()
            if sys.platform == "win32":
                for kname, vk in tracked_vks:
                    down = is_vk_down(vk)
                    was_down = prev_down.get(kname, False)
                    if down != was_down:
                        prev_down[kname] = down
                        if kname == "caps_lock" and now < self._ignore_caps_synthetic_until:
                            continue
                        if down:
                            if kname == "caps_lock" and self.sm.hold_key_name == "caps_lock":
                                # Windows flips CapsLock on physical keydown; original state is inverse
                                self._caps_lock_before_hold = not get_caps_lock_on()
                            action = self.sm.on_key_down(kname, now)
                            if action == "cancel":
                                self._maybe_restore_caps_lock()
                                self.cancel_recording()
                            elif action == "toggle":
                                self.toggle_recording()
                        else:
                            action = self.sm.on_key_up(kname)
                            if action == "stop_hold":
                                self._maybe_restore_caps_lock()
                                self.stop_and_transcribe()
                            elif kname == "caps_lock":
                                self._caps_lock_before_hold = None

            if self.sm.check_hold_ready(now):
                self.start_recording("hold")
            if self._is_recording and (now - self._rec_started_at) >= max_dur:
                self.logger.warning("达到单次最长录音 %.0fs，自动结束并识别", max_dur)
                self.stop_and_transcribe()
            time.sleep(0.033)

    def _start_keyboard_listener(self) -> None:
        # On Windows, _hotkey_watchdog polls Win32 GetAsyncKeyState natively (immune to hook drops/Python 3.14 quirks).
        if sys.platform == "win32":
            self.logger.info("已启用原生 Win32 GetAsyncKeyState 快捷键监听 (admin=%s)", is_process_admin())
            return
        from pynput import keyboard

        def _on_press(key: Any) -> None:
            kname = _normalize_pynput_key(key)
            if not kname:
                return
            action = self.sm.on_key_down(kname, time.monotonic())
            if action == "cancel":
                self.cancel_recording()
            elif action == "toggle":
                self.toggle_recording()

        def _on_release(key: Any) -> None:
            kname = _normalize_pynput_key(key)
            if not kname:
                return
            action = self.sm.on_key_up(kname)
            if action == "stop_hold":
                self.stop_and_transcribe()

        self._kbd_listener = keyboard.Listener(on_press=_on_press, on_release=_on_release)
        self._kbd_listener.daemon = True
        self._kbd_listener.start()

    def _maybe_restore_caps_lock(self) -> None:
        if self.sm.hold_key_name == "caps_lock" and self._caps_lock_before_hold is not None:
            target = self._caps_lock_before_hold
            self._caps_lock_before_hold = None
            self._ignore_caps_synthetic_until = time.monotonic() + 0.3
            threading.Thread(target=restore_caps_lock_state, args=(target,), daemon=True).start()

    def _start_tray(self) -> None:
        import pystray

        def _toggle_enter(icon: Any, item: Any) -> None:
            self.cfg["auto_press_enter"] = not bool(self.cfg.get("auto_press_enter", False))
            save_user_prefs(self.cfg)
            self.hud.post(
                "info",
                text=f"上屏后自动回车：{'已开启' if self.cfg['auto_press_enter'] else '已关闭'}",
                color="#38bdf8",
                duration_ms=1600,
            )

        def _toggle_beeps(icon: Any, item: Any) -> None:
            self.cfg["play_beeps"] = not bool(self.cfg.get("play_beeps", True))
            save_user_prefs(self.cfg)

        def _copy_last(icon: Any, item: Any) -> None:
            if self._last_text:
                set_clipboard_text(self._last_text)
                self.hud.post("info", text="已复制上次识别内容", color="#22c55e", duration_ms=1400)
            else:
                self.hud.post("info", text="暂无历史识别内容", color="#94a3b8", duration_ms=1400)

        def _open_logs(icon: Any, item: Any) -> None:
            LOG_DIR.mkdir(parents=True, exist_ok=True)
            if sys.platform == "win32":
                os.startfile(str(LOG_DIR))  # noqa: S606

        def _toggle_engine(icon: Any, item: Any) -> None:
            cur = str(self.cfg.get("asr_engine", "auto")).lower()
            nxt = "cloud" if cur != "cloud" else "auto"
            self.cfg["asr_engine"] = nxt
            save_user_prefs(self.cfg)
            label = "本地极速引擎（优先）" if nxt == "auto" else "云端 SiliconFlow"
            self.hud.post("info", text=f"识别引擎：{label}", color="#38bdf8", duration_ms=1600)

        def _quit(icon: Any, item: Any) -> None:
            self.shutdown()

        menu = pystray.Menu(
            pystray.MenuItem("🎙️ 开始 / 停止语音输入 (Alt+~ / Ctrl+Alt+Space)", lambda icon, item: self.toggle_recording(), default=True),
            pystray.MenuItem("⌨️ 单键按住【CapsLock】说话，松开上屏（不改大小写）", None, enabled=False),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("📋 复制上次识别文本", _copy_last),
            pystray.MenuItem(
                "🚀 优先本地 SenseVoice 极速识别 (~0.15s)",
                _toggle_engine,
                checked=lambda item: str(self.cfg.get("asr_engine", "auto")).lower() != "cloud",
            ),
            pystray.MenuItem(
                "↩️ 上屏后自动按回车发送",
                _toggle_enter,
                checked=lambda item: bool(self.cfg.get("auto_press_enter", False)),
            ),
            pystray.MenuItem(
                "🔔 录音提示音",
                _toggle_beeps,
                checked=lambda item: bool(self.cfg.get("play_beeps", True)),
            ),
            pystray.MenuItem("📂 打开日志目录", _open_logs),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("❌ 退出语音输入", _quit),
        )
        self._tray = pystray.Icon(
            "VoiceReviewVoiceTyper",
            _make_tray_icon_image("#22c55e"),
            "SenseVoice 语音输入（按住CapsLock / Alt+~ / Ctrl+Alt+Space）",
            menu,
        )
        threading.Thread(target=self._tray.run, daemon=True).start()

    def shutdown(self) -> None:
        self._stop_event.set()
        if self._kbd_listener is not None:
            try:
                self._kbd_listener.stop()
            except Exception:
                pass
        if self._tray is not None:
            try:
                self._tray.stop()
            except Exception:
                pass
        self.hud.post("quit")

    def _warmup_local_engine(self) -> None:
        if str(self.cfg.get("asr_engine", "auto")).lower() == "cloud":
            return
        if not self._local_engine.is_available():
            self.logger.info("未检测到本地 SenseVoice 模型，使用云端 SiliconFlow 模式")
            return
        t0 = time.monotonic()
        if self._local_engine.ensure_loaded():
            self.logger.info("本地 SenseVoiceSmall ONNX 预热完成 (%.2fs, threads=%d)", time.monotonic() - t0, self._local_engine.num_threads)
        else:
            self.logger.warning("本地 SenseVoiceSmall 加载失败，将自动降级云端: %s", self._local_engine.load_error)

    def run(self) -> None:
        self.logger.info(
            "SenseVoice 语音输入已启动 (admin=%s, engine=%s, local_ready=%s, hold=%s, toggle=%s)",
            is_process_admin(),
            self.cfg.get("asr_engine"),
            self._local_engine.is_available(),
            self.cfg.get("hold_key"),
            self.cfg.get("toggle_hotkey"),
        )
        threading.Thread(target=self._warmup_local_engine, daemon=True).start()
        self._start_keyboard_listener()
        self._start_tray()
        threading.Thread(target=self._hotkey_watchdog, daemon=True).start()
        mode_tag = "本地极速" if self._local_engine.is_available() else "云端"
        self.hud.post("info", text=f"🎙️ 语音输入就绪({mode_tag}) · 按住CapsLock", color="#22c55e", duration_ms=2600)
        self.hud.run_mainloop()


def acquire_single_instance_mutex(name: str = "Global\\VoiceReview_SenseVoiceTyper") -> Any:
    """Prevent duplicate background voice_typer instances on Windows."""
    if sys.platform != "win32":
        return True
    mutex = kernel32.CreateMutexW(None, False, name)
    ERROR_ALREADY_EXISTS = 183
    if kernel32.GetLastError() == ERROR_ALREADY_EXISTS:
        return None
    return mutex


def run_self_check(cfg: dict[str, Any], logger: logging.Logger) -> int:
    """Verify microphone access and local SenseVoice ONNX (or SiliconFlow fallback) latency cleanly."""
    import sounddevice as sd

    print("[1/2] Checking default audio input device...")
    default_in = sd.query_devices(kind="input")
    print(f"      OK: {default_in['name']} (max_in={default_in['max_input_channels']}, default_sr={default_in['default_samplerate']})")

    sr = int(cfg.get("sample_rate", 16000))
    frames = int(sr * 0.6)
    chunks: list[bytes] = []
    with sd.RawInputStream(samplerate=sr, channels=1, dtype="int16") as stream:
        data, _ = stream.read(frames)
        chunks.append(bytes(data))
    pcm = b"".join(chunks)
    rms = compute_pcm16_rms(pcm)

    local_eng = LocalSenseVoiceEngine(
        Path(str(cfg.get("local_model_dir") or DEFAULT_LOCAL_MODEL_DIR)),
        num_threads=int(cfg.get("local_num_threads", 4)),
    )
    if str(cfg.get("asr_engine", "auto")).lower() != "cloud" and local_eng.is_available():
        print("[2/2] Loading local SenseVoiceSmall ONNX & benchmarking 0.6s live mic sample...")
        t_load0 = time.monotonic()
        local_eng.ensure_loaded()
        t_load = time.monotonic() - t_load0
        t0 = time.monotonic()
        txt = local_eng.transcribe_pcm16(pcm, sample_rate=sr)
        dt = time.monotonic() - t0
        print(f"      OK [local]: load={t_load:.2f}s, infer={dt:.3f}s (mic_rms={rms:.1f}, text={txt!r})")
        logger.info("Self-check passed [local]: device=%s, rms=%.1f, load=%.2fs, infer=%.3fs", default_in["name"], rms, t_load, dt)
        return 0

    print("[2/2] Local model not found; testing SiliconFlow cloud SenseVoiceSmall API...")
    wav_bytes = pcm_to_wav_bytes(pcm, sample_rate=sr, channels=1)
    t0 = time.monotonic()
    txt = transcribe_wav_siliconflow(
        wav_bytes,
        str(cfg.get("siliconflow_api_key", "")),
        model=str(cfg.get("asr_model", "FunAudioLLM/SenseVoiceSmall")),
    )
    dt = time.monotonic() - t0
    print(f"      OK [cloud]: SiliconFlow API responded in {dt:.2f}s (mic_rms={rms:.1f}, text={txt!r})")
    logger.info("Self-check passed [cloud]: device=%s, rms=%.1f, api_latency=%.2fs", default_in["name"], rms, dt)
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(description="超轻量纯离线 0.1s 级 SenseVoice 全局快捷键语音输入小工具")
    parser.add_argument("--config", default=str(DEFAULT_TYPER_CONFIG), help="可选配置文件路径")
    parser.add_argument("--self-check", action="store_true", help="自检麦克风与本地/云端识别引擎连通性后退出")
    args = parser.parse_args()

    logger = setup_logging(LOG_DIR / "voice_typer.log")
    cfg = load_config(Path(args.config))

    if args.self_check:
        raise SystemExit(run_self_check(cfg, logger))

    mutex = acquire_single_instance_mutex()
    if mutex is None:
        logger.info("检测到 SenseVoice 语音输入已在运行中，退出重复实例。")
        return

    app = VoiceTyperApp(cfg, logger)
    try:
        app.run()
    finally:
        app.shutdown()


if __name__ == "__main__":
    main()
