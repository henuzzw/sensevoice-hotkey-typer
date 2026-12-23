from __future__ import annotations

import array
import io
import json
import sys
import wave
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import streaming_asr as sa  # noqa: E402
import text_postprocess as tp  # noqa: E402
import voice_typer as vt  # noqa: E402


def _make_pcm(seconds: float, amplitude: int = 1200, sample_rate: int = 16000) -> bytes:
    n = int(seconds * sample_rate)
    samples = array.array("h", [amplitude if (i % 2 == 0) else -amplitude for i in range(n)])
    return samples.tobytes()


def test_clean_transcript_strips_sensevoice_special_tags() -> None:
    raw = "<|zh|><|NEUTRAL|><|Speech|><|woitn|><||>  今天下午两点  发版上线。  "
    assert vt.clean_transcript(raw) == "今天下午两点 发版上线。"
    assert vt.clean_transcript("<|nospeech|><||>") == ""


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
    assert sm.on_key_up("char:c", 1.55) is None
    assert sm.on_key_up("caps_lock", 1.60) is None

    assert sm.on_key_down("caps_lock", 2.0) is None
    assert sm.check_hold_ready(2.1) is False
    assert sm.check_hold_ready(2.3) is True
    assert sm.recording_mode == "hold"
    assert sm.on_key_up("caps_lock", 2.8) == "stop_hold"
    assert sm.recording_mode is None


def test_hotkey_toggle_alt_tilde_ctrl_alt_space_and_esc_cancel() -> None:
    sm = vt.HotkeyStateMachine()
    assert sm.on_key_down("alt_l", 0.0) is None
    assert sm.on_key_down("tilde", 0.05) == "toggle"
    assert sm.on_key_down("tilde", 0.1) is None
    assert sm.on_key_up("tilde", 0.12) is None
    assert sm.on_key_up("alt_l", 0.15) is None

    assert sm.on_key_down("ctrl_l", 0.5) is None
    assert sm.on_key_down("alt_l", 0.55) is None
    assert sm.on_key_down("space", 0.6) == "toggle"
    assert sm.on_key_down("space", 0.65) is None
    sm.recording_mode = "toggle"
    assert sm.on_key_up("space", 0.7) is None
    assert sm.on_key_up("alt_l", 0.72) is None
    assert sm.on_key_up("ctrl_l", 0.75) is None

    assert sm.on_key_down("esc", 1.0) == "cancel"
    assert sm.recording_mode is None


def test_hotkey_macos_double_tap_right_option_toggle_and_single_tap_stop() -> None:
    sm = vt.HotkeyStateMachine(
        hold_key_name="alt_r",
        hold_delay=0.20,
        double_tap_toggle=True,
        double_tap_window=0.36,
    )
    # Tap 1 (quick)
    assert sm.on_key_down("alt_r", 1.00) is None
    assert sm.on_key_up("alt_r", 1.08) is None
    # Tap 2 (quick, within double-tap window) -> fires 'toggle' on release so modifier is already UP!
    assert sm.on_key_down("alt_r", 1.22) is None
    assert sm.on_key_up("alt_r", 1.30) == "toggle"

    # Simulate app entering toggle mode
    sm.recording_mode = "toggle"

    # Single quick tap of alt_r while in toggle mode stops recording
    assert sm.on_key_down("alt_r", 3.00) is None
    assert sm.on_key_up("alt_r", 3.08) == "toggle"

    # Dirty chord (alt_r + c) should NOT count as a quick tap
    sm.recording_mode = None
    assert sm.on_key_down("alt_r", 5.00) is None
    assert sm.on_key_down("char:c", 5.04) is None
    assert sm.on_key_up("char:c", 5.06) is None
    assert sm.on_key_up("alt_r", 5.10) is None
    assert sm.on_key_down("alt_r", 5.20) is None
    assert sm.on_key_up("alt_r", 5.26) is None  # first clean tap only, no false double-tap


def test_load_config_from_json_and_env(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("SILICONFLOW_API_KEY", "sk-env-demo")
    typer_cfg = tmp_path / "config.json"
    typer_cfg.write_text(
        json.dumps({"auto_press_enter": True, "local_num_threads": 6, "hold_key": "auto"}),
        encoding="utf-8",
    )

    cfg = vt.load_config(typer_cfg)
    assert cfg["siliconflow_api_key"] == "sk-env-demo"
    assert cfg["auto_press_enter"] is True
    assert cfg["local_num_threads"] == 6
    assert cfg["hold_key"] == vt.DEFAULT_HOLD_KEY
    assert cfg["asr_engine"] == "auto"
    assert cfg["live_mode"] == sa.LIVE_MODE_DIFF_PATCH


def test_pcm16_to_float32_samples_scaling() -> None:
    raw = array.array("h", [0, 16384, -32768]).tobytes()
    samples = vt.pcm16_to_float32_samples(raw)
    assert len(samples) == 3
    assert abs(float(samples[0]) - 0.0) < 1e-6
    assert abs(float(samples[1]) - 0.5) < 1e-4
    assert abs(float(samples[2]) + 1.0) < 1e-6


def test_strip_trailing_unstable_punct_preserves_internal_punctuation() -> None:
    assert sa.strip_trailing_unstable_punct("今天天气不错。") == "今天天气不错"
    assert sa.strip_trailing_unstable_punct("今天天气不错，我们去吃饭。 ") == "今天天气不错，我们去吃饭"
    assert sa.strip_trailing_unstable_punct("Hello world!?...") == "Hello world"


def test_compute_live_diff_and_safety_rails() -> None:
    # Pure append
    p1 = sa.compute_live_diff("我觉得", "我觉得今天")
    assert (p1.backspaces, p1.insert_text, p1.new_typed) == (0, "今天", "我觉得今天")

    # Small homophone tail revision ("在座" -> "在做")
    p2 = sa.compute_live_diff("我现在在座", "我现在在做测试")
    assert (p2.backspaces, p2.insert_text, p2.new_typed) == (1, "做测试", "我现在在做测试")

    # Empty decode protection: never erase already typed text
    p3 = sa.compute_live_diff("已经打出来的文字", "")
    assert p3.is_noop and p3.new_typed == "已经打出来的文字"

    # Safety rail: refuse large destructive rewrite > max_backspaces
    p4 = sa.compute_live_diff("这是一段很长很长的已经输入的内容", "完全不同的幻觉文本", max_backspaces=6)
    assert p4.is_noop and p4.new_typed == "这是一段很长很长的已经输入的内容"

    # Zero-backspace mode
    p5 = sa.compute_live_diff("我现在在座", "我现在在做测试", allow_backspace=False)
    assert p5.is_noop


def test_local_agreement_zero_backspace_tracker() -> None:
    tr = sa.LocalAgreementTracker(holdback_chars=1)
    assert tr.update("我觉得。") == ""
    assert tr.update("我觉得今天。") == "我觉"        # LCP='我觉得' (3) - holdback 1 = '我觉'
    assert tr.update("我觉得今天微信。") == "得今"      # LCP='我觉得今天' (5) - holdback 1 = '我觉得今'
    assert tr.update("我觉得今天微信语音。") == "天微"  # LCP='我觉得今天微信' (7) - holdback 1 = '我觉得今天微'
    assert tr.confirmed == "我觉得今天微"


def test_streaming_session_diff_patch_pause_seal_and_finalize() -> None:
    # Simulate 2 sentences separated by a 0.75s pause
    state = sa.StreamingSessionState(
        live_mode=sa.LIVE_MODE_DIFF_PATCH,
        min_rms=75.0,
        pause_commit_seconds=0.65,
        can_inject_live=True,
    )
    scripted = iter([
        "我觉得。",
        "我觉得今天在座。",
        "我觉得今天在做测试。",  # Pause seal -> commits punctuation & advances segment!
        "第二句很流畅。",        # Finalize of 2nd sentence
    ])

    def fake_asr(pcm: bytes, sr: int) -> str:
        return next(scripted)

    # Step 1: 0.5s speech
    pcm = _make_pcm(0.5, amplitude=1500)
    state.observe_audio_energy(1500.0, 0.5)
    out1 = state.process_partial(pcm, 0.5, fake_asr)
    assert out1 is not None
    assert (out1.patch.backspaces, out1.patch.insert_text) == (0, "我觉得")
    assert out1.subtitle_live == "我觉得。"

    # Step 2: 0.9s speech ("今天在座" -> no trailing period churn!)
    pcm += _make_pcm(0.4, amplitude=1500)
    state.observe_audio_energy(1500.0, 0.9)
    out2 = state.process_partial(pcm, 0.9, fake_asr)
    assert out2 is not None
    assert (out2.patch.backspaces, out2.patch.insert_text) == (0, "今天在座")

    # Step 3: 0.75s silence -> seals sentence 1, fixes "座" -> "做测试。"!
    pcm += _make_pcm(0.75, amplitude=0)
    state.observe_audio_energy(0.0, 1.0)
    state.observe_audio_energy(0.0, 1.75)
    out3 = state.process_partial(pcm, 1.75, fake_asr)
    assert out3 is not None
    assert out3.sealed_segment_text == "我觉得今天在做测试。"
    assert (out3.patch.backspaces, out3.patch.insert_text) == (1, "做测试。")
    assert state.typed_in_segment == ""
    assert state.committed_text() == "我觉得今天在做测试。"

    # Step 4: speak sentence 2 and stop immediately
    pcm += _make_pcm(0.6, amplitude=1400)
    state.observe_audio_energy(1400.0, 2.35)
    fin = state.finalize(pcm, fake_asr)
    assert (fin.patch.backspaces, fin.patch.insert_text) == (0, "第二句很流畅。")
    assert fin.subtitle_committed == "我觉得今天在做测试。第二句很流畅。"


def test_streaming_session_subtitle_only_flushes_sealed_segments_on_finalize() -> None:
    state = sa.StreamingSessionState(
        live_mode=sa.LIVE_MODE_SUBTITLE_ONLY,
        min_rms=75.0,
        pause_commit_seconds=0.6,
        can_inject_live=False,
    )
    scripted = iter(["第一句实时字幕。", "第一句实时字幕。"])

    def fake_asr(pcm: bytes, sr: int) -> str:
        return next(scripted)

    pcm = _make_pcm(0.6, amplitude=1500)
    state.observe_audio_energy(1500.0, 0.6)
    out1 = state.process_partial(pcm, 0.6, fake_asr)
    assert out1 is not None and out1.patch.is_noop and out1.subtitle_live == "第一句实时字幕。"

    # Pause seals segment 1 without injecting prematurely
    pcm += _make_pcm(0.7, amplitude=0)
    state.observe_audio_energy(0.0, 0.7)
    state.observe_audio_energy(0.0, 1.4)
    out2 = state.process_partial(pcm, 1.4, fake_asr)
    assert out2 is not None and out2.patch.is_noop
    assert state.unflushed_committed == ["第一句实时字幕。"]

    # User stops during silence -> finalize MUST flush the sealed segment!
    fin = state.finalize(pcm, lambda b, sr: "")
    assert (fin.patch.backspaces, fin.patch.insert_text) == (0, "第一句实时字幕。")
    assert fin.subtitle_committed == "第一句实时字幕。"


def test_find_quiet_split_offset_locates_silence_valley() -> None:
    loud = _make_pcm(1.0, amplitude=2500)
    quiet = _make_pcm(0.2, amplitude=10)
    loud2 = _make_pcm(0.25, amplitude=2500)
    pcm = loud + quiet + loud2
    offset = sa.find_quiet_split_offset(pcm, sample_rate=16000, search_tail_seconds=0.8)
    # Offset must land inside the quiet valley [len(loud), len(loud)+len(quiet)]
    assert len(loud) <= offset <= len(loud) + len(quiet)


def test_polish_transcript_tone_and_punctuation() -> None:
    # Flat-intonation question upgraded to '？'
    txt1, mood1 = vt.polish_transcript_tone("<|zh|><|NEUTRAL|>在Mac上能装吗。")
    assert txt1 == "在Mac上能装吗？" and mood1 == "NEUTRAL"

    txt2, mood2 = vt.polish_transcript_tone("<|zh|><|NEUTRAL|>这个方案行不行。")
    assert txt2 == "这个方案行不行？" and mood2 == "NEUTRAL"

    # Surprised / Angry emotion upgrades trailing '。' to '！'
    txt3, mood3 = vt.polish_transcript_tone("<|zh|><|SURPRISED|>本地推理居然只要四十毫秒。")
    assert txt3 == "本地推理居然只要四十毫秒！" and mood3 == "SURPRISED"

    # Declarative sentences MUST NOT be turned into questions
    txt4, _ = vt.polish_transcript_tone("<|zh|><|NEUTRAL|>好吧，我知道为什么了。")
    assert txt4 == "好吧，我知道为什么了。"

    # Existing question mark preserved even if emotion is SURPRISED
    txt5, _ = vt.polish_transcript_tone("<|zh|><|SURPRISED|>真的可以这么快吗？")
    assert txt5 == "真的可以这么快吗？"


def test_hotkey_macos_fn_hold_and_release() -> None:
    sm = vt.HotkeyStateMachine(hold_key_name="fn", hold_delay=0.20, double_tap_toggle=False)
    assert sm.on_key_down("fn", 1.00) is None
    assert sm.check_hold_ready(1.10) is False
    assert sm.check_hold_ready(1.22) is True
    assert sm.recording_mode == "hold"
    assert sm.on_key_up("fn", 2.50) == "stop_hold"
    assert sm.recording_mode is None

    # Chord Fn + arrow/key cancels voice hold cleanly
    assert sm.on_key_down("fn", 3.00) is None
    assert sm.on_key_down("char:c", 3.05) is None
    assert sm.check_hold_ready(3.50) is False


def test_remove_spoken_fillers_and_preserve_real_words() -> None:
    assert tp.remove_spoken_fillers("嗯，那个，我觉得这个方案不错。") == "我觉得这个方案不错。"
    assert tp.remove_spoken_fillers("呃就是说，明天下午两点开会。") == "明天下午两点开会。"
    assert tp.remove_spoken_fillers("然后呢，我们先把接口，嗯，先联调一下。") == "我们先把接口，先联调一下。"
    assert tp.remove_spoken_fillers("就是就是这样子。") == "就是这样子。"
    # Real demonstrative pronouns & intentional short replies MUST be preserved!
    assert tp.remove_spoken_fillers("请帮我打开那个文件。") == "请帮我打开那个文件。"
    assert tp.remove_spoken_fillers("嗯。") == "嗯。"


def test_custom_replacements_and_cjk_english_spacing() -> None:
    rep = {"森斯语音": "SenseVoice", "安提格拉维蒂": "Antigravity"}
    res = tp.postprocess_transcript(
        "嗯，森斯语音在Mac上耗时50ms，配合安提格拉维蒂用https://github.com/henuzzw很顺滑。",
        remove_fillers=True,
        cjk_spacing=True,
        replacements=rep,
        is_final=True,
    )
    assert res.text == "SenseVoice 在 Mac 上耗时 50ms，配合 Antigravity 用 https://github.com/henuzzw 很顺滑。"
    assert res.command is None


def test_voice_commands_high_precision() -> None:
    # Trailing newline command
    r1 = tp.parse_voice_command("第一点已经完成，换行。")
    assert r1.text == "第一点已经完成\n" and r1.command == "newline"

    # Standalone newline
    r2 = tp.parse_voice_command("换行")
    assert r2.text == "\n" and r2.command == "newline"

    # Trailing send command
    r3 = tp.parse_voice_command("好的收到，直接发送。")
    assert r3.text == "好的收到" and r3.command == "send"

    # Standalone undo command
    r4 = tp.parse_voice_command("撤销上一句。")
    assert r4.text == "" and r4.command == "undo_last"

    # Ordinary sentences containing command keywords MUST NOT trigger!
    r5 = tp.parse_voice_command("我等一下要发送一封邮件给老板。")
    assert r5.text == "我等一下要发送一封邮件给老板。" and r5.command is None

    r6 = tp.parse_voice_command("帮我看看这里需不需要换行显示。")
    assert r6.text == "帮我看看这里需不需要换行显示。" and r6.command is None


def test_save_user_prefs_never_leaks_api_keys(tmp_path: Path) -> None:
    cfg = dict(vt.DEFAULT_SETTINGS)
    cfg["siliconflow_api_key"] = "sk-secret-1"
    cfg["ai_polish_api_key"] = "sk-secret-2"
    cfg["remove_fillers"] = False
    out_path = tmp_path / "config.json"
    vt.save_user_prefs(cfg, out_path)
    saved = json.loads(out_path.read_text(encoding="utf-8"))
    assert "siliconflow_api_key" not in saved
    assert "ai_polish_api_key" not in saved
    assert saved["remove_fillers"] is False


def test_builtin_tech_glossary_fixes_mac_and_win_while_protecting_microphone() -> None:
    res1 = tp.postprocess_transcript("注意要同时兼容麦克和 win 系统。", tech_glossary=True, cjk_spacing=True)
    assert res1.text == "注意要同时兼容 Mac 和 Win 系统。"

    # Must NEVER break "麦克风" or "麦克白"!
    res2 = tp.postprocess_transcript("请检查一下麦克风权限，还有麦克白剧本。", tech_glossary=True, cjk_spacing=True)
    assert res2.text == "请检查一下麦克风权限，还有麦克白剧本。"

    res3 = tp.postprocess_transcript("把代码推到吉特哈布，调一下api接口。", tech_glossary=True, cjk_spacing=True)
    assert res3.text == "把代码推到 GitHub，调一下 API 接口。"

    # Mid-sentence streaming partial ending with "麦克" MUST NOT prematurely turn into "Mac" (might become "麦克风"!)
    res4 = tp.postprocess_transcript("右下角一个小小的麦克。", tech_glossary=True, cjk_spacing=True, is_final=False)
    assert res4.text == "右下角一个小小的麦克。"
    res5 = tp.postprocess_transcript("右下角一个小小的麦克风。", tech_glossary=True, cjk_spacing=True, is_final=True)
    assert res5.text == "右下角一个小小的麦克风。"
    res6 = tp.postprocess_transcript("我要买一台新的麦克。", tech_glossary=True, cjk_spacing=True, is_final=True)
    assert res6.text == "我要买一台新的 Mac。"


def test_load_config_auto_hold_delay_cross_platform(tmp_path: Path) -> None:
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(json.dumps({"hold_key": "auto", "hold_delay_seconds": "auto"}), encoding="utf-8")
    cfg = vt.load_config(cfg_path)
    assert cfg["hold_key"] == vt.DEFAULT_HOLD_KEY
    assert cfg["hold_delay_seconds"] == vt.DEFAULT_HOLD_DELAY


def test_stable_prefix_fn_hold_never_backspaces_during_hold_and_reconciles_exact_hud_on_finalize() -> None:
    """
    Regression test for HUD vs input-box mismatch on last 2-6 characters while holding Fn:
    1. While Fn is held (`allow_live_backspaces=False`), NEVER emit Backspaces (even on pause!).
    2. When Fn is released (`finalize()`), reconcile up to 24 chars so input box matches HUD 100%.
    """
    state = sa.StreamingSessionState(
        live_mode=sa.LIVE_MODE_STABLE_PREFIX,
        min_rms=75.0,
        pause_commit_seconds=1.0,
        can_inject_live=True,
        allow_live_backspaces=False,
    )
    scripted = iter([
        "好像在工具界面显示的文字与实体输入。",
        "好像在工具界面显示的文字与实体输入的文字。",
        "好像在工具界面显示的文字与实际输入的文字。",  # Pause occurs while diverged -> MUST NOT emit Fn+Backspace!
        "好像在工具界面显示的文字与实际输入的文字有一点区别。",  # Finalize after Fn UP -> exact reconciliation!
    ])
    typed_box = ""

    def apply_to_box(patch: sa.LivePatch) -> None:
        nonlocal typed_box
        if patch.backspaces:
            typed_box = typed_box[:-patch.backspaces]
        typed_box += patch.insert_text

    pcm = _make_pcm(0.6, amplitude=1500)
    state.observe_audio_energy(1500.0, 0.6)
    o1 = state.process_partial(pcm, 0.6, lambda b, sr: next(scripted))
    assert o1 is not None and o1.patch.backspaces == 0
    apply_to_box(o1.patch)

    pcm += _make_pcm(0.5, amplitude=1500)
    state.observe_audio_energy(1500.0, 1.1)
    o2 = state.process_partial(pcm, 1.1, lambda b, sr: next(scripted))
    assert o2 is not None and o2.patch.backspaces == 0
    apply_to_box(o2.patch)
    assert "实体" in typed_box  # Mid-speech premature homophone got typed

    # Pause while Fn is STILL held and hypothesis revised "实体" -> "实际": MUST emit 0 backspaces!
    pcm += _make_pcm(1.2, amplitude=0)
    state.observe_audio_energy(0.0, 1.2)
    state.observe_audio_energy(0.0, 2.4)
    o3 = state.process_partial(pcm, 2.4, lambda b, sr: next(scripted))
    assert o3 is not None and o3.patch.backspaces == 0 and o3.sealed_segment_text is None
    apply_to_box(o3.patch)

    # Release Fn -> finalize() reconciles full diff cleanly!
    fin = state.finalize(pcm, lambda b, sr: next(scripted))
    apply_to_box(fin.patch)
    assert typed_box == fin.subtitle_committed == "好像在工具界面显示的文字与实际输入的文字有一点区别。"


def test_strip_silence_hallucinations_removes_phantom_the() -> None:
    assert tp.postprocess_transcript("The.").text == ""
    assert tp.postprocess_transcript("Yeah.").text == ""
    assert tp.postprocess_transcript("Oh.").text == ""
    assert tp.postprocess_transcript(".").text == ""
    assert tp.postprocess_transcript("。").text == ""
    assert tp.postprocess_transcript("The.好像在工具界面显示的文字有一点区别。").text == "好像在工具界面显示的文字有一点区别。"
    assert tp.postprocess_transcript("是否可以简洁一些？Yeah.").text == "是否可以简洁一些？"
    assert tp.postprocess_transcript("打开项目代码浏览能力。Okay.").text == "打开项目代码浏览能力。"
    assert tp.postprocess_transcript("OK,你觉得哪个方案比较好？").text == "OK,你觉得哪个方案比较好？"
    assert tp.postprocess_transcript("The quick brown fox.").text == "The quick brown fox."


def test_stale_pressed_key_never_permanently_blocks_hold_key() -> None:
    sm = vt.HotkeyStateMachine(hold_key_name="fn", hold_delay=0.06)
    # Simulate a leaked/missed keyUp from an old keystroke 5 seconds earlier
    sm.on_key_down("mac_kc:9", 1.0)
    assert "mac_kc:9" in sm.pressed
    # Pressing fn at t=6.0 (> 3.0s stale threshold) purges the leaked key and arms hold-to-talk cleanly!
    sm.on_key_down("fn", 6.0)
    assert sm.hold_armed is True
    assert sm.check_hold_ready(6.08) is True


def test_backend_dev_homophone_glossary_from_real_logs() -> None:
    assert tp.postprocess_transcript("给我拉取最新的 QV 分支，合到 QA 分值。").text == "给我拉取最新的 QA 分支，合到 QA 分支。"
    assert tp.postprocess_transcript("把 master 同步到本分之，部署到 QOA 分之。").text == "把 master 同步到本分支，部署到 QA 分支。"
    assert tp.postprocess_transcript("已发布用的 readdis 和线上用的 readdis 是同一个吗？").text == "已发布用的 Redis 和线上用的 Redis 是同一个吗？"
    assert tp.postprocess_transcript("然后我去不署浴发环境，解释一下 AIA 镜态的影响。").text == "然后我去部署预发环境，解释一下 AI Agent 的影响。"


def test_dec20_log_homophones_and_mid_phrase_en_filler_without_false_positives() -> None:
    # Mid-phrase un-comma'd thinking '嗯' removed, while real '嗯哼' and standalone '嗯。' are preserved
    assert tp.postprocess_transcript("此外，关于嗯记忆上也更新一下。").text == "此外，关于记忆上也更新一下。"
    assert tp.postprocess_transcript("他嗯哼了一声。").text == "他嗯哼了一声。"
    assert tp.postprocess_transcript("嗯。").text == "嗯。"

    # 'm克' -> 'Mac' while protecting numeric '100m' / '500克' and streaming partial 'm克' holdback
    assert tp.postprocess_transcript("是不是 Windows 和 m 克都有该问题。", is_final=True).text == "是不是 Windows 和 Mac 都有该问题。"
    assert tp.postprocess_transcript("右下角小小的m克", is_final=False).text == "右下角小小的 m 克"
    assert tp.postprocess_transcript("跑了100m消耗500克。", is_final=True).text == "跑了 100m 消耗 500 克。"

    # git worktree & git push & retry homophones
    assert tp.postprocess_transcript("建立新的 work tree，不了解 work 吹，在我可吹，有了 worker train。").text == (
        "建立新的 worktree，不了解 worktree，在 worktree，有了 worktree。"
    )
    assert tp.postprocess_transcript("并铺视到远程，提交 p 制到远端。").text == "并 push 到远程，提交 push 到远端。"
    assert tp.postprocess_transcript("重事会造成什么止损吗？").text == "重试会造成什么止损吗？"

    # Chat '会话' fixed in unmistakable session contexts while strictly preserving 'AI 绘画 / 当前绘画的模型'
    assert tp.postprocess_transcript("如何看当前绘画的上下文占用率？").text == "如何看当前会话的上下文占用率？"
    assert tp.postprocess_transcript("这个最后一个会画里也有日志问题，看一下绘画中最后一个报错。").text == (
        "这个最后一个会话里也有日志问题，看一下会话中最后一个报错。"
    )
    assert tp.postprocess_transcript("测试一下 AI 绘画和当前绘画的模型风格。").text == "测试一下 AI 绘画和当前绘画的模型风格。"


def test_long_utterance_soft_split_skips_mid_word_and_carries_diverged_tail_on_hard_split() -> None:
    state = sa.StreamingSessionState(
        live_mode=sa.LIVE_MODE_STABLE_PREFIX,
        min_rms=75.0,
        pause_commit_seconds=1.2,
        max_segment_seconds=4.0,
        hard_max_segment_seconds=8.0,
        can_inject_live=True,
        allow_live_backspaces=False,
    )
    typed_box = ""

    def apply_to_box(patch: sa.LivePatch) -> None:
        nonlocal typed_box
        if patch.backspaces:
            typed_box = typed_box[: -patch.backspaces]
        typed_box += patch.insert_text

    # 1. Continuous loud speech at 5.0s (> soft 4.0s, < hard 8.0s, NO quiet valley): MUST NOT chop mid-word!
    pcm = _make_pcm(2.5, amplitude=1400)
    state.observe_audio_energy(1400.0, 2.5)
    o1 = state.process_partial(pcm, 2.5, lambda b, sr: "前面长句的实体。")
    assert o1 is not None
    apply_to_box(o1.patch)

    pcm += _make_pcm(2.0, amplitude=1400)  # 4.5s continuous loud audio (> soft 4.0s, no pause valley!)
    state.observe_audio_energy(1400.0, 4.5)
    o2 = state.process_partial(pcm, 4.5, lambda b, sr: "前面长句的实体内容。")
    assert o2 is not None
    assert o2.segment_advanced_to_byte is None  # Soft-split refused to chop through loud speech!
    apply_to_box(o2.patch)

    pcm += _make_pcm(1.0, amplitude=1400)  # 5.5s continuous loud audio -> confirms '实体' into typed_box!
    state.observe_audio_energy(1400.0, 5.5)
    o2b = state.process_partial(pcm, 5.5, lambda b, sr: "前面长句的实体内容还在继续。")
    assert o2b is not None and o2b.segment_advanced_to_byte is None
    apply_to_box(o2b.patch)
    assert typed_box.startswith("前面长句的实体")

    # 2. Reach hard ceiling (8.5s) with a brief breath valley while hypothesis revised "实体" -> "实际":
    #    Because Fn is held (`allow_live_backspaces=False`), it commits LCP "前面长句的" and carries "实际..." vs "实体..."!
    pcm += _make_pcm(2.5, amplitude=1400) + _make_pcm(0.5, amplitude=10)
    state.observe_audio_energy(1400.0, 8.0)
    state.observe_audio_energy(10.0, 8.5)
    o3 = state.process_partial(pcm, 8.5, lambda b, sr: "前面长句的实际内容还在继续，")
    assert o3 is not None
    assert o3.segment_advanced_to_byte is not None
    assert o3.patch.backspaces == 0
    apply_to_box(o3.patch)
    assert state.committed_text() == "前面长句的实"
    assert state.carried_target_prefix.startswith("际")

    # 3. Continue speaking Segment 2 and release Fn -> finalize() reconciles the carried divergence 100% cleanly!
    pcm += _make_pcm(1.0, amplitude=1400)
    state.observe_audio_energy(1400.0, 9.5)
    fin = state.finalize(pcm, lambda b, sr: "下半句无缝衔接。")
    apply_to_box(fin.patch)
    assert typed_box == fin.subtitle_committed == "前面长句的实际内容还在继续，下半句无缝衔接。"


def test_silent_tail_finalize_reuses_exact_decoded_pcm_slice_for_zero_cost_cache_hit() -> None:
    state = sa.StreamingSessionState(live_mode=sa.LIVE_MODE_DIFF_PATCH, min_rms=75.0)
    speech_pcm = _make_pcm(1.2, amplitude=1500)
    state.observe_audio_energy(1500.0, 1.2)
    seen_lengths: list[int] = []

    def tracking_asr(b: bytes, sr: int) -> str:
        seen_lengths.append(len(b))
        return "极速松手测试。"

    state.process_partial(speech_pcm, 1.2, tracking_asr)
    # Add 0.20s of quiet finger-release silence (< 0.36s) -> finalize passes exact speech_pcm length!
    full_with_release_silence = speech_pcm + _make_pcm(0.20, amplitude=5)
    state.finalize(full_with_release_silence, tracking_asr)
    assert seen_lengths == [len(speech_pcm), len(speech_pcm)]


def test_hardware_key_state_callback_purges_ghost_keys_immediately() -> None:
    live_down: set[str] = set()
    sm = vt.HotkeyStateMachine(
        hold_key_name="fn",
        hold_delay=0.06,
        is_key_physically_down=lambda k: k in live_down,
    )
    # KeyDown received for W (mac_kc:13), then KeyUp was swallowed by Cmd+W / IME 100ms ago
    live_down.add("mac_kc:13")
    sm.on_key_down("mac_kc:13", 1.00)
    live_down.discard("mac_kc:13")  # Physically released, but no OS KeyUp arrived!

    # User presses Fn just 0.15s later (< 1.8s max_age): hardware callback evicts ghost key immediately!
    live_down.add("fn")
    sm.on_key_down("fn", 1.15)
    assert sm.pressed == {"fn"}
    assert sm.hold_armed is True
    assert sm.check_hold_ready(1.22) is True


def test_clipboard_tuple_inheritance_survives_short_tap_cancel(monkeypatch) -> None:
    fake_cb = {"text": "ORIGINAL_USER_CLIPBOARD"}
    monkeypatch.setattr(vt, "get_clipboard_text", lambda: fake_cb["text"])
    monkeypatch.setattr(vt, "set_clipboard_text", lambda txt, transient=False: fake_cb.__setitem__("text", txt) or True)

    logger = vt.logging.getLogger("test_cb")
    cfg = dict(vt.DEFAULT_SETTINGS)
    cfg["show_hud"] = False
    app = vt.VoiceTyperApp(cfg, logger)

    # Simulate Session 1 having saved ORIGINAL_USER_CLIPBOARD and written "第一句上屏"
    fake_cb["text"] = "第一句上屏"
    app._clipboard_gen = 1
    app._session_prev_clipboard = "ORIGINAL_USER_CLIPBOARD"
    app._session_last_clipboard_written = "第一句上屏"
    app._schedule_session_clipboard_restore()
    assert app._pending_restore_clipboard == ("ORIGINAL_USER_CLIPBOARD", "第一句上屏")

    # Within 0.1s (before 0.45s timer fires), Session 2 starts and immediately cancels/aborts with 0 new writes
    app._clipboard_gen += 1
    app._session_prev_clipboard, app._session_last_clipboard_written = app._pending_restore_clipboard
    # Session 2 aborts ("录音过短") without writing anything new, calling _schedule_session_clipboard_restore()
    app._schedule_session_clipboard_restore()
    assert app._pending_restore_clipboard == ("ORIGINAL_USER_CLIPBOARD", "第一句上屏")
    import time

    time.sleep(0.52)
    assert fake_cb["text"] == "ORIGINAL_USER_CLIPBOARD"


def test_start_recording_times_out_cleanly_when_audio_device_lock_stuck(monkeypatch) -> None:
    import time

    logger = vt.logging.getLogger("test_lock_timeout")
    cfg = dict(vt.DEFAULT_SETTINGS)
    cfg["show_hud"] = False
    cfg["play_beeps"] = False
    app = vt.VoiceTyperApp(cfg, logger)

    posted: list[tuple[str, dict]] = []
    monkeypatch.setattr(app.hud, "post", lambda cmd, **kw: posted.append((cmd, kw)))
    app.sm.recording_mode = "hold"

    # Simulate a wedged audio driver holding _audio_device_lock indefinitely
    app._audio_device_lock.acquire()
    try:
        t0 = time.monotonic()
        app.start_recording("hold")
        elapsed = time.monotonic() - t0
    finally:
        app._audio_device_lock.release()

    assert elapsed < 2.2
    assert app._is_recording is False
    assert app.sm.recording_mode is None
    cmds = [c for c, _ in posted]
    assert "recording" not in cmds
    assert "info" in cmds


def test_start_recording_mic_failure_does_not_self_deadlock_on_clipboard_restore(monkeypatch) -> None:
    fake_cb = {"text": "KEEP_ME"}
    monkeypatch.setattr(vt, "get_clipboard_text", lambda: fake_cb["text"])
    monkeypatch.setattr(vt, "set_clipboard_text", lambda txt, transient=False: fake_cb.__setitem__("text", txt) or True)

    class _FailingStream:
        def __init__(self, *args, **kwargs) -> None:
            pass

        def start(self) -> None:
            raise RuntimeError("simulated mic open error")

        def close(self) -> None:
            pass

    if vt.IS_MACOS and vt.macos_plat is not None:
        monkeypatch.setattr(vt.macos_plat, "MacAudioQueueInputStream", _FailingStream)
    else:
        import sounddevice as sd

        monkeypatch.setattr(sd, "RawInputStream", _FailingStream)

    logger = vt.logging.getLogger("test_mic_fail")
    cfg = dict(vt.DEFAULT_SETTINGS)
    cfg["show_hud"] = False
    cfg["play_beeps"] = False
    app = vt.VoiceTyperApp(cfg, logger)
    app._pending_restore_clipboard = ("KEEP_ME", "OLD_VOICE")
    app.sm.recording_mode = "hold"

    # Previously deadlocked on non-reentrant self._lock inside _schedule_session_clipboard_restore()!
    app.start_recording("hold")
    assert app._is_recording is False
    assert app.sm.recording_mode is None
    assert app._pending_restore_clipboard == ("KEEP_ME", "OLD_VOICE")


def test_macos_audio_queue_input_stream_rapid_start_stop() -> None:
    if sys.platform != "darwin" or vt.macos_plat is None:
        return
    import time

    received = 0

    def _cb(raw: bytes, frames: int, time_info, status) -> None:
        nonlocal received
        received += len(raw)

    for _ in range(5):
        stream = vt.macos_plat.MacAudioQueueInputStream(
            samplerate=16000,
            channels=1,
            blocksize=800,
            callback=_cb,
        )
        stream.start()
        time.sleep(0.06)
        stream.stop()
        stream.close()
    assert received >= 0


def test_aborted_or_failed_partial_patch_never_drops_characters_on_finalize() -> None:
    """
    Regression test for 'HUD shows full text, input box drops middle chunk':
    When Fn/CapsLock is released while process_partial() is mid-decode (commit_patch_fn returns False),
    state.typed_in_segment & LocalAgreementTracker.confirmed MUST stay rolled back so finalize()
    flushes 100% of the remaining text into the input box!
    """
    state = sa.StreamingSessionState(
        live_mode=sa.LIVE_MODE_STABLE_PREFIX,
        min_rms=75.0,
        can_inject_live=True,
        allow_live_backspaces=False,
    )
    typed_box = ""

    def apply_patch(patch: sa.LivePatch) -> bool:
        nonlocal typed_box
        if patch.backspaces:
            typed_box = typed_box[: -patch.backspaces]
        typed_box += patch.insert_text
        return True

    # Partial 1 & 2 succeed while Fn is held -> types "本地" into input box
    pcm = _make_pcm(0.8, amplitude=1400)
    state.observe_audio_energy(1400.0, 0.8)
    state.process_partial(pcm, 0.8, lambda b, sr: "本地如何", commit_patch_fn=apply_patch)

    pcm += _make_pcm(0.6, amplitude=1400)
    state.observe_audio_energy(1400.0, 1.4)
    state.process_partial(pcm, 1.4, lambda b, sr: "本地如何打开", commit_patch_fn=apply_patch)
    assert typed_box == "本地"
    assert state.typed_in_segment == "本地"

    # Partial 3 decodes the rest ("本地如何打开这个文件？"), computes delta "如何打开这个",
    # BUT user released Fn mid-decode so commit_patch_fn returns False (aborted without pasting)!
    pcm += _make_pcm(1.0, amplitude=1400)
    state.observe_audio_energy(1400.0, 2.4)
    aborted = state.process_partial(
        pcm,
        2.4,
        lambda b, sr: "本地如何打开这个文件？",
        commit_patch_fn=lambda p: False,
    )
    assert aborted is None
    assert typed_box == "本地"
    assert state.typed_in_segment == "本地"
    assert state.agreement.confirmed == "本地"

    # Now finalize() runs (even hitting silent-tail cache!) and MUST flush ALL 9 remaining chars!
    fin = state.finalize(pcm + _make_pcm(0.15, amplitude=5), lambda b, sr: "本地如何打开这个文件？")
    apply_patch(fin.patch)
    assert fin.patch.insert_text == "如何打开这个文件？"
    assert typed_box == fin.subtitle_committed == "本地如何打开这个文件？"


def test_finalize_suffix_anchor_preserves_untyped_tail_beyond_max_backspaces() -> None:
    state = sa.StreamingSessionState(
        live_mode=sa.LIVE_MODE_STABLE_PREFIX,
        min_rms=75.0,
        max_final_backspaces=8,
        can_inject_live=True,
    )
    already = "另外再加两个埋点用户从前置节点点击按钮时"
    state.typed_in_segment = already
    state.total_typed_chars = len(already)
    # Early comma inserted at index 2 (18 chars from end > max_final_backspaces=8), plus new ending "，提交任务。"
    target = "另外，再加两个埋点用户从前置节点点击按钮时，提交任务。"
    fin = state.finalize(_make_pcm(1.0, amplitude=1400), lambda b, sr: target)
    assert fin.patch.backspaces == 0
    assert fin.patch.insert_text == "，提交任务。"


def test_dec23_glossary_fixes_without_false_positives() -> None:
    assert tp.postprocess_transcript("把买点给我列一下，我去神册上配置买点。").text == "把埋点给我列一下，我去神策上配置埋点。"
    assert tp.postprocess_transcript("把本分支合并到 tage 分支，本次部署一发分支。").text == "把本分支合并到 stage 分支，本次部署预发分支。"
    assert tp.postprocess_transcript("当前的模式是 ORCHESTRAATTOR。").text == "当前的模式是 Orchestrator。"
    # Preserve real financial '买点' and idiom '一发不可收拾'
    assert tp.postprocess_transcript("现在是股票最佳买点，一发不可收拾。").text == "现在是股票最佳买点，一发不可收拾。"
