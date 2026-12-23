from __future__ import annotations

import argparse
import array
import ctypes
import io
import json
import logging
import math
import os
import queue
import re
import sys
import threading
import time
import wave
from pathlib import Path
from typing import Any

import httpx

from streaming_asr import (
    LIVE_MODE_DIFF_PATCH,
    LIVE_MODE_OFF,
    LIVE_MODE_STABLE_PREFIX,
    LIVE_MODE_SUBTITLE_ONLY,
    VALID_LIVE_MODES,
    StreamingSessionState,
)
from text_postprocess import (
    DEFAULT_AI_POLISH_MODEL,
    DEFAULT_AI_POLISH_PROMPT,
    DEFAULT_AI_POLISH_URL,
    polish_text_with_ai,
    postprocess_transcript,
)

if sys.platform == "win32":
    from ctypes import wintypes

if sys.platform == "darwin":
    import platform_macos as macos_plat
else:
    macos_plat = None  # type: ignore[assignment]

SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_TYPER_CONFIG = SCRIPT_DIR / "config.json"
DEFAULT_LOCAL_MODEL_DIR = SCRIPT_DIR / "models" / "sense-voice-int8"
LOG_DIR = SCRIPT_DIR / "logs"

IS_MACOS = sys.platform == "darwin"
IS_WINDOWS = sys.platform == "win32"

DEFAULT_HOLD_KEY = "fn" if IS_MACOS else "caps_lock"
DEFAULT_HOLD_DELAY = 0.06 if IS_MACOS else 0.20
DEFAULT_TOGGLE_HOTKEY = "⌥+~ / ⌃+⌥+Space" if IS_MACOS else "alt+` / ctrl+alt+space"
DEFAULT_DOUBLE_TAP_TOGGLE = False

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
    "hold_key": DEFAULT_HOLD_KEY,
    "toggle_hotkey": DEFAULT_TOGGLE_HOTKEY,
    "double_tap_toggle": DEFAULT_DOUBLE_TAP_TOGGLE,
    "double_tap_window_seconds": 0.36,
    "hold_delay_seconds": DEFAULT_HOLD_DELAY,
    "min_duration_seconds": 0.25,
    "max_duration_seconds": 300.0,
    "min_rms": 75.0,
    "live_mode": LIVE_MODE_DIFF_PATCH,  # "diff_patch" | "stable_prefix" | "subtitle_only" | "off"
    "stream_interval_ms": 280,
    "pause_commit_seconds": 1.20,
    "max_segment_seconds": 14.0,
    "hard_max_segment_seconds": 28.0,
    "max_live_backspaces": 12,
    "max_final_backspaces": 48,
    "cancel_erases_live_text": True,
    "enhance_tone_punctuation": True,
    "enable_tech_glossary": True,
    "remove_fillers": True,
    "cjk_english_spacing": True,
    "voice_commands": True,
    "custom_replacements": {},
    "history_max_items": 15,
    "ai_polish_auto": False,
    "ai_polish_api_key": "",
    "ai_polish_base_url": DEFAULT_AI_POLISH_URL,
    "ai_polish_model": DEFAULT_AI_POLISH_MODEL,
    "ai_polish_prompt": DEFAULT_AI_POLISH_PROMPT,
    "clipboard_fallback_if_no_input": True,
    "typing_method": "clipboard",  # "clipboard" (universal WeChat/Qt/Electron) | "unicode"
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
KEYEVENTF_UNICODE = 0x0004
VK_BACK = 0x08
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

LIVE_MODE_LABELS: dict[str, str] = {
    LIVE_MODE_DIFF_PATCH: "逐字边说边写（类微信）",
    LIVE_MODE_STABLE_PREFIX: "稳妥前缀边说边写（零回删）",
    LIVE_MODE_SUBTITLE_ONLY: "仅悬浮实时字幕 + 松手整句",
    LIVE_MODE_OFF: "经典极速整句（0.1s）",
}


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


_SECRET_CONFIG_KEYS = {"siliconflow_api_key", "ai_polish_api_key"}


def load_config(typer_cfg_path: Path = DEFAULT_TYPER_CONFIG) -> dict[str, Any]:
    cfg = dict(DEFAULT_SETTINGS)
    cfg["custom_replacements"] = {}
    if typer_cfg_path.exists():
        try:
            user_cfg = json.loads(typer_cfg_path.read_text(encoding="utf-8"))
            if isinstance(user_cfg, dict):
                for k, v in user_cfg.items():
                    if k in _SECRET_CONFIG_KEYS and not v:
                        continue
                    if k == "hold_key" and v == "auto":
                        v = DEFAULT_HOLD_KEY
                    if k == "hold_delay_seconds" and v == "auto":
                        v = DEFAULT_HOLD_DELAY
                    cfg[k] = v
        except Exception:
            pass
    if cfg.get("live_mode") not in VALID_LIVE_MODES:
        cfg["live_mode"] = LIVE_MODE_DIFF_PATCH
    if not isinstance(cfg.get("custom_replacements"), dict):
        cfg["custom_replacements"] = {}
    env_key = os.getenv("SILICONFLOW_API_KEY", "").strip()
    if env_key and not cfg.get("siliconflow_api_key"):
        cfg["siliconflow_api_key"] = env_key
    ai_env_key = os.getenv("AI_POLISH_API_KEY", "").strip() or os.getenv("OPENAI_API_KEY", "").strip()
    if ai_env_key and not cfg.get("ai_polish_api_key"):
        cfg["ai_polish_api_key"] = ai_env_key
    return cfg


def save_user_prefs(cfg: dict[str, Any], typer_cfg_path: Path = DEFAULT_TYPER_CONFIG) -> None:
    """Save non-secret user preferences to config.json."""
    to_save = {
        k: v for k, v in cfg.items()
        if k not in _SECRET_CONFIG_KEYS and k in DEFAULT_SETTINGS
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
    Ultra-fast local offline SenseVoiceSmall ONNX engine via sherpa-onnx (~0.04-0.15s per utterance on CPU).
    Warm-loads once into RAM so both live streaming subtitles and finalization have ZERO network latency!
    """

    def __init__(self, model_dir: Path, *, num_threads: int = 4) -> None:
        self.model_dir = Path(model_dir)
        self.num_threads = max(1, int(num_threads))
        self._recognizer: Any = None
        self._lock = threading.Lock()
        self._decode_lock = threading.Lock()
        self._last_decode_cache: tuple[bytes, int, bool, str] | None = None
        self.load_error: str | None = None
        self.last_emotion: str = "NEUTRAL"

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

    def transcribe_pcm16(self, pcm_bytes: bytes, sample_rate: int = 16000, *, enhance_punctuation: bool = True) -> str:
        if not self.ensure_loaded():
            raise RuntimeError(f"本地 SenseVoice 模型未就绪: {self.load_error or '缺少模型文件'}")
        cache = self._last_decode_cache
        if cache is not None and cache[1] == sample_rate and cache[2] == enhance_punctuation and cache[0] == pcm_bytes:
            return cache[3]
        samples = pcm16_to_float32_samples(pcm_bytes)
        if len(samples) == 0:
            return ""
        # Pad 120ms leading + 220ms trailing silence so SenseVoice CTC doesn't clip edge consonants (e.g. 'Mac', 'commit')
        import numpy as np

        lead_pad = np.zeros(int(sample_rate * 0.12), dtype=np.float32)
        tail_pad = np.zeros(int(sample_rate * 0.22), dtype=np.float32)
        padded = np.concatenate((lead_pad, samples, tail_pad))
        with self._decode_lock:
            cache = self._last_decode_cache
            if cache is not None and cache[1] == sample_rate and cache[2] == enhance_punctuation and cache[0] == pcm_bytes:
                return cache[3]
            stream = self._recognizer.create_stream()
            stream.accept_waveform(sample_rate, padded)
            self._recognizer.decode_stream(stream)
            raw_text = str(stream.result.text or "")
            # Also inspect native sherpa-onnx emotion metadata if exposed by sherpa-onnx >= 1.12
            emotion_attr = str(getattr(stream.result, "emotion", "") or "").strip("<>| ").upper()
            if emotion_attr in _KNOWN_EMOTIONS and f"<|{emotion_attr}|>" not in raw_text:
                raw_text = f"<|{emotion_attr}|>{raw_text}"
            polished, mood = polish_transcript_tone(raw_text, enhance_punctuation=enhance_punctuation)
            self.last_emotion = mood
            if len(pcm_bytes) <= 1_024_000:
                self._last_decode_cache = (pcm_bytes, sample_rate, enhance_punctuation, polished)
            return polished


_SENSEVOICE_TAG_RE = re.compile(r"<\|([^|>]*?)\|>")
_MULTISPACE_RE = re.compile(r"[ \t]{2,}")

_KNOWN_EMOTIONS = {"HAPPY", "SAD", "ANGRY", "NEUTRAL", "FEARFUL", "DISGUSTED", "SURPRISED"}

# High-precision Mandarin Chinese interrogative endings where flat speech occasionally gets "。" instead of "？"
_ZH_QUESTION_TAIL_RE = re.compile(
    r"(?:吗|呢|是不是|对不对|行不行|能不能|可不可以|好不好|有没有|要不要|是不是呀|对不对呀|行不行啊|"
    r"怎么回事|什么意思|啥意思|多少钱|几点了|在哪儿|在哪里|怎么了|真的假的|是么|对么|好么|行么)$"
)


def extract_sensevoice_emotion(raw_text: str) -> str:
    """Extract SenseVoice emotion tag (e.g. HAPPY/SURPRISED/ANGRY/SAD/NEUTRAL) if present."""
    if not raw_text:
        return "NEUTRAL"
    for tag in _SENSEVOICE_TAG_RE.findall(raw_text):
        upper = tag.strip().upper()
        if upper in _KNOWN_EMOTIONS:
            return upper
    return "NEUTRAL"


def clean_transcript(text: str) -> str:
    """Strip SenseVoice special tokens (<|zh|>, <|NEUTRAL|>, etc.) and tidy whitespace."""
    if not text:
        return ""
    cleaned = _SENSEVOICE_TAG_RE.sub("", text)
    cleaned = _MULTISPACE_RE.sub(" ", cleaned).strip()
    return cleaned


def polish_transcript_tone(raw_text: str, *, enhance_punctuation: bool = True) -> tuple[str, str]:
    """
    Parse SenseVoice emotion tags and apply high-precision Chinese tone/punctuation polish:
      - Preserves SenseVoice native acoustic punctuation (? / ! / , / .) and ITN.
      - Upgrades flat-intonation trailing '。' -> '？' on unmistakable Chinese question endings.
      - Upgrades trailing '。' -> '！' when SenseVoice detects strong SURPRISED/ANGRY tone.
    Returns (cleaned_text, emotion_label).
    """
    emotion = extract_sensevoice_emotion(raw_text)
    text = clean_transcript(raw_text)
    if not text or not enhance_punctuation:
        return text, emotion

    if text.endswith("。"):
        body = text[:-1].strip()
        if body and _ZH_QUESTION_TAIL_RE.search(body):
            return body + "？", emotion
        if body and emotion in ("SURPRISED", "ANGRY"):
            return body + "！", emotion
    elif text[-1] not in "。！？.!?，,；;：:…":
        if _ZH_QUESTION_TAIL_RE.search(text):
            return text + "？", emotion
    return text, emotion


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
        raise RuntimeError("未配置 siliconflow_api_key，请检查 config.json 或环境变量")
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


# ---------------- Cross-Platform Clipboard & SendInput Helpers ----------------

if IS_WINDOWS:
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
    user32.GetForegroundWindow.argtypes = []
    user32.GetForegroundWindow.restype = wintypes.HWND


def is_process_admin() -> bool:
    if IS_WINDOWS:
        try:
            return bool(ctypes.windll.shell32.IsUserAnAdmin())
        except Exception:
            return False
    if IS_MACOS and macos_plat is not None:
        return macos_plat.is_accessibility_trusted(prompt=False)
    return False


_WIN_CHORD_CHECK_VKS: tuple[int, ...] = (
    (0x08, 0x09, 0x0D)  # Backspace, Tab, Enter
    + tuple(range(0x21, 0x29))  # PgUp, PgDn, End, Home, Left, Up, Right, Down
    + tuple(range(0x30, 0x5B))  # 0-9, A-Z
    + tuple(range(0x70, 0x7C))  # F1-F12
)


def is_vk_down(vk: int) -> bool:
    if not IS_WINDOWS:
        return False
    return bool(user32.GetAsyncKeyState(vk) & 0x8000)


def any_other_win_vk_down(exclude_vks: set[int]) -> bool:
    """Fast check whether any non-excluded alphanumeric/nav/F-key is held on Windows (chord cancellation)."""
    if not IS_WINDOWS:
        return False
    return any((vk not in exclude_vks) and bool(user32.GetAsyncKeyState(vk) & 0x8000) for vk in _WIN_CHORD_CHECK_VKS)


def get_frontmost_window_id() -> int | None:
    if IS_WINDOWS:
        try:
            return int(user32.GetForegroundWindow() or 0)
        except Exception:
            return None
    if IS_MACOS and macos_plat is not None:
        return macos_plat.get_frontmost_app_pid()
    return None


def detect_focused_input_state() -> str:
    """Return 'editable' | 'non_editable' | 'unknown' for the currently focused UI element."""
    if IS_MACOS and macos_plat is not None:
        return macos_plat.detect_focused_input_state()
    return "unknown"


def get_clipboard_text() -> str | None:
    if IS_MACOS and macos_plat is not None:
        return macos_plat.get_clipboard_text()
    if not IS_WINDOWS:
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


def set_clipboard_text(text: str, *, transient: bool = False) -> bool:
    if IS_MACOS and macos_plat is not None:
        return macos_plat.set_clipboard_text(text, transient=transient)
    if not IS_WINDOWS:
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
    if not IS_WINDOWS:
        return 0
    arr = (INPUT * len(events))()
    for i, (vk, flags) in enumerate(events):
        arr[i].type = INPUT_KEYBOARD
        arr[i].union.ki = KEYBDINPUT(wVk=vk, wScan=0, dwFlags=flags, time=0, dwExtraInfo=0)
    return int(user32.SendInput(len(events), arr, ctypes.sizeof(INPUT)))


def _send_unicode_win32(text: str) -> int:
    if not IS_WINDOWS or not text:
        return 0
    utf16 = text.encode("utf-16-le")
    code_units = [int.from_bytes(utf16[i : i + 2], "little") for i in range(0, len(utf16), 2)]
    arr = (INPUT * (len(code_units) * 2))()
    idx = 0
    for cu in code_units:
        arr[idx].type = INPUT_KEYBOARD
        arr[idx].union.ki = KEYBDINPUT(wVk=0, wScan=cu, dwFlags=KEYEVENTF_UNICODE, time=0, dwExtraInfo=0)
        idx += 1
        arr[idx].type = INPUT_KEYBOARD
        arr[idx].union.ki = KEYBDINPUT(wVk=0, wScan=cu, dwFlags=KEYEVENTF_UNICODE | KEYEVENTF_KEYUP, time=0, dwExtraInfo=0)
        idx += 1
    return int(user32.SendInput(len(arr), arr, ctypes.sizeof(INPUT)))


def send_backspaces(count: int) -> bool:
    if count <= 0:
        return True
    if IS_MACOS and macos_plat is not None:
        return macos_plat.send_backspaces(count)
    if IS_WINDOWS:
        events: list[tuple[int, int]] = []
        for _ in range(count):
            events.append((VK_BACK, 0))
            events.append((VK_BACK, KEYEVENTF_KEYUP))
        return _send_vk_sequence(events) > 0
    return False


def send_enter_key() -> bool:
    if IS_MACOS and macos_plat is not None:
        return macos_plat.send_enter()
    if IS_WINDOWS:
        return _send_vk_sequence([(VK_RETURN, 0), (VK_RETURN, KEYEVENTF_KEYUP)]) > 0
    return False


def wait_modifiers_released(timeout: float = 0.6) -> None:
    """Wait briefly until user physically releases modifier keys before synthetic paste."""
    if IS_MACOS and macos_plat is not None:
        macos_plat.wait_modifiers_released(timeout)
        return
    if not IS_WINDOWS:
        return
    vks = (VK_CONTROL, VK_LCONTROL, VK_RCONTROL, VK_MENU, VK_LMENU, VK_RMENU, VK_SHIFT, VK_LSHIFT, VK_RSHIFT)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not any(user32.GetAsyncKeyState(vk) & 0x8000 for vk in vks):
            break
        time.sleep(0.015)


def apply_live_patch(
    backspaces: int,
    insert_text: str,
    *,
    typing_method: str = "clipboard",
) -> bool:
    """
    Apply a real-time diff patch (optional Backspaces + text insertion) directly into the active input box.
    Caller manages session-level clipboard save/restore so streaming updates never thrash the clipboard.
    """
    if IS_MACOS and macos_plat is not None:
        return macos_plat.apply_live_patch_macos(backspaces, insert_text, typing_method=typing_method)
    if IS_WINDOWS:
        if backspaces > 0:
            if not send_backspaces(backspaces):
                return False
            time.sleep(0.022)
        if not insert_text:
            return True
        if typing_method == "unicode":
            return _send_unicode_win32(insert_text) > 0
        if not set_clipboard_text(insert_text, transient=True):
            return False
        time.sleep(0.016)
        ok = _send_vk_sequence([
            (VK_CONTROL, 0),
            (VK_V, 0),
            (VK_V, KEYEVENTF_KEYUP),
            (VK_CONTROL, KEYEVENTF_KEYUP),
        ]) > 0
        if ok:
            time.sleep(0.055)
        return ok
    return False


def paste_text_to_active_window(
    text: str,
    *,
    auto_press_enter: bool = False,
    restore_clipboard: bool = True,
    typing_method: str = "clipboard",
) -> bool:
    """Paste UTF-8 text cleanly at the current cursor in any Windows/macOS app."""
    if not text:
        return False
    if IS_MACOS and macos_plat is not None:
        return macos_plat.paste_text_macos(
            text,
            auto_press_enter=auto_press_enter,
            restore_clipboard=restore_clipboard,
            typing_method=typing_method,
        )
    if not IS_WINDOWS:
        return False
    wait_modifiers_released(0.55)
    if typing_method == "unicode":
        ok = _send_unicode_win32(text) > 0
        if ok and auto_press_enter:
            time.sleep(0.06)
            send_enter_key()
        return ok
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
        send_enter_key()
    if restore_clipboard and previous is not None and previous != text:
        def _restore() -> None:
            time.sleep(0.45)
            if get_clipboard_text() == text:
                set_clipboard_text(previous)
        threading.Thread(target=_restore, daemon=True).start()
    return True


def get_caps_lock_on() -> bool:
    if not IS_WINDOWS:
        return False
    return bool(user32.GetKeyState(VK_CAPITAL) & 0x0001)


def restore_caps_lock_state(target_on: bool) -> None:
    """Restore CapsLock LED state after using CapsLock hold-to-talk on Windows."""
    if not IS_WINDOWS:
        return
    if get_caps_lock_on() != target_on:
        _send_vk_sequence([
            (VK_CAPITAL, 0),
            (VK_CAPITAL, KEYEVENTF_KEYUP),
        ])


def play_beep_async(freq: int, duration_ms: int, enabled: bool, *, kind: str = "start") -> None:
    if not enabled:
        return
    if IS_MACOS and macos_plat is not None:
        macos_plat.play_sound_async(kind, enabled)
        return
    if not IS_WINDOWS:
        return

    def _run() -> None:
        try:
            import winsound

            winsound.Beep(freq, duration_ms)
        except Exception:
            pass

    threading.Thread(target=_run, daemon=True).start()


# ---------------- Hold-Key & Double-Tap State Machine (Testable Pure Logic) ----------------


class HotkeyStateMachine:
    """
    Cross-platform hotkey state machine:
      1. Hold `hold_key` (>= hold_delay, e.g. CapsLock on Windows / Right Option on Mac) -> speak -> release to finalize
      2. Optional Double-Tap `hold_key` (default ON on macOS!) -> hands-free real-time toggle start;
         single quick tap of `hold_key` while in toggle mode -> stop & finalize!
      3. Press Option/Alt + ` (~) OR Ctrl + Option/Alt + Space -> hands-free toggle start / stop
      4. Press Esc while recording -> cancel
    """

    def __init__(
        self,
        hold_key_name: str = "caps_lock",
        hold_delay: float = 0.25,
        *,
        double_tap_toggle: bool = False,
        double_tap_window: float = 0.36,
        is_key_physically_down: Any = None,
    ) -> None:
        self.hold_key_name = hold_key_name
        self.hold_delay = hold_delay
        self.double_tap_toggle = double_tap_toggle
        self.double_tap_window = double_tap_window
        self.is_key_physically_down = is_key_physically_down
        self.pressed: set[str] = set()
        self._pressed_at: dict[str, float] = {}
        self.hold_armed: bool = False
        self.hold_armed_at: float = 0.0
        self.recording_mode: str | None = None  # "hold" | "toggle" | None
        self._toggle_latched: bool = False
        self._hold_down_at: float | None = None
        self._hold_dirty: bool = False
        self._last_quick_tap_at: float = -10.0

    def _purge_stale_keys(self, now: float, max_age: float = 1.8) -> None:
        """
        Evict stuck non-hold keys whose OS keyUp event was swallowed (e.g. Cmd+Key shortcuts, IME popups,
        or window switches) using live hardware key state when available, plus a max_age fallback.
        """
        check_fn = self.is_key_physically_down
        stale = []
        for k in self.pressed:
            if k == self.hold_key_name:
                continue
            if check_fn is not None:
                try:
                    if not bool(check_fn(k)):
                        stale.append(k)
                        continue
                except Exception:
                    pass
            if (now - self._pressed_at.get(k, now)) > max_age:
                stale.append(k)
        for k in stale:
            self.pressed.discard(k)
            self._pressed_at.pop(k, None)

    def on_key_down(self, key_name: str, now: float) -> str | None:
        """Returns action: 'cancel' | 'toggle' | None."""
        if key_name == self.hold_key_name and self.recording_mode is None:
            self._purge_stale_keys(now)
        is_new = key_name not in self.pressed
        self.pressed.add(key_name)
        self._pressed_at[key_name] = now

        if key_name == "esc" and self.recording_mode is not None:
            self.hold_armed = False
            self.recording_mode = None
            self._last_quick_tap_at = -10.0
            return "cancel"

        # Any other key pressed while hold key is held cancels hold-to-talk & marks tap dirty (normal shortcuts!)
        if key_name != self.hold_key_name:
            if self.hold_armed:
                self.hold_armed = False
            if self._hold_down_at is not None:
                self._hold_dirty = True

        # Toggle hotkeys: Alt/Option + ` (~) OR Ctrl + Alt/Option + Space
        has_ctrl = "ctrl_l" in self.pressed or "ctrl_r" in self.pressed
        has_alt = "alt_l" in self.pressed or "alt_r" in self.pressed or "alt_gr" in self.pressed
        is_alt_tilde = key_name == "tilde" and has_alt and not has_ctrl
        is_ctrl_alt_space = key_name == "space" and has_ctrl and has_alt
        if is_alt_tilde or is_ctrl_alt_space:
            if not self._toggle_latched:
                self._toggle_latched = True
                self.hold_armed = False
                self._hold_dirty = True
                return "toggle"
            return None

        # Track standalone press of hold_key
        if is_new and key_name == self.hold_key_name and len(self.pressed) == 1:
            self._hold_down_at = now
            self._hold_dirty = False
            if self.recording_mode is None:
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
            self._last_quick_tap_at = -10.0
            return True
        return False

    def on_key_up(self, key_name: str, now: float | None = None) -> str | None:
        """Returns action: 'stop_hold' | 'toggle' | None."""
        self.pressed.discard(key_name)
        self._pressed_at.pop(key_name, None)
        if key_name in ("space", "tilde"):
            self._toggle_latched = False
        if key_name == self.hold_key_name:
            self.hold_armed = False
            down_at = self._hold_down_at
            dirty = self._hold_dirty
            self._hold_down_at = None
            self._hold_dirty = False

            if self.recording_mode == "hold":
                self.recording_mode = None
                return "stop_hold"

            if self.double_tap_toggle and down_at is not None and not dirty:
                ts = now if now is not None else time.monotonic()
                tap_dur = ts - down_at
                if tap_dur < self.hold_delay:
                    if self.recording_mode == "toggle":
                        # Single quick tap of hold_key stops hands-free toggle cleanly
                        self._last_quick_tap_at = -10.0
                        return "toggle"
                    if (down_at - self._last_quick_tap_at) <= self.double_tap_window:
                        # Clean double-tap while idle -> hands-free live typing toggle!
                        self._last_quick_tap_at = -10.0
                        return "toggle"
                    self._last_quick_tap_at = ts
        return None


# ---------------- Non-Focus-Stealing Floating Capsule HUD (Windows / Tk) ----------------


def _format_hud_subtitle(committed: str, live: str, max_chars: int = 30) -> str:
    full = committed + live
    if len(full) <= max_chars:
        return full
    return "…" + full[-(max_chars - 1) :]


class NonActivatingHUD:
    """
    Sleek bottom-center floating voice & live-subtitle capsule using Win32 WS_EX_NOACTIVATE
    so popping up NEVER steals cursor focus from DingTalk / WeChat / IDE / Chrome!
    Must run on the main thread (Tkinter requirement on Windows).
    """

    def __init__(self, enabled: bool = True) -> None:
        self.enabled = enabled
        self._cmd_q: queue.Queue[tuple[str, dict[str, Any]]] = queue.Queue()
        self._root: Any = None
        self._hwnd: int = 0
        self._visible: bool = False
        self._expanded: bool = False
        self._hide_after_id: Any = None
        self._levels: list[float] = [0.08] * 12
        self._mode: str = "idle"
        self._rec_started_at: float = 0.0
        self._rec_hint: str = "松开上屏"

    def post(self, cmd: str, **kwargs: Any) -> None:
        if self.enabled or cmd == "quit":
            self._cmd_q.put((cmd, kwargs))

    def _apply_geometry(self, expanded: bool) -> None:
        self._expanded = expanded
        w, h = (520, 84) if expanded else (360, 48)
        sw = self._root.winfo_screenwidth()
        sh = self._root.winfo_screenheight()
        x = (sw - w) // 2
        y = sh - h - 72
        self._root.geometry(f"{w}x{h}+{x}+{y}")
        self._inner.place(x=1, y=1, width=w - 2, height=h - 2)
        if expanded:
            self._dot.place(x=14, y=13)
            self._label.place(x=34, y=8, width=w - 130, height=22)
            self._wave.place(x=w - 88, y=7)
            self._sub_label.place(x=16, y=38, width=w - 32, height=34)
        else:
            self._dot.place(x=14, y=16)
            self._label.place(x=34, y=11, width=w - 125, height=24)
            self._wave.place(x=w - 86, y=10)
            self._sub_label.place_forget()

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

        self._inner = tk.Frame(root, bg="#0f172a")
        self._dot = tk.Canvas(self._inner, width=14, height=14, bg="#0f172a", highlightthickness=0)
        self._dot_oval = self._dot.create_oval(2, 2, 12, 12, fill="#ef4444", outline="")

        self._label = tk.Label(
            self._inner,
            text="准备就绪",
            bg="#0f172a",
            fg="#f8fafc",
            font=("Microsoft YaHei UI", 10, "bold"),
            anchor="w",
        )
        self._sub_label = tk.Label(
            self._inner,
            text="",
            bg="#0f172a",
            fg="#38bdf8",
            font=("Microsoft YaHei UI", 12, "bold"),
            anchor="w",
        )

        self._wave = tk.Canvas(self._inner, width=74, height=26, bg="#0f172a", highlightthickness=0)
        self._bars = []
        for i in range(12):
            bx = i * 6 + 2
            rect = self._wave.create_rectangle(bx, 11, bx + 3, 15, fill="#38bdf8", outline="")
            self._bars.append(rect)

        self._apply_geometry(expanded=False)
        root.update_idletasks()
        if IS_WINDOWS:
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
            if IS_WINDOWS and self._hwnd:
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
            if IS_WINDOWS and self._hwnd:
                user32.ShowWindow(self._hwnd, SW_HIDE)
            else:
                self._root.withdraw()
            self._visible = False
        self._mode = "idle"
        if self._expanded:
            self._apply_geometry(expanded=False)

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
                    self._rec_hint = str(kw.get("hint", "松开上屏"))
                    self._apply_geometry(expanded=False)
                    self._label.config(text=f"聆听中 0.0s · {self._rec_hint}", fg="#f8fafc")
                    self._draw_bars("#38bdf8")
                    self._show_no_activate()
                elif cmd == "subtitle":
                    if self._mode == "recording":
                        committed = str(kw.get("committed", ""))
                        live = str(kw.get("live", ""))
                        sub = _format_hud_subtitle(committed, live, max_chars=28)
                        if sub:
                            if not self._expanded:
                                self._apply_geometry(expanded=True)
                            self._sub_label.config(text=sub, fg="#38bdf8" if live else "#f8fafc")
                            self._show_no_activate()
                elif cmd == "level":
                    lv = float(kw.get("level", 0.1))
                    self._levels = self._levels[1:] + [lv]
                elif cmd == "transcribing":
                    self._mode = "transcribing"
                    self._dot.itemconfig(self._dot_oval, fill="#f59e0b")
                    self._label.config(text="⚡ SenseVoice 极速定稿中...", fg="#fde68a")
                    self._levels = [0.25, 0.5, 0.75, 0.45, 0.25, 0.6, 0.8, 0.5, 0.3, 0.65, 0.4, 0.2]
                    self._draw_bars("#f59e0b")
                    self._show_no_activate()
                elif cmd == "done":
                    self._mode = "done"
                    txt = str(kw.get("text", ""))
                    self._dot.itemconfig(self._dot_oval, fill="#22c55e")
                    if len(txt) > 14:
                        self._apply_geometry(expanded=True)
                        self._label.config(text=f"✅ 已上屏（{len(txt)}字）", fg="#86efac")
                        self._sub_label.config(text=_format_hud_subtitle(txt, "", max_chars=28), fg="#f8fafc")
                    else:
                        self._apply_geometry(expanded=False)
                        self._label.config(text=f"✅ {txt}", fg="#86efac")
                    self._levels = [0.2] * 12
                    self._draw_bars("#22c55e")
                    self._show_no_activate()
                    self._schedule_hide(1500)
                elif cmd == "info":
                    self._mode = "info"
                    self._apply_geometry(expanded=False)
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
            self._label.config(text=f"聆听中 {elapsed:.1f}s · {self._rec_hint}")
            self._draw_bars("#38bdf8")
        elif self._mode == "transcribing" and self._visible:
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

    # 64x64 supersampled sleek keyboard + bottom-right mini-microphone icon (Windows tray)
    W = H = 256
    img = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    is_idle = color_hex.lower() == "#22c55e"
    kb_border = (203, 213, 225, 255) if is_idle else color_hex
    kb_fill = (15, 23, 42, 240)
    key_fill = (241, 245, 249, 250) if is_idle else color_hex

    kx0, ky0 = int(W * 0.04), int(H * 0.16)
    kx1, ky1 = int(W * 0.88), int(H * 0.72)
    draw.rounded_rectangle((kx0, ky0, kx1, ky1), radius=24, fill=kb_fill, outline=kb_border, width=12)

    kw, kh = kx1 - kx0, ky1 - ky0
    r1_y0, r1_y1 = ky0 + int(kh * 0.21), ky0 + int(kh * 0.36)
    for i in range(4):
        x0 = kx0 + int(kw * (0.11 + i * 0.21))
        draw.rounded_rectangle((x0, r1_y0, x0 + int(kw * 0.15), r1_y1), radius=5, fill=key_fill)
    r2_y0, r2_y1 = ky0 + int(kh * 0.45), ky0 + int(kh * 0.60)
    for i in range(3):
        x0 = kx0 + int(kw * (0.11 + i * 0.21))
        draw.rounded_rectangle((x0, r2_y0, x0 + int(kw * 0.15), r2_y1), radius=5, fill=key_fill)
    r3_y0, r3_y1 = ky0 + int(kh * 0.69), ky0 + int(kh * 0.82)
    draw.rounded_rectangle((kx0 + int(kw * 0.16), r3_y0, kx0 + int(kw * 0.56), r3_y1), radius=5, fill=key_fill)

    # Bottom-right mini microphone badge
    cx, cy = int(W * 0.75), int(H * 0.72)
    halo_r = int(H * 0.23)
    draw.ellipse((cx - halo_r, cy - halo_r, cx + halo_r, cy + halo_r), fill=(15, 23, 42, 255), outline=color_hex, width=8)
    mw = int(H * 0.062)
    draw.rounded_rectangle((cx - mw, cy - int(H * 0.14), cx + mw, cy + int(H * 0.02)), radius=mw, fill=color_hex)
    aw = int(H * 0.115)
    draw.arc((cx - aw, cy - int(H * 0.065), cx + aw, cy + int(H * 0.088)), start=0, end=180, fill=color_hex, width=9)
    stem_top, stem_bot = cy + int(H * 0.085), cy + int(H * 0.152)
    draw.line((cx, stem_top, cx, stem_bot), fill=color_hex, width=9)
    draw.line((cx - int(H * 0.068), stem_bot, cx + int(H * 0.068), stem_bot), fill=color_hex, width=9)

    return img.resize((64, 64), Image.Resampling.LANCZOS)


def _is_modifier_hold_conflict(hold_key: str, mode: str) -> bool:
    """
    Returns True if physically holding `hold_key` during `mode=='hold'` would conflict with
    synthetic Cmd+V / Ctrl+V / Backspace in the active app (e.g. Option+Backspace deletes a whole word on macOS).
    """
    if mode != "hold":
        return False
    if IS_MACOS and macos_plat is not None:
        return hold_key in macos_plat.MAC_DANGEROUS_HOLD_MODIFIERS
    if IS_WINDOWS:
        return hold_key in ("alt_l", "alt_r", "shift_l", "shift_r", "ctrl_l", "ctrl_r")
    return False


class VoiceTyperApp:
    def __init__(self, cfg: dict[str, Any], logger: logging.Logger) -> None:
        self.cfg = cfg
        self.logger = logger
        self._lock = threading.RLock()
        self._audio_lock = threading.Lock()
        self._audio_device_lock = threading.Lock()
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

        # Streaming session state
        self._stream_state: StreamingSessionState | None = None
        self._stream_stop_evt: threading.Event | None = None
        self._stream_thread: threading.Thread | None = None
        self._session_target_win: int | None = None
        self._session_prev_clipboard: str | None = None
        self._session_last_clipboard_written: str | None = None
        self._clipboard_gen: int = 0
        self._pending_restore_clipboard: tuple[str, str] | None = None
        self._last_injected_len: int = 0
        self._last_injected_win: int | None = None
        self._history_path: Path = LOG_DIR / "history.json"
        self._history: list[str] = self._load_history()
        self._mac_key_q: queue.Queue[tuple[str, bool, int, float]] = queue.Queue()
        self._mac_tap_active: bool = False

        self.sm = HotkeyStateMachine(
            hold_key_name=str(cfg.get("hold_key", DEFAULT_HOLD_KEY)),
            hold_delay=float(cfg.get("hold_delay_seconds", 0.20)),
            double_tap_toggle=bool(cfg.get("double_tap_toggle", DEFAULT_DOUBLE_TAP_TOGGLE)),
            double_tap_window=float(cfg.get("double_tap_window_seconds", 0.36)),
            is_key_physically_down=(macos_plat.is_key_name_down if (IS_MACOS and macos_plat is not None) else None),
        )
        self._local_engine = LocalSenseVoiceEngine(
            Path(str(cfg.get("local_model_dir") or DEFAULT_LOCAL_MODEL_DIR)),
            num_threads=int(cfg.get("local_num_threads", 4)),
        )

        if IS_MACOS and macos_plat is not None:
            self.hud: Any = macos_plat.MacNativeHUDAndTray(
                enabled=bool(cfg.get("show_hud", True)),
                callbacks={
                    "toggle_recording": self.toggle_recording,
                    "set_live_mode": self.set_live_mode,
                    "copy_last": self.copy_last_text,
                    "copy_history_item": self.copy_history_item,
                    "ai_polish_last": self.ai_polish_last_text,
                    "toggle_fillers": self.toggle_fillers,
                    "toggle_spacing": self.toggle_spacing,
                    "toggle_voice_commands": self.toggle_voice_commands,
                    "toggle_ai_polish_auto": self.toggle_ai_polish_auto,
                    "toggle_engine": self.toggle_engine,
                    "toggle_enter": self.toggle_auto_enter,
                    "toggle_beeps": self.toggle_beeps,
                    "open_logs": self.open_logs_dir,
                    "restart": self.restart_self,
                    "on_key_event": self._on_macos_tap_key_event,
                    "on_tap_status": self._on_macos_tap_status,
                    "on_hid_status": self._on_macos_hid_status,
                    "quit": self.shutdown,
                    "get_state": self.get_ui_state,
                },
            )
        else:
            self.hud = NonActivatingHUD(enabled=bool(cfg.get("show_hud", True)))

    def _on_macos_tap_status(self, active: bool, detail: str) -> None:
        self._mac_tap_active = bool(active)
        if active:
            self.logger.info("macOS 原生 CGEventTap 监听已激活")
        else:
            self.logger.warning("macOS CGEventTap 创建失败 (%s)，回退轮询模式（请检查辅助功能/输入监控权限）", detail)

    def _on_macos_hid_status(self, active: bool, detail: str) -> None:
        if active:
            self._mac_tap_active = True
            self.logger.info("macOS 原生 IOKit IOHIDManager Fn/Globe 硬件监听已激活 (%s)", detail)
        else:
            self.logger.warning("macOS IOKit IOHIDManager 未启用 (%s)", detail)

    def _on_macos_tap_key_event(self, kname: str, is_down: bool, keycode: int) -> None:
        """Ultra-fast non-blocking enqueue called from CGEventTap callback."""
        self._mac_key_q.put((kname, is_down, keycode, time.monotonic()))

    def _load_history(self) -> list[str]:
        max_items = max(1, int(self.cfg.get("history_max_items", 15)))
        if self._history_path.exists():
            try:
                data = json.loads(self._history_path.read_text(encoding="utf-8"))
                if isinstance(data, list):
                    items = [str(x) for x in data if isinstance(x, str) and x.strip()][:max_items]
                    if items:
                        self._last_text = items[0]
                    return items
            except Exception:
                pass
        return []

    def _record_history(self, text: str) -> None:
        cleaned = text.strip()
        if not cleaned:
            return
        self._last_text = cleaned
        max_items = max(1, int(self.cfg.get("history_max_items", 15)))
        if self._history and self._history[0] == cleaned:
            return
        self._history = [cleaned] + [x for x in self._history if x != cleaned]
        self._history = self._history[:max_items]
        try:
            self._history_path.parent.mkdir(parents=True, exist_ok=True)
            self._history_path.write_text(json.dumps(self._history, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        except Exception:
            pass
        if self._tray is not None:
            try:
                self._tray.update_menu()
            except Exception:
                pass

    def _get_ai_polish_key(self) -> str:
        return str(self.cfg.get("ai_polish_api_key") or self.cfg.get("siliconflow_api_key") or "").strip()

    def _postprocess_text(self, raw_text: str, *, is_final: bool) -> Any:
        return postprocess_transcript(
            raw_text,
            remove_fillers=bool(self.cfg.get("remove_fillers", True)),
            cjk_spacing=bool(self.cfg.get("cjk_english_spacing", True)),
            tech_glossary=bool(self.cfg.get("enable_tech_glossary", True)),
            replacements=self.cfg.get("custom_replacements") or None,
            enable_voice_commands=bool(self.cfg.get("voice_commands", True)),
            is_final=is_final,
        )

    def _maybe_ai_polish(self, text: str) -> str:
        if not text.strip():
            return text
        base_url = str(self.cfg.get("ai_polish_base_url") or DEFAULT_AI_POLISH_URL)
        api_key = self._get_ai_polish_key()
        is_local = "127.0.0.1" in base_url or "localhost" in base_url
        if not api_key and not is_local:
            self.logger.warning("已开启自动 AI 润色但未配置 API Key，已保留本地识别原文")
            return text
        try:
            t0 = time.monotonic()
            polished = polish_text_with_ai(
                text,
                api_key=api_key,
                base_url=base_url,
                model=str(self.cfg.get("ai_polish_model") or DEFAULT_AI_POLISH_MODEL),
                system_prompt=str(self.cfg.get("ai_polish_prompt") or DEFAULT_AI_POLISH_PROMPT),
            )
            self.logger.info("AI 润色完成 (%.2fs): %s -> %s", time.monotonic() - t0, text[:35], polished[:35])
            return polished
        except Exception as exc:
            self.logger.warning("AI 润色调用失败，降级使用本地原文: %s", exc)
            return text

    def get_ui_state(self) -> dict[str, Any]:
        return {
            "live_mode": str(self.cfg.get("live_mode", LIVE_MODE_DIFF_PATCH)),
            "asr_engine": str(self.cfg.get("asr_engine", "auto")).lower(),
            "auto_press_enter": bool(self.cfg.get("auto_press_enter", False)),
            "play_beeps": bool(self.cfg.get("play_beeps", True)),
            "remove_fillers": bool(self.cfg.get("remove_fillers", True)),
            "cjk_english_spacing": bool(self.cfg.get("cjk_english_spacing", True)),
            "voice_commands": bool(self.cfg.get("voice_commands", True)),
            "ai_polish_auto": bool(self.cfg.get("ai_polish_auto", False)),
            "history": list(self._history),
        }

    def set_live_mode(self, mode: str) -> None:
        if mode not in VALID_LIVE_MODES:
            return
        self.cfg["live_mode"] = mode
        save_user_prefs(self.cfg)
        label = LIVE_MODE_LABELS.get(mode, mode)
        self.logger.info("切换实时字幕/上屏模式: %s", mode)
        self.hud.post("info", text=f"模式：{label}", color="#38bdf8", duration_ms=1700)

    def copy_last_text(self) -> None:
        if self._last_text:
            set_clipboard_text(self._last_text, transient=False)
            self.hud.post("info", text="已复制上次识别内容", color="#22c55e", duration_ms=1400)
        else:
            self.hud.post("info", text="暂无历史识别内容", color="#94a3b8", duration_ms=1400)

    def copy_history_item(self, index: int) -> None:
        if 0 <= index < len(self._history):
            txt = self._history[index]
            set_clipboard_text(txt, transient=False)
            preview = txt.replace("\n", " ")[:18]
            self.hud.post("info", text=f"📋 已复制：{preview}", color="#22c55e", duration_ms=1500)

    def ai_polish_last_text(self) -> None:
        if not self._last_text:
            self.hud.post("info", text="暂无可润色的历史内容", color="#94a3b8", duration_ms=1500)
            return
        base_url = str(self.cfg.get("ai_polish_base_url") or DEFAULT_AI_POLISH_URL)
        api_key = self._get_ai_polish_key()
        is_local = "127.0.0.1" in base_url or "localhost" in base_url
        if not api_key and not is_local:
            self.hud.post("info", text="请先在 config.json 配置 API Key", color="#f59e0b", duration_ms=2400)
            return
        self.hud.post("info", text="✨ AI 正在润色上次识别内容...", color="#f59e0b", duration_ms=6000)
        try:
            t0 = time.monotonic()
            polished = polish_text_with_ai(
                self._last_text,
                api_key=api_key,
                base_url=base_url,
                model=str(self.cfg.get("ai_polish_model") or DEFAULT_AI_POLISH_MODEL),
                system_prompt=str(self.cfg.get("ai_polish_prompt") or DEFAULT_AI_POLISH_PROMPT),
            )
            dt = time.monotonic() - t0
            self._record_history(polished)
            set_clipboard_text(polished, transient=False)
            self.logger.info("一键 AI 润色成功 (%.2fs): %s", dt, polished[:60])
            play_beep_async(880, 35, bool(self.cfg.get("play_beeps", True)), kind="done")
            self.hud.post("info", text=f"✨ 润色完成({dt:.1f}s)已写剪贴板", color="#22c55e", duration_ms=2200)
        except Exception as exc:
            self.logger.warning("一键 AI 润色失败: %s", exc)
            self.hud.post("info", text=f"润色失败: {exc}"[:32], color="#ef4444", duration_ms=2400)

    def toggle_fillers(self) -> None:
        self.cfg["remove_fillers"] = not bool(self.cfg.get("remove_fillers", True))
        save_user_prefs(self.cfg)
        self.hud.post(
            "info",
            text=f"口语顺滑去口水词：{'已开启' if self.cfg['remove_fillers'] else '已关闭'}",
            color="#38bdf8",
            duration_ms=1500,
        )

    def toggle_spacing(self) -> None:
        self.cfg["cjk_english_spacing"] = not bool(self.cfg.get("cjk_english_spacing", True))
        save_user_prefs(self.cfg)
        self.hud.post(
            "info",
            text=f"中英混排自动空格：{'已开启' if self.cfg['cjk_english_spacing'] else '已关闭'}",
            color="#38bdf8",
            duration_ms=1500,
        )

    def toggle_voice_commands(self) -> None:
        self.cfg["voice_commands"] = not bool(self.cfg.get("voice_commands", True))
        save_user_prefs(self.cfg)
        self.hud.post(
            "info",
            text=f"轻量语音指令：{'已开启' if self.cfg['voice_commands'] else '已关闭'}",
            color="#38bdf8",
            duration_ms=1500,
        )

    def toggle_ai_polish_auto(self) -> None:
        self.cfg["ai_polish_auto"] = not bool(self.cfg.get("ai_polish_auto", False))
        save_user_prefs(self.cfg)
        self.hud.post(
            "info",
            text=f"录音后自动 AI 润色：{'已开启' if self.cfg['ai_polish_auto'] else '已关闭'}",
            color="#38bdf8",
            duration_ms=1700,
        )

    def toggle_engine(self) -> None:
        cur = str(self.cfg.get("asr_engine", "auto")).lower()
        nxt = "cloud" if cur != "cloud" else "auto"
        self.cfg["asr_engine"] = nxt
        save_user_prefs(self.cfg)
        label = "本地极速引擎（优先）" if nxt == "auto" else "云端 SiliconFlow"
        self.hud.post("info", text=f"识别引擎：{label}", color="#38bdf8", duration_ms=1600)

    def toggle_auto_enter(self) -> None:
        self.cfg["auto_press_enter"] = not bool(self.cfg.get("auto_press_enter", False))
        save_user_prefs(self.cfg)
        self.hud.post(
            "info",
            text=f"上屏后自动回车：{'已开启' if self.cfg['auto_press_enter'] else '已关闭'}",
            color="#38bdf8",
            duration_ms=1600,
        )

    def toggle_beeps(self) -> None:
        self.cfg["play_beeps"] = not bool(self.cfg.get("play_beeps", True))
        save_user_prefs(self.cfg)

    def open_logs_dir(self) -> None:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        if IS_WINDOWS:
            os.startfile(str(LOG_DIR))  # noqa: S606
        elif IS_MACOS and macos_plat is not None:
            macos_plat.open_directory(LOG_DIR)

    def restart_self(self) -> None:
        """Cleanly respawn voice_typer.py so newly granted macOS TCC permissions take effect immediately."""
        self.logger.info("正在重启 SenseVoice 语音输入以应用最新系统权限...")
        self.hud.post("info", text="🔄 正在重启生效...", color="#38bdf8", duration_ms=1000)
        import shlex
        import subprocess

        plist = Path.home() / "Library" / "LaunchAgents" / "com.sensevoice.hotkey-typer.plist"
        if IS_MACOS and plist.exists():
            label = f"gui/{os.getuid()}/com.sensevoice.hotkey-typer"
            subprocess.Popen(
                ["/bin/sh", "-c", f"sleep 0.3 && launchctl kickstart -k {shlex.quote(label)}"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            return

        script = str(Path(__file__).resolve())
        py = sys.executable
        cmd = f"sleep 0.8 && {shlex.quote(py)} {shlex.quote(script)}"
        subprocess.Popen(
            ["/bin/sh", "-c", cmd],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        self.shutdown()

    def _set_tray_color(self, color: str) -> None:
        if IS_MACOS:
            self.hud.post("tray_color", color=color)
        elif self._tray is not None:
            try:
                self._tray.icon = _make_tray_icon_image(color)
            except Exception:
                pass

    def _should_use_local_streaming(self) -> bool:
        live_mode = str(self.cfg.get("live_mode", LIVE_MODE_DIFF_PATCH))
        if live_mode == LIVE_MODE_OFF:
            return False
        engine_pref = str(self.cfg.get("asr_engine", "auto")).lower()
        return engine_pref in ("auto", "local") and self._local_engine.is_available()

    def _schedule_session_clipboard_restore(self) -> None:
        with self._lock:
            prev = self._session_prev_clipboard
            last_written = self._session_last_clipboard_written
            self._session_prev_clipboard = None
            self._session_last_clipboard_written = None
            if not bool(self.cfg.get("restore_clipboard", True)):
                self._pending_restore_clipboard = None
                return
            if prev is None or last_written is None or prev == last_written:
                self._pending_restore_clipboard = None
                return
            gen = self._clipboard_gen
            self._pending_restore_clipboard = (prev, last_written)

        def _restore() -> None:
            time.sleep(0.45)
            with self._lock:
                if self._clipboard_gen != gen:
                    return
                self._pending_restore_clipboard = None
            if get_clipboard_text() == last_written:
                set_clipboard_text(prev, transient=False)

        threading.Thread(target=_restore, daemon=True).start()

    def start_recording(self, mode: str) -> None:
        with self._lock:
            if self._is_recording or self._is_transcribing:
                if mode == "hold" and not self._is_recording:
                    self.sm.recording_mode = None
                return
            with self._audio_lock:
                self._chunks = []
            sr = int(self.cfg.get("sample_rate", 16000))
            ch = int(self.cfg.get("channels", 1))
            dev = self.cfg.get("input_device", None)

            use_streaming = self._should_use_local_streaming()
            live_mode = str(self.cfg.get("live_mode", LIVE_MODE_DIFF_PATCH))
            ai_polish_auto = bool(self.cfg.get("ai_polish_auto", False))
            hold_key = str(self.cfg.get("hold_key", DEFAULT_HOLD_KEY))
            modifier_conflict = _is_modifier_hold_conflict(hold_key, mode)
            ax_ready = (not IS_MACOS) or (macos_plat is not None and macos_plat.is_accessibility_trusted(prompt=False))
            input_state = detect_focused_input_state() if bool(self.cfg.get("clipboard_fallback_if_no_input", True)) else "unknown"
            no_input_box = (input_state == "non_editable") or (not ax_ready)
            can_inject_live = (
                use_streaming
                and live_mode in (LIVE_MODE_DIFF_PATCH, LIVE_MODE_STABLE_PREFIX)
                and not modifier_conflict
                and not no_input_box
                and not ai_polish_auto
            )

            self._clipboard_gen += 1
            self._session_target_win = get_frontmost_window_id()
            want_restore_cb = bool(self.cfg.get("restore_clipboard", True)) and str(self.cfg.get("typing_method", "clipboard")) == "clipboard"
            if self._pending_restore_clipboard is not None:
                # Inherit BOTH original user clipboard AND last tool-written value so a quick short-tap/silent
                # cancellation within 0.45s still restores the original clipboard instead of losing it!
                self._session_prev_clipboard, self._session_last_clipboard_written = self._pending_restore_clipboard
            elif can_inject_live and want_restore_cb:
                self._session_prev_clipboard = get_clipboard_text()
                self._session_last_clipboard_written = None
            else:
                self._session_prev_clipboard = None
                self._session_last_clipboard_written = None

            if use_streaming:
                # While physically holding Fn on macOS, disable live backspaces & use stable_prefix
                # so Fn+Backspace NEVER triggers macOS Forward-Delete; finalize() reconciles 100% cleanly after Fn UP!
                effective_live_mode = live_mode
                backspace_conflict = bool(
                    IS_MACOS
                    and macos_plat is not None
                    and mode == "hold"
                    and hold_key in macos_plat.MAC_BACKSPACE_CONFLICT_MODIFIERS
                )
                if backspace_conflict and live_mode == LIVE_MODE_DIFF_PATCH:
                    effective_live_mode = LIVE_MODE_STABLE_PREFIX
                stream_state = StreamingSessionState(
                    live_mode=effective_live_mode,
                    sample_rate=sr,
                    min_rms=float(self.cfg.get("min_rms", 75.0)),
                    pause_commit_seconds=float(self.cfg.get("pause_commit_seconds", 1.20)),
                    max_segment_seconds=float(self.cfg.get("max_segment_seconds", 14.0)),
                    hard_max_segment_seconds=float(self.cfg.get("hard_max_segment_seconds", 28.0)),
                    max_live_backspaces=int(self.cfg.get("max_live_backspaces", 12)),
                    max_final_backspaces=int(self.cfg.get("max_final_backspaces", 48)),
                    can_inject_live=can_inject_live,
                    allow_live_backspaces=not backspace_conflict,
                )
            else:
                stream_state = None
            self._stream_state = stream_state

            def _audio_cb(indata: bytes, frames: int, time_info: Any, status: Any) -> None:
                if not self._is_recording:
                    return
                raw = bytes(indata)
                with self._audio_lock:
                    self._chunks.append(raw)
                rms = compute_pcm16_rms(raw)
                if stream_state is not None:
                    stream_state.observe_audio_energy(rms, time.monotonic())
                norm = min(1.0, math.log1p(rms / 120.0) / 3.8)
                self.hud.post("level", level=max(0.1, norm))

            if can_inject_live:
                hint = "边说边写 · 单击停 / Esc取消" if mode == "toggle" else "边说边写 · 松开定稿"
            elif no_input_box:
                hint = "未在输入框 · 结束自动写剪贴板"
            elif ai_polish_auto and use_streaming:
                hint = "实时字幕 · 结束后 AI 润色上屏"
            elif use_streaming:
                hint = "实时字幕 · 松开秒上屏" if mode == "hold" else "实时字幕 · 再按上屏"
            else:
                hint = "松开上屏" if mode == "hold" else "再按停 · Esc取消"

            if not self._audio_device_lock.acquire(timeout=1.2):
                self.logger.error("麦克风设备忙（等待音频设备释放超时），已中止本次启动")
                self._is_recording = False
                self.sm.recording_mode = None
                self._stream_state = None
                self._schedule_session_clipboard_restore()
                self._set_tray_color("#22c55e")
                self.hud.post("info", text="⚠️ 麦克风设备忙，请重试", color="#f59e0b", duration_ms=1800)
                return

            # Show HUD + play cue immediately after confirming audio device lock is available!
            now_start = time.monotonic()
            self._rec_started_at = now_start
            self._set_tray_color("#ef4444")
            play_beep_async(680, 40, bool(self.cfg.get("play_beeps", True)), kind="start")
            self.hud.post("recording", mode=mode, hint=hint, started_at=now_start)

            stream_obj: Any = None
            try:
                self._is_recording = True
                if IS_MACOS and macos_plat is not None and dev is None:
                    stream_obj = macos_plat.MacAudioQueueInputStream(
                        samplerate=sr,
                        channels=ch,
                        blocksize=int(sr * 0.05),
                        callback=_audio_cb,
                    )
                else:
                    import sounddevice as sd

                    stream_obj = sd.RawInputStream(
                        samplerate=sr,
                        channels=ch,
                        dtype="int16",
                        blocksize=int(sr * 0.05),
                        device=dev,
                        callback=_audio_cb,
                    )
                stream_obj.start()
                self._stream = stream_obj
            except Exception as exc:
                self._is_recording = False
                self._stream = None
                if stream_obj is not None:
                    try:
                        stream_obj.close()
                    except Exception:
                        pass
                self.logger.error("打开麦克风失败: %s", exc)
                self.sm.recording_mode = None
                self._stream_state = None
                self._schedule_session_clipboard_restore()
                self._set_tray_color("#22c55e")
                self.hud.post("info", text=f"麦克风启动失败: {exc}"[:32], color="#ef4444", duration_ms=2500)
                return
            finally:
                self._audio_device_lock.release()

            if stream_state is not None:
                self._stream_stop_evt = threading.Event()
                self._stream_thread = threading.Thread(
                    target=self._streaming_loop,
                    args=(stream_state, self._stream_stop_evt),
                    daemon=True,
                )
                self._stream_thread.start()

            self.logger.info(
                "开始语音录入 (mode=%s, live_mode=%s, live_inject=%s)",
                mode,
                live_mode if use_streaming else "batch",
                can_inject_live,
            )

    def _streaming_loop(self, state: StreamingSessionState, stop_evt: threading.Event) -> None:
        interval = max(0.15, float(self.cfg.get("stream_interval_ms", 280)) / 1000.0)
        typing_method = str(self.cfg.get("typing_method", "clipboard"))
        # Warm-load if still loading
        if not self._local_engine.ensure_loaded():
            return

        while not stop_evt.wait(interval):
            if stop_evt.is_set():
                break
            with self._audio_lock:
                if not self._chunks:
                    continue
                full_pcm = b"".join(self._chunks)

            # Safety guard: if user clicked into a different window mid-dictation, pause live backspaces
            if state.can_inject_live and self._session_target_win is not None:
                cur_win = get_frontmost_window_id()
                if cur_win is not None and cur_win != self._session_target_win:
                    self.logger.info("检测到焦点窗口切换，自动暂停当前窗口回删以防误删")
                    state.reset_for_window_switch()

            try:
                enhance_punct = bool(self.cfg.get("enhance_tone_punctuation", True))

                def _stream_decode(b: bytes, sr: int) -> str:
                    raw = self._local_engine.transcribe_pcm16(b, sample_rate=sr, enhance_punctuation=enhance_punct)
                    return self._postprocess_text(raw, is_final=False).text

                def _commit_patch(patch: Any) -> bool:
                    # Atomic 2-phase commit: NEVER let StreamingSessionState mark characters as typed
                    # if Fn/CapsLock was already released or apply_live_patch failed!
                    if stop_evt.is_set():
                        return False
                    ok = apply_live_patch(
                        patch.backspaces,
                        patch.insert_text,
                        typing_method=typing_method,
                    )
                    if ok and patch.insert_text and typing_method == "clipboard":
                        self._session_last_clipboard_written = patch.insert_text
                    return ok

                outcome = state.process_partial(
                    full_pcm,
                    time.monotonic(),
                    _stream_decode,
                    commit_patch_fn=_commit_patch,
                )
            except Exception as exc:
                self.logger.warning("实时流式解码片段异常: %s", exc)
                continue

            if outcome is None or stop_evt.is_set():
                continue

            self.hud.post(
                "subtitle",
                committed=outcome.subtitle_committed,
                live=outcome.subtitle_live,
            )

    def cancel_recording(self) -> None:
        with self._lock:
            if not self._is_recording:
                return
            self._is_recording = False
            self._close_stream_locked(async_close=True)
            with self._audio_lock:
                self._chunks = []
            self.sm.recording_mode = None
            stream_state = self._stream_state
            stream_stop = self._stream_stop_evt
            stream_thread = self._stream_thread
            self._stream_state = None
            self._stream_stop_evt = None
            self._stream_thread = None

        if stream_stop is not None:
            stream_stop.set()
        if stream_thread is not None and stream_thread.is_alive():
            stream_thread.join(timeout=2.0)

        # Optionally erase uncommitted live-typed tail in current segment if user pressed Esc
        if (
            stream_state is not None
            and bool(self.cfg.get("cancel_erases_live_text", True))
            and stream_state.typed_in_segment
            and len(stream_state.typed_in_segment) <= 30
            and not stream_state.window_switched
        ):
            cur_win = get_frontmost_window_id()
            if self._session_target_win is None or cur_win == self._session_target_win:
                send_backspaces(len(stream_state.typed_in_segment))

        self._schedule_session_clipboard_restore()
        self.logger.info("已取消本次语音录入")
        self._set_tray_color("#22c55e")
        play_beep_async(380, 50, bool(self.cfg.get("play_beeps", True)), kind="cancel")
        self.hud.post("info", text="已取消本次录音", color="#94a3b8", duration_ms=1000)

    def stop_and_transcribe(self) -> None:
        with self._lock:
            if not self._is_recording:
                return
            self._is_recording = False
            self._is_transcribing = True
            self.sm.recording_mode = None
            with self._audio_lock:
                pcm = b"".join(self._chunks)
                self._chunks = []
            elapsed = time.monotonic() - self._rec_started_at
            self._close_stream_locked(async_close=True)
            stream_state = self._stream_state
            stream_stop = self._stream_stop_evt
            stream_thread = self._stream_thread
            self._stream_state = None
            self._stream_stop_evt = None
            self._stream_thread = None

        if stream_stop is not None:
            stream_stop.set()

        play_beep_async(520, 40, bool(self.cfg.get("play_beeps", True)), kind="stop")
        threading.Thread(
            target=self._process_audio_worker,
            args=(pcm, elapsed, stream_state, stream_thread),
            daemon=True,
        ).start()

    def _close_stream_locked(self, *, async_close: bool = False) -> None:
        stream = self._stream
        self._stream = None
        if stream is None:
            return
        fast_sync = bool(getattr(stream, "is_fast_sync_close", False))

        def _do_close() -> None:
            with self._audio_device_lock:
                try:
                    if fast_sync:
                        stream.stop()
                    elif hasattr(stream, "abort"):
                        # Prefer Pa_AbortStream on sounddevice (Windows / custom device) to avoid buffer-drain hangs
                        stream.abort()
                    else:
                        stream.stop()
                    stream.close()
                except Exception:
                    pass

        if async_close and not fast_sync:
            threading.Thread(target=_do_close, daemon=True).start()
        else:
            _do_close()

    def _process_audio_worker(
        self,
        pcm: bytes,
        elapsed: float,
        stream_state: StreamingSessionState | None,
        stream_thread: threading.Thread | None,
    ) -> None:
        try:
            if stream_thread is not None and stream_thread.is_alive():
                stream_thread.join(timeout=5.0)

            min_dur = float(self.cfg.get("min_duration_seconds", 0.30))
            min_rms = float(self.cfg.get("min_rms", 75.0))
            typing_method = str(self.cfg.get("typing_method", "clipboard"))

            # ---------- Streaming / Live-Subtitle Finalization Path ----------
            if stream_state is not None:
                raw_rms = compute_pcm16_rms(pcm)
                if elapsed < min_dur and stream_state.total_typed_chars == 0 and not stream_state.committed_segments:
                    self.logger.info("录音过短 (%.2fs, rms=%.1f)，提示用户按住说话", elapsed, raw_rms)
                    self._schedule_session_clipboard_restore()
                    self.hud.post("info", text=f"请按住说话（刚才仅按了 {elapsed:.1f}s）", color="#94a3b8", duration_ms=1300)
                    return
                if stream_state.total_typed_chars == 0 and not stream_state.committed_segments and raw_rms < min_rms:
                    self.logger.info("静音/音量过低 (%.2fs, rms=%.1f < %.1f)，跳过识别", elapsed, raw_rms, min_rms)
                    self._schedule_session_clipboard_restore()
                    msg = "麦克风无声音（请检查系统麦克风权限）" if raw_rms < 1.0 else "未检测到清晰人声"
                    self.hud.post("info", text=msg, color="#f59e0b" if raw_rms < 1.0 else "#94a3b8", duration_ms=1800)
                    return

                self._set_tray_color("#f59e0b")
                self.hud.post("transcribing")
                wait_modifiers_released(0.55)

                t0 = time.monotonic()
                enhance_punct = bool(self.cfg.get("enhance_tone_punctuation", True))
                final_cmd: dict[str, str | None] = {"cmd": None}

                def _final_decode(b: bytes, sr: int) -> str:
                    raw = self._local_engine.transcribe_pcm16(b, sample_rate=sr, enhance_punctuation=enhance_punct)
                    pp = self._postprocess_text(raw, is_final=True)
                    final_cmd["cmd"] = pp.command
                    return pp.text

                outcome = stream_state.finalize(pcm, _final_decode)
                dt = time.monotonic() - t0
                cmd = final_cmd["cmd"]
                full_text = outcome.subtitle_committed

                # Handle standalone voice command: 撤销上一句
                if cmd == "undo_last":
                    if outcome.patch.backspaces > 0:
                        send_backspaces(outcome.patch.backspaces)
                        time.sleep(0.015)
                    cur_win = get_frontmost_window_id()
                    if (
                        self._last_injected_len > 0
                        and self._last_injected_len <= 80
                        and (self._last_injected_win is None or cur_win == self._last_injected_win)
                    ):
                        send_backspaces(self._last_injected_len)
                        self._last_injected_len = 0
                        self.logger.info("语音指令触发：已撤销上一句")
                        self.hud.post("info", text="↩️ 已撤销上一句", color="#38bdf8", duration_ms=1500)
                    else:
                        self.hud.post("info", text="↩️ 暂无可撤销的上一句", color="#94a3b8", duration_ms=1500)
                    self._schedule_session_clipboard_restore()
                    return

                # Handle standalone voice command: 发送 (with empty text)
                if cmd == "send" and not full_text.strip():
                    if outcome.patch.backspaces > 0:
                        send_backspaces(outcome.patch.backspaces)
                        time.sleep(0.015)
                    send_enter_key()
                    self._schedule_session_clipboard_restore()
                    self.logger.info("语音指令触发：直接发送")
                    self.hud.post("info", text="↩️ 已执行发送", color="#22c55e", duration_ms=1200)
                    return

                if not full_text.strip() and cmd != "newline":
                    if stream_state.typed_in_segment and len(stream_state.typed_in_segment) <= 16 and not stream_state.window_switched:
                        send_backspaces(len(stream_state.typed_in_segment))
                    self.logger.info("实时识别为空或静音幻觉已过滤 (音频 %.2fs, rms=%.1f)", elapsed, raw_rms)
                    self._schedule_session_clipboard_restore()
                    self.hud.post("info", text="未识别出有效文字", color="#94a3b8", duration_ms=1400)
                    return

                # Optional on-demand Auto AI Polish (runs only when user turned on ai_polish_auto)
                if bool(self.cfg.get("ai_polish_auto", False)) and stream_state.total_typed_chars == 0 and full_text.strip():
                    self.hud.post("info", text="✨ AI 润色中...", color="#f59e0b", duration_ms=6000)
                    polished = self._maybe_ai_polish(full_text)
                    if cmd == "newline" and not polished.endswith("\n"):
                        polished += "\n"
                    full_text = polished
                    from streaming_asr import LivePatch

                    outcome = type(outcome)(
                        subtitle_committed=full_text,
                        subtitle_live="",
                        patch=LivePatch(0, full_text, full_text),
                        sealed_segment_text=full_text,
                        decode_seconds=outcome.decode_seconds,
                    )

                # Smart clipboard fallback if user is NOT in an editable input box (or macOS Accessibility not granted).
                # Skip cross-process AX IPC completely when streaming already typed characters into the input box!
                clipboard_only = False
                ax_ready = True
                if stream_state.total_typed_chars == 0:
                    ax_ready = (not IS_MACOS) or (macos_plat is not None and macos_plat.is_accessibility_trusted(prompt=False))
                    input_state = (
                        detect_focused_input_state()
                        if bool(self.cfg.get("clipboard_fallback_if_no_input", True))
                        else "unknown"
                    )
                    clipboard_only = (not ax_ready) or (input_state == "non_editable")

                if clipboard_only:
                    self._session_prev_clipboard = None
                    self._session_last_clipboard_written = None
                    set_clipboard_text(full_text, transient=False)
                    self._record_history(full_text)
                    reason = "未检测到输入框，已写入剪贴板" if ax_ready else "已写入剪贴板（开辅助功能后可自动上屏）"
                    self.logger.info(
                        "识别完成并自动写入剪贴板 [local-stream/%s] (音频 %.1fs / 尾帧 %.3fs / %d 字): %s",
                        stream_state.live_mode,
                        elapsed,
                        dt,
                        len(full_text),
                        full_text[:60],
                    )
                    play_beep_async(880, 35, bool(self.cfg.get("play_beeps", True)), kind="done")
                    self.hud.post("info", text=f"📋 {reason}", color="#38bdf8", duration_ms=2200)
                    return

                ok = True
                if not outcome.patch.is_noop:
                    if self._session_prev_clipboard is None and bool(self.cfg.get("restore_clipboard", True)) and typing_method == "clipboard":
                        self._session_prev_clipboard = get_clipboard_text()
                    ok = apply_live_patch(
                        outcome.patch.backspaces,
                        outcome.patch.insert_text,
                        typing_method=typing_method,
                    )
                    if ok and outcome.patch.insert_text and typing_method == "clipboard":
                        self._session_last_clipboard_written = outcome.patch.insert_text

                should_send_enter = ok and (bool(self.cfg.get("auto_press_enter", False)) or cmd == "send")
                if should_send_enter:
                    time.sleep(0.06)
                    send_enter_key()

                self._schedule_session_clipboard_restore()
                self._record_history(full_text)
                if ok:
                    self._last_injected_len = len(full_text)
                    self._last_injected_win = get_frontmost_window_id()
                self.logger.info(
                    "实时识别定稿完成 [local-stream/%s] (音频 %.1fs / 尾帧定稿 %.3fs / %d 字 / patch=bs:%d+%d / cmd=%s): %s",
                    stream_state.live_mode,
                    elapsed,
                    dt,
                    len(full_text),
                    outcome.patch.backspaces,
                    len(outcome.patch.insert_text),
                    cmd,
                    full_text[:60],
                )
                play_beep_async(880, 35, bool(self.cfg.get("play_beeps", True)), kind="done")
                if ok:
                    self.hud.post("done", text=full_text.strip() or "↵ 换行")
                else:
                    set_clipboard_text(full_text, transient=False)
                    paste_key = "Cmd+V" if IS_MACOS else "Ctrl+V"
                    self.hud.post("info", text=f"已复制到剪贴板，请 {paste_key}", color="#38bdf8", duration_ms=2000)
                return

            # ---------- Classic Batch / Cloud Fallback Path ----------
            if elapsed < min_dur or not pcm:
                self.logger.info("录音过短 (%.2fs)，忽略", elapsed)
                self._schedule_session_clipboard_restore()
                self.hud.post("hide")
                return
            rms = compute_pcm16_rms(pcm)
            if rms < min_rms:
                self.logger.info("静音/音量过低 (rms=%.1f < %.1f)，跳过识别", rms, min_rms)
                self._schedule_session_clipboard_restore()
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
                    text = self._local_engine.transcribe_pcm16(
                        pcm,
                        sample_rate=sr,
                        enhance_punctuation=bool(self.cfg.get("enhance_tone_punctuation", True)),
                    )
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
            pp = self._postprocess_text(text, is_final=True)
            text = pp.text
            cmd = pp.command

            if cmd == "undo_last":
                cur_win = get_frontmost_window_id()
                if (
                    self._last_injected_len > 0
                    and self._last_injected_len <= 80
                    and (self._last_injected_win is None or cur_win == self._last_injected_win)
                ):
                    send_backspaces(self._last_injected_len)
                    self._last_injected_len = 0
                    self.hud.post("info", text="↩️ 已撤销上一句", color="#38bdf8", duration_ms=1500)
                else:
                    self.hud.post("info", text="↩️ 暂无可撤销的上一句", color="#94a3b8", duration_ms=1500)
                self._schedule_session_clipboard_restore()
                return

            if cmd == "send" and not text.strip():
                send_enter_key()
                self._schedule_session_clipboard_restore()
                self.hud.post("info", text="↩️ 已执行发送", color="#22c55e", duration_ms=1200)
                return

            if not text.strip() and cmd != "newline":
                self.logger.info("SenseVoice (%s) 返回空文本 (%.2fs)", used_engine, dt)
                self._schedule_session_clipboard_restore()
                self.hud.post("info", text="未识别出有效文字", color="#94a3b8", duration_ms=1400)
                return

            if bool(self.cfg.get("ai_polish_auto", False)) and text.strip():
                self.hud.post("info", text="✨ AI 润色中...", color="#f59e0b", duration_ms=6000)
                text = self._maybe_ai_polish(text)
                if cmd == "newline" and not text.endswith("\n"):
                    text += "\n"

            self._record_history(text)
            ax_ready = (not IS_MACOS) or (macos_plat is not None and macos_plat.is_accessibility_trusted(prompt=False))
            input_state = (
                detect_focused_input_state()
                if bool(self.cfg.get("clipboard_fallback_if_no_input", True))
                else "unknown"
            )
            if not ax_ready or input_state == "non_editable":
                self._session_prev_clipboard = None
                self._session_last_clipboard_written = None
                set_clipboard_text(text, transient=False)
                reason = "未检测到输入框，已写入剪贴板" if ax_ready else "已写入剪贴板（开辅助功能后可自动上屏）"
                self.logger.info(
                    "识别完成并自动写入剪贴板 [%s] (音频 %.1fs / 识别 %.3fs / %d 字): %s",
                    used_engine,
                    elapsed,
                    dt,
                    len(text),
                    text[:60],
                )
                play_beep_async(880, 35, bool(self.cfg.get("play_beeps", True)), kind="done")
                self.hud.post("info", text=f"📋 {reason}", color="#38bdf8", duration_ms=2200)
                return

            want_restore = bool(self.cfg.get("restore_clipboard", True)) and typing_method == "clipboard"
            if want_restore and self._session_prev_clipboard is None:
                self._session_prev_clipboard = get_clipboard_text()
            ok = paste_text_to_active_window(
                text,
                auto_press_enter=bool(self.cfg.get("auto_press_enter", False)) or cmd == "send",
                restore_clipboard=False,
                typing_method=typing_method,
            )
            if ok and typing_method == "clipboard":
                self._session_last_clipboard_written = text
            self._schedule_session_clipboard_restore()
            if ok:
                self._last_injected_len = len(text)
                self._last_injected_win = get_frontmost_window_id()
            self.logger.info(
                "识别上屏成功 [%s] (音频 %.1fs / 识别 %.3fs / %d 字 / cmd=%s): %s",
                used_engine,
                elapsed,
                dt,
                len(text),
                cmd,
                text[:60],
            )
            play_beep_async(880, 35, bool(self.cfg.get("play_beeps", True)), kind="done")
            if ok:
                self.hud.post("done", text=text.strip() or "↵ 换行")
            else:
                set_clipboard_text(text, transient=False)
                paste_key = "Cmd+V" if IS_MACOS else "Ctrl+V"
                self.hud.post("info", text=f"已复制到剪贴板，请 {paste_key}", color="#38bdf8", duration_ms=2000)
        except Exception as exc:
            self.logger.exception("语音识别上屏异常: %s", exc)
            self.hud.post("info", text=f"识别失败: {exc}"[:32], color="#ef4444", duration_ms=2500)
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
        Native 30Hz key poller (Win32 GetAsyncKeyState on Windows / Quartz CGEventSourceKeyState on macOS)
        + max-duration watchdog. Zero fragile hook drops!
        """
        max_dur = float(self.cfg.get("max_duration_seconds", 180.0))
        prev_down: dict[str, bool] = {}

        win_tracked_vks: list[tuple[str, int]] = [
            ("caps_lock", VK_CAPITAL),
            ("ctrl_l", VK_LCONTROL),
            ("ctrl_r", VK_RCONTROL),
            ("alt_l", VK_LMENU),
            ("alt_r", VK_RMENU),
            ("space", VK_SPACE),
            ("tilde", VK_OEM_3),
            ("esc", VK_ESCAPE),
        ]
        mac_tracked_vks: list[tuple[str, int]] = []
        if IS_MACOS and macos_plat is not None:
            for name in ("caps_lock", "ctrl_l", "ctrl_r", "alt_l", "alt_r", "cmd_l", "cmd_r", "fn", "space", "tilde", "esc"):
                mac_tracked_vks.append((name, macos_plat.MAC_VK_MAP[name]))

        while not self._stop_event.is_set():
            now = time.monotonic()

            if IS_WINDOWS:
                for kname, vk in win_tracked_vks:
                    down = is_vk_down(vk)
                    was_down = prev_down.get(kname, False)
                    if down != was_down:
                        prev_down[kname] = down
                        if kname == "caps_lock" and now < self._ignore_caps_synthetic_until:
                            continue
                        if down:
                            if kname == "caps_lock" and self.sm.hold_key_name == "caps_lock":
                                self._caps_lock_before_hold = not get_caps_lock_on()
                            action = self.sm.on_key_down(kname, now)
                            if action == "cancel":
                                self._maybe_restore_caps_lock()
                                self.cancel_recording()
                            elif action == "toggle":
                                self.toggle_recording()
                        else:
                            action = self.sm.on_key_up(kname, now)
                            if action == "stop_hold":
                                self._maybe_restore_caps_lock()
                                self.stop_and_transcribe()
                            elif action == "toggle":
                                self.toggle_recording()
                            elif kname == "caps_lock":
                                self._caps_lock_before_hold = None

                if self.sm.hold_armed or self.sm._hold_down_at is not None:
                    win_vk_by_name = dict(win_tracked_vks)
                    hold_vk = win_vk_by_name.get(self.sm.hold_key_name)
                    if hold_vk is not None and any_other_win_vk_down({hold_vk}):
                        self.sm.hold_armed = False
                        self.sm._hold_dirty = True

            elif IS_MACOS and macos_plat is not None:
                if self._mac_tap_active:
                    # Event-driven 0ms path from CGEventTap (handles Apple Silicon Fn/Globe reliably!)
                    try:
                        while True:
                            kname, down, kc, ts = self._mac_key_q.get_nowait()
                            if kname == self.sm.hold_key_name:
                                self.logger.info("macOS CGEventTap 按键: %s %s (kc=%d, pressed=%s)", kname, "DOWN" if down else "UP", kc, sorted(self.sm.pressed))
                            if down:
                                action = self.sm.on_key_down(kname, ts)
                                if action == "cancel":
                                    self.cancel_recording()
                                elif action == "toggle":
                                    self.toggle_recording()
                            else:
                                action = self.sm.on_key_up(kname, ts)
                                if action == "stop_hold":
                                    self.stop_and_transcribe()
                                elif action == "toggle":
                                    self.toggle_recording()
                    except queue.Empty:
                        pass
                else:
                    # Fallback polling if CGEventTap wasn't created yet
                    for kname, vk in mac_tracked_vks:
                        down = macos_plat.is_key_down(vk)
                        was_down = prev_down.get(kname, False)
                        if down != was_down:
                            prev_down[kname] = down
                            if kname == self.sm.hold_key_name:
                                self.logger.info("macOS 轮询按键: %s %s (pressed=%s)", kname, "DOWN" if down else "UP", sorted(self.sm.pressed))
                            if down:
                                action = self.sm.on_key_down(kname, now)
                                if action == "cancel":
                                    self.cancel_recording()
                                elif action == "toggle":
                                    self.toggle_recording()
                            else:
                                action = self.sm.on_key_up(kname, now)
                                if action == "stop_hold":
                                    self.stop_and_transcribe()
                                elif action == "toggle":
                                    self.toggle_recording()

                    if self.sm.hold_armed or self.sm._hold_down_at is not None:
                        hold_kc = macos_plat.MAC_VK_MAP.get(self.sm.hold_key_name)
                        if hold_kc is not None and macos_plat.any_other_key_down({hold_kc}):
                            self.sm.hold_armed = False
                            self.sm._hold_dirty = True

            if not self._is_recording and not self._is_transcribing and self.sm.check_hold_ready(now):
                self.start_recording("hold")
            if self._is_recording and (now - self._rec_started_at) >= max_dur:
                self.logger.warning("达到单次最长录音 %.0fs，自动结束并识别", max_dur)
                self.stop_and_transcribe()
            time.sleep(0.015 if IS_MACOS else 0.030)

    def _start_keyboard_listener(self) -> None:
        if IS_WINDOWS:
            self.logger.info("已启用原生 Win32 GetAsyncKeyState 快捷键监听 (admin=%s)", is_process_admin())
            return
        if IS_MACOS and macos_plat is not None:
            trusted = macos_plat.is_accessibility_trusted(prompt=True)
            im_ok = macos_plat.is_input_monitoring_trusted()
            if not im_ok:
                macos_plat.request_input_monitoring()
            self.logger.info(
                "已启用原生 macOS Quartz + AppKit 快捷键监听 (accessibility=%s, input_monitoring=%s, app=%s)",
                trusted,
                im_ok,
                macos_plat.get_python_app_path(),
            )
            if not trusted or not im_ok:
                self.logger.warning(
                    "macOS 权限尚未全部开启 (辅助功能=%s, 输入监控=%s)！请在系统设置中勾选 %s 后重启。",
                    trusted,
                    im_ok,
                    macos_plat.get_python_app_path(),
                )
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
            action = self.sm.on_key_up(kname, time.monotonic())
            if action == "stop_hold":
                self.stop_and_transcribe()
            elif action == "toggle":
                self.toggle_recording()

        self._kbd_listener = keyboard.Listener(on_press=_on_press, on_release=_on_release)
        self._kbd_listener.daemon = True
        self._kbd_listener.start()

    def _maybe_restore_caps_lock(self) -> None:
        if IS_WINDOWS and self.sm.hold_key_name == "caps_lock" and self._caps_lock_before_hold is not None:
            target = self._caps_lock_before_hold
            self._caps_lock_before_hold = None
            self._ignore_caps_synthetic_until = time.monotonic() + 0.3
            threading.Thread(target=restore_caps_lock_state, args=(target,), daemon=True).start()

    def _start_tray(self) -> None:
        if IS_MACOS:
            # macOS Menu Bar runs natively inside MacNativeHUDAndTray on the main AppKit thread!
            return
        import pystray

        def _make_mode_cb(mode_val: str) -> Any:
            return lambda icon, item: self.set_live_mode(mode_val)

        menu = pystray.Menu(
            pystray.MenuItem("🎙️ 开始 / 停止语音输入 (Alt+~ / Ctrl+Alt+Space)", lambda icon, item: self.toggle_recording(), default=True),
            pystray.MenuItem("⌨️ 单键按住【CapsLock】说话，松开上屏（不改大小写）", None, enabled=False),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem(
                "⚡ 实时模式：逐字边说边写（类微信）",
                _make_mode_cb(LIVE_MODE_DIFF_PATCH),
                checked=lambda item: self.cfg.get("live_mode") == LIVE_MODE_DIFF_PATCH,
                radio=True,
            ),
            pystray.MenuItem(
                "🛡️ 实时模式：稳妥前缀边说边写（零回删）",
                _make_mode_cb(LIVE_MODE_STABLE_PREFIX),
                checked=lambda item: self.cfg.get("live_mode") == LIVE_MODE_STABLE_PREFIX,
                radio=True,
            ),
            pystray.MenuItem(
                "💬 实时模式：仅悬浮字幕 + 松手整句",
                _make_mode_cb(LIVE_MODE_SUBTITLE_ONLY),
                checked=lambda item: self.cfg.get("live_mode") == LIVE_MODE_SUBTITLE_ONLY,
                radio=True,
            ),
            pystray.MenuItem(
                "🚀 经典模式：松手 0.1s 极速整句",
                _make_mode_cb(LIVE_MODE_OFF),
                checked=lambda item: self.cfg.get("live_mode") == LIVE_MODE_OFF,
                radio=True,
            ),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("📋 复制上次识别文本", lambda icon, item: self.copy_last_text()),
            pystray.MenuItem(
                "🕒 最近语音历史（15条）",
                pystray.Menu(
                    lambda: (
                        [
                            pystray.MenuItem(
                                f"{idx + 1}. {(t.replace(chr(10), '↵')[:24] + '…') if len(t) > 25 else t.replace(chr(10), '↵')}",
                                (lambda i: lambda icon, item: self.copy_history_item(i))(idx),
                            )
                            for idx, t in enumerate(self._history[:15])
                        ]
                        or [pystray.MenuItem("（暂无历史记录）", None, enabled=False)]
                    )
                ),
            ),
            pystray.MenuItem("✨ AI 一键润色上次内容 → 剪贴板", lambda icon, item: threading.Thread(target=self.ai_polish_last_text, daemon=True).start()),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem(
                "🧹 口语顺滑（自动去「嗯/呃/那个」）",
                lambda icon, item: self.toggle_fillers(),
                checked=lambda item: bool(self.cfg.get("remove_fillers", True)),
            ),
            pystray.MenuItem(
                "🔤 中英混排自动加空格",
                lambda icon, item: self.toggle_spacing(),
                checked=lambda item: bool(self.cfg.get("cjk_english_spacing", True)),
            ),
            pystray.MenuItem(
                "🗣️ 轻量语音指令（「换行」「发送」「撤销」）",
                lambda icon, item: self.toggle_voice_commands(),
                checked=lambda item: bool(self.cfg.get("voice_commands", True)),
            ),
            pystray.MenuItem(
                "🤖 录音后自动 AI 润色（0 本地负载）",
                lambda icon, item: self.toggle_ai_polish_auto(),
                checked=lambda item: bool(self.cfg.get("ai_polish_auto", False)),
            ),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem(
                "🚀 优先本地 SenseVoice 极速识别 (~0.15s)",
                lambda icon, item: self.toggle_engine(),
                checked=lambda item: str(self.cfg.get("asr_engine", "auto")).lower() != "cloud",
            ),
            pystray.MenuItem(
                "↩️ 上屏后自动按回车发送",
                lambda icon, item: self.toggle_auto_enter(),
                checked=lambda item: bool(self.cfg.get("auto_press_enter", False)),
            ),
            pystray.MenuItem(
                "🔔 录音提示音",
                lambda icon, item: self.toggle_beeps(),
                checked=lambda item: bool(self.cfg.get("play_beeps", True)),
            ),
            pystray.MenuItem("📂 打开日志目录", lambda icon, item: self.open_logs_dir()),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("❌ 退出语音输入", lambda icon, item: self.shutdown()),
        )
        self._tray = pystray.Icon(
            "VoiceReviewVoiceTyper",
            _make_tray_icon_image("#22c55e"),
            "SenseVoice 实时语音输入（按住CapsLock / Alt+~ / Ctrl+Alt+Space）",
            menu,
        )
        threading.Thread(target=self._tray.run, daemon=True).start()

    def shutdown(self) -> None:
        self._stop_event.set()
        if self._stream_stop_evt is not None:
            self._stream_stop_evt.set()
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
            self.logger.info(
                "本地 SenseVoiceSmall ONNX 预热完成 (%.2fs, threads=%d)",
                time.monotonic() - t0,
                self._local_engine.num_threads,
            )
        else:
            self.logger.warning("本地 SenseVoiceSmall 加载失败，将自动降级云端: %s", self._local_engine.load_error)

    def run(self) -> None:
        self.logger.info(
            "SenseVoice 语音输入已启动 (os=%s, trusted/admin=%s, engine=%s, live_mode=%s, local_ready=%s, hold=%s, double_tap=%s)",
            sys.platform,
            is_process_admin(),
            self.cfg.get("asr_engine"),
            self.cfg.get("live_mode"),
            self._local_engine.is_available(),
            self.cfg.get("hold_key"),
            self.cfg.get("double_tap_toggle"),
        )
        threading.Thread(target=self._warmup_local_engine, daemon=True).start()
        self._start_keyboard_listener()
        self._start_tray()
        threading.Thread(target=self._hotkey_watchdog, daemon=True).start()

        mode_tag = "本地实时" if self._local_engine.is_available() else "云端"
        if IS_MACOS:
            if macos_plat is not None and (
                not macos_plat.is_accessibility_trusted(prompt=False)
                or not macos_plat.is_input_monitoring_trusted()
            ):
                ready_msg = "⚠️ 请点状态栏开启【辅助功能 + 输入监控】权限"
                color = "#f59e0b"
            else:
                ready_msg = f"🎙️ 就绪({mode_tag}) · 按住 Fn 说话，松开停止"
                color = "#22c55e"
        else:
            ready_msg = f"🎙️ 就绪({mode_tag}) · 按住 CapsLock 说话，松开停止"
            color = "#22c55e"
        self.hud.post("info", text=ready_msg, color=color, duration_ms=3000)
        self.hud.run_mainloop()


def acquire_single_instance_mutex(name: str = "Global\\VoiceReview_SenseVoiceTyper") -> Any:
    """Prevent duplicate background voice_typer instances on Windows & macOS."""
    if IS_WINDOWS:
        mutex = kernel32.CreateMutexW(None, False, name)
        ERROR_ALREADY_EXISTS = 183
        if kernel32.GetLastError() == ERROR_ALREADY_EXISTS:
            return None
        return mutex
    if IS_MACOS and macos_plat is not None:
        return macos_plat.acquire_macos_lock(LOG_DIR / "voice_typer.lock")
    return True


def run_self_check(cfg: dict[str, Any], logger: logging.Logger) -> int:
    """Verify microphone access, permissions (macOS), and local SenseVoice ONNX latency cleanly."""
    import sounddevice as sd

    print("[1/3] Checking default audio input device...")
    default_in = sd.query_devices(kind="input")
    print(f"      OK: {default_in['name']} (max_in={default_in['max_input_channels']}, default_sr={default_in['default_samplerate']})")

    if IS_MACOS and macos_plat is not None:
        trusted = macos_plat.is_accessibility_trusted(prompt=False)
        print(f"[2/3] Checking macOS Accessibility permission: {'GRANTED' if trusted else 'NOT YET GRANTED (needed for Cmd+V/Backspace injection)'}")
    else:
        print(f"[2/3] Checking platform privileges: admin={is_process_admin()}")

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
        print("[3/3] Loading local SenseVoiceSmall ONNX & benchmarking 0.6s live mic + 3.0s streaming slice...")
        t_load0 = time.monotonic()
        local_eng.ensure_loaded()
        t_load = time.monotonic() - t_load0
        t0 = time.monotonic()
        txt = local_eng.transcribe_pcm16(pcm, sample_rate=sr)
        dt_short = time.monotonic() - t0
        # Also benchmark a 3-second rolling window (typical streaming decode size)
        pcm_3s = pcm * 5
        t1 = time.monotonic()
        local_eng.transcribe_pcm16(pcm_3s, sample_rate=sr)
        dt_3s = time.monotonic() - t1
        print(
            f"      OK [local]: load={t_load:.2f}s, infer_0.6s={dt_short:.3f}s, infer_3.0s={dt_3s:.3f}s "
            f"(mic_rms={rms:.1f}, live_mode={cfg.get('live_mode')}, text={txt!r})"
        )
        logger.info(
            "Self-check passed [local]: device=%s, rms=%.1f, load=%.2fs, infer_0.6s=%.3fs, infer_3.0s=%.3fs",
            default_in["name"],
            rms,
            t_load,
            dt_short,
            dt_3s,
        )
        return 0

    print("[3/3] Local model not found; testing SiliconFlow cloud SenseVoiceSmall API...")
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
    parser = argparse.ArgumentParser(description="跨平台超轻量纯离线 SenseVoice 实时字幕 & 全局快捷键语音输入小工具")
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
