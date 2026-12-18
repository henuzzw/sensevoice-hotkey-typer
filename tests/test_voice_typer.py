from __future__ import annotations

import array
import io
import json
import sys
import wave
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import voice_typer as vt  # noqa: E402


def test_clean_transcript_strips_sensevoice_special_tags() -> None:
    raw = "<|zh|><|NEUTRAL|><|Speech|><|woitn|>  今天下午两点  发版上线。  "
    assert vt.clean_transcript(raw) == "今天下午两点 发版上线。"
    assert vt.clean_transcript("<|nospeech|>") == ""


def test_pcm_rms_and_wav_roundtrip() -> None:
    silent = b"\x00\x00" * 1600
    assert vt.compute_pcm16_rms(silent) == 0.0

    tone = array.array("h", [1000, -1000] * 800).tobytes()
    assert abs(vt.compute_pcm16_rms(tone) - 1000.0) < 1.0

    wav_bytes = vt.pcm_to_wav_bytes(tone, sample_rate=16000, channels=1)
    with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
        assert wf.getnchannels() == 1
        assert wf.getsampwidth() == 2
        assert wf.getframerate() == 16000
        assert wf.getnframes() == 1600


def test_hotkey_hold_caps_lock_and_chord_cancellation() -> None:
    sm = vt.HotkeyStateMachine(hold_key_name="caps_lock", hold_delay=0.25)

    assert sm.on_key_down("caps_lock", 1.0) is None
    assert sm.hold_armed is True
    assert sm.on_key_down("char:c", 1.05) is None
    assert sm.hold_armed is False
    assert sm.check_hold_ready(1.5) is False
    assert sm.on_key_up("char:c") is None
    assert sm.on_key_up("caps_lock") is None

    assert sm.on_key_down("caps_lock", 2.0) is None
    assert sm.check_hold_ready(2.1) is False
    assert sm.check_hold_ready(2.3) is True
    assert sm.recording_mode == "hold"
    assert sm.on_key_up("caps_lock") == "stop_hold"
    assert sm.recording_mode is None


def test_hotkey_toggle_alt_tilde_ctrl_alt_space_and_esc_cancel() -> None:
    sm = vt.HotkeyStateMachine()
    assert sm.on_key_down("alt_l", 0.0) is None
    assert sm.on_key_down("tilde", 0.05) == "toggle"
    assert sm.on_key_down("tilde", 0.1) is None
    assert sm.on_key_up("tilde") is None
    assert sm.on_key_up("alt_l") is None

    assert sm.on_key_down("ctrl_l", 0.5) is None
    assert sm.on_key_down("alt_l", 0.55) is None
    assert sm.on_key_down("space", 0.6) == "toggle"
    assert sm.on_key_down("space", 0.65) is None
    sm.recording_mode = "toggle"
    assert sm.on_key_up("space") is None
    assert sm.on_key_up("alt_l") is None
    assert sm.on_key_up("ctrl_l") is None

    assert sm.on_key_down("esc", 1.0) == "cancel"
    assert sm.recording_mode is None


def test_load_config_from_json_and_env(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("SILICONFLOW_API_KEY", "sk-env-demo")
    typer_cfg = tmp_path / "config.json"
    typer_cfg.write_text(json.dumps({"auto_press_enter": True, "local_num_threads": 6}), encoding="utf-8")

    cfg = vt.load_config(typer_cfg)
    assert cfg["siliconflow_api_key"] == "sk-env-demo"
    assert cfg["auto_press_enter"] is True
    assert cfg["local_num_threads"] == 6
    assert cfg["hold_key"] == "caps_lock"
    assert cfg["asr_engine"] == "auto"


def test_pcm16_to_float32_samples_scaling() -> None:
    raw = array.array("h", [0, 16384, -32768]).tobytes()
    samples = vt.pcm16_to_float32_samples(raw)
    assert len(samples) == 3
    assert abs(float(samples[0]) - 0.0) < 1e-6
    assert abs(float(samples[1]) - 0.5) < 1e-4
    assert abs(float(samples[2]) + 1.0) < 1e-6
