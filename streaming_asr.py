from __future__ import annotations

import array
import math
import sys
from dataclasses import dataclass, field
from typing import Callable


LIVE_MODE_DIFF_PATCH = "diff_patch"        # 实时字幕 + 逐字边说边写（类微信，可自动修正尾部错字）
LIVE_MODE_STABLE_PREFIX = "stable_prefix"  # 实时字幕 + 稳妥前缀边说边写（零回删，适合终端/编辑器）
LIVE_MODE_SUBTITLE_ONLY = "subtitle_only"  # 仅悬浮窗实时字幕 + 松手整句上屏
LIVE_MODE_OFF = "off"                      # 原版纯离线松手 0.1s 整句上屏

VALID_LIVE_MODES = (
    LIVE_MODE_DIFF_PATCH,
    LIVE_MODE_STABLE_PREFIX,
    LIVE_MODE_SUBTITLE_ONLY,
    LIVE_MODE_OFF,
)

# Trailing punctuation that offline models like SenseVoice frequently append to incomplete chunks.
_TRAILING_UNSTABLE_PUNCT = set("。！？.!?,，、；;：:…~—- \t\r\n")
_SENTENCE_END_PUNCT = set("。！？.!?")


def strip_trailing_unstable_punct(text: str) -> str:
    """Strip unstable trailing punctuation during partial streaming hypotheses to prevent churn."""
    if not text:
        return ""
    end = len(text)
    while end > 0 and text[end - 1] in _TRAILING_UNSTABLE_PUNCT:
        end -= 1
    return text[:end]


def longest_common_prefix_len(a: str, b: str) -> int:
    limit = min(len(a), len(b))
    i = 0
    while i < limit and a[i] == b[i]:
        i += 1
    return i


def compute_pcm16_rms_fast(pcm_bytes: bytes) -> float:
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


def find_quiet_split_valley(
    pcm_bytes: bytes,
    sample_rate: int = 16000,
    search_tail_seconds: float = 0.9,
    frame_ms: int = 60,
) -> tuple[int, float]:
    """
    Find `(byte_offset, min_rms)` of the quietest short frame near the tail of `pcm_bytes`
    so long-utterance splits land cleanly inside a natural breath/pause valley instead of
    chopping right through a multi-character word. Offset is always 2-byte aligned.
    """
    bytes_per_sec = sample_rate * 2
    total_len = len(pcm_bytes) - (len(pcm_bytes) % 2)
    if total_len <= 0:
        return 0, 0.0
    frame_bytes = max(2, int(bytes_per_sec * (frame_ms / 1000.0)))
    frame_bytes -= frame_bytes % 2
    search_bytes = min(total_len, int(bytes_per_sec * search_tail_seconds))
    search_bytes -= search_bytes % 2
    start = max(0, total_len - search_bytes)
    if total_len - start <= frame_bytes:
        return total_len, compute_pcm16_rms_fast(pcm_bytes[start:total_len])

    best_offset = total_len
    best_rms = float("inf")
    pos = start
    while pos + frame_bytes <= total_len:
        rms = compute_pcm16_rms_fast(pcm_bytes[pos : pos + frame_bytes])
        if rms <= best_rms:
            best_rms = rms
            best_offset = pos + (frame_bytes // 2)
            best_offset -= best_offset % 2
        pos += frame_bytes // 2
        pos -= pos % 2
    return best_offset, (0.0 if best_rms == float("inf") else best_rms)


def find_quiet_split_offset(
    pcm_bytes: bytes,
    sample_rate: int = 16000,
    search_tail_seconds: float = 0.9,
    frame_ms: int = 60,
) -> int:
    """Backward-compatible wrapper returning only the 2-byte aligned quietest split offset."""
    offset, _ = find_quiet_split_valley(
        pcm_bytes,
        sample_rate=sample_rate,
        search_tail_seconds=search_tail_seconds,
        frame_ms=frame_ms,
    )
    return offset


@dataclass(frozen=True)
class LivePatch:
    backspaces: int
    insert_text: str
    new_typed: str

    @property
    def is_noop(self) -> bool:
        return self.backspaces == 0 and not self.insert_text


def compute_live_diff(
    already_typed: str,
    target_text: str,
    *,
    max_backspaces: int = 12,
    allow_backspace: bool = True,
) -> LivePatch:
    """
    Compute minimal (backspaces, insert_text) patch to update `already_typed` -> `target_text`.
    Includes safety rails so transient empty/hallucinated decodes never wipe out prior text.
    """
    if target_text == already_typed:
        return LivePatch(0, "", already_typed)

    if not target_text:
        # Never wipe already typed text on a transient blank decode
        return LivePatch(0, "", already_typed)

    if target_text.startswith(already_typed):
        return LivePatch(0, target_text[len(already_typed) :], target_text)

    if not allow_backspace:
        return LivePatch(0, "", already_typed)

    lcp = longest_common_prefix_len(already_typed, target_text)
    backspaces = len(already_typed) - lcp
    if backspaces > max_backspaces:
        # Safety rail: refuse large destructive rewrites mid-sentence
        return LivePatch(0, "", already_typed)

    return LivePatch(backspaces, target_text[lcp:], target_text)


class LocalAgreementTracker:
    """
    Zero-backspace streaming stabilizer (LocalAgreement-2):
    Only commits characters that appear identically in 2 consecutive partial hypotheses,
    holding back trailing punctuation and the very last character to avoid word-boundary flips.
    """

    def __init__(self, holdback_chars: int = 1) -> None:
        self.holdback_chars = max(0, int(holdback_chars))
        self.prev_clean: str = ""
        self.confirmed: str = ""

    def reset(self) -> None:
        self.prev_clean = ""
        self.confirmed = ""

    def update(self, raw_hypothesis: str) -> str:
        clean = strip_trailing_unstable_punct(raw_hypothesis)
        if not clean:
            return ""
        if not self.prev_clean:
            self.prev_clean = clean
            return ""

        lcp = longest_common_prefix_len(self.prev_clean, clean)
        stable_len = max(0, lcp - self.holdback_chars)
        self.prev_clean = clean

        candidate = clean[:stable_len]
        if len(candidate) > len(self.confirmed) and candidate.startswith(self.confirmed):
            delta = candidate[len(self.confirmed) :]
            self.confirmed = candidate
            return delta
        return ""


@dataclass
class StreamStepOutcome:
    """Result emitted by a single streaming poll/finalization step."""

    subtitle_committed: str
    subtitle_live: str
    patch: LivePatch
    sealed_segment_text: str | None = None
    segment_advanced_to_byte: int | None = None
    decode_seconds: float = 0.0


@dataclass
class StreamingSessionState:
    """
    Stateful pseudo-streaming controller for SenseVoiceSmall:
    - Maintains a rolling current-utterance window (`segment_start_byte`) so SenseVoiceSmall
      always decodes a short 0.5-12s slice (~35-90ms on Apple Silicon / modern CPU).
    - Seals segments cleanly on natural silence pauses (`pause_commit_seconds`) or max segment length,
      allowing arbitrarily long dictation with constant low latency and automatic punctuation.
    - Supports 4 modes: `diff_patch`, `stable_prefix`, `subtitle_only`, `off`.
    """

    live_mode: str = LIVE_MODE_DIFF_PATCH
    sample_rate: int = 16000
    min_rms: float = 75.0
    min_stream_seconds: float = 0.35
    pause_commit_seconds: float = 1.20
    max_segment_seconds: float = 14.0
    hard_max_segment_seconds: float = 28.0
    max_live_backspaces: int = 12
    max_final_backspaces: int = 48
    can_inject_live: bool = True
    allow_live_backspaces: bool = True

    segment_start_byte: int = 0
    last_decoded_byte: int = 0
    committed_segments: list[str] = field(default_factory=list)
    unflushed_committed: list[str] = field(default_factory=list)
    typed_in_segment: str = ""
    carried_target_prefix: str = ""
    current_hypothesis: str = ""
    total_typed_chars: int = 0
    has_speech_in_segment: bool = False
    silence_started_at: float | None = None
    window_switched: bool = False
    agreement: LocalAgreementTracker = field(default_factory=lambda: LocalAgreementTracker(holdback_chars=2))

    def committed_text(self) -> str:
        return "".join(self.committed_segments)

    def _is_live_injection_active(self) -> bool:
        return (
            self.can_inject_live
            and not self.window_switched
            and self.live_mode in (LIVE_MODE_DIFF_PATCH, LIVE_MODE_STABLE_PREFIX)
        )

    def reset_for_window_switch(self) -> None:
        """Called if user switched focus to a different app mid-recording; prevents wrong-window backspaces."""
        self.typed_in_segment = ""
        self.agreement.reset()
        self.can_inject_live = False
        self.window_switched = True

    def observe_audio_energy(self, rms: float, now: float) -> None:
        """Track speech vs trailing silence energy in the current rolling segment."""
        speech_thresh = max(25.0, self.min_rms * 0.75)
        silence_thresh = max(18.0, self.min_rms * 0.55)
        if rms >= speech_thresh:
            self.has_speech_in_segment = True
            self.silence_started_at = None
        elif self.has_speech_in_segment and rms < silence_thresh:
            if self.silence_started_at is None:
                self.silence_started_at = now

    def should_seal_on_pause(self, now: float) -> bool:
        if not self.has_speech_in_segment or self.silence_started_at is None:
            return False
        if not self.current_hypothesis:
            return False
        return (now - self.silence_started_at) >= self.pause_commit_seconds

    def process_partial(
        self,
        full_pcm: bytes,
        now: float,
        transcribe_fn: Callable[[bytes, int], str],
        *,
        commit_patch_fn: Callable[[LivePatch], bool] | None = None,
    ) -> StreamStepOutcome | None:
        """
        Inspect new audio in the active segment, decode if enough new speech arrived,
        emit live subtitle update and optional live input-box diff patch, and seal on pause/max-len.
        """
        if self.live_mode == LIVE_MODE_OFF:
            return None

        bytes_per_sec = self.sample_rate * 2
        total_bytes = len(full_pcm) - (len(full_pcm) % 2)
        if total_bytes <= self.segment_start_byte:
            return None

        seg_pcm = full_pcm[self.segment_start_byte : total_bytes]
        seg_seconds = len(seg_pcm) / bytes_per_sec
        if seg_seconds < self.min_stream_seconds:
            return None

        pause_triggered = self.should_seal_on_pause(now)
        soft_split_ready = False
        hard_split_ready = False
        candidate_split_byte = total_bytes
        hard_cap = max(self.max_segment_seconds, self.hard_max_segment_seconds)
        if not pause_triggered and self.has_speech_in_segment and seg_seconds >= self.max_segment_seconds:
            tail_window = 4.0 if seg_seconds >= hard_cap else 2.4
            rel_split, valley_rms = find_quiet_split_valley(
                seg_pcm,
                sample_rate=self.sample_rate,
                search_tail_seconds=tail_window,
            )
            cand_byte = self.segment_start_byte + rel_split
            quiet_ceiling = max(35.0, self.min_rms * 0.85)
            min_seg_bytes = int(bytes_per_sec * 2.5)
            if seg_seconds >= hard_cap:
                hard_split_ready = True
                candidate_split_byte = cand_byte if (cand_byte - self.segment_start_byte) >= min_seg_bytes else total_bytes
            elif valley_rms <= quiet_ceiling and (cand_byte - self.segment_start_byte) >= min_seg_bytes:
                # Only soft-split 14-28s segments when a real quiet breath valley exists (never chop mid-word!)
                soft_split_ready = True
                candidate_split_byte = cand_byte
        max_len_triggered = soft_split_ready or hard_split_ready

        # Skip redundant re-decoding when no speech yet or no meaningful new audio arrived
        min_new_bytes = int(bytes_per_sec * 0.16)
        has_new_audio = (total_bytes - self.last_decoded_byte) >= min_new_bytes
        if not pause_triggered and not max_len_triggered:
            if not self.has_speech_in_segment or not has_new_audio:
                return None

        # Quick energy check on whole segment before invoking ASR
        if compute_pcm16_rms_fast(seg_pcm) < max(20.0, self.min_rms * 0.5):
            return None

        import time

        t0 = time.monotonic()
        raw_seg_text = transcribe_fn(seg_pcm, self.sample_rate).strip()
        dt = time.monotonic() - t0
        self.last_decoded_byte = total_bytes

        if not raw_seg_text:
            if pause_triggered and not self.carried_target_prefix:
                # Silence after non-speech noise: drop noise segment cleanly
                self._advance_segment(total_bytes, sealed_text=None)
            return None

        raw_text = self.carried_target_prefix + raw_seg_text
        self.current_hypothesis = raw_text

        # Decide whether we are sealing this segment right now
        if pause_triggered or max_len_triggered:
            # When live backspaces are forbidden (e.g. holding Fn on macOS), do NOT seal below hard_cap (28s)
            # if the hypothesis diverged from already-typed text — keep the segment open so finalize()
            # reconciles everything cleanly AFTER Fn is released!
            if (
                not hard_split_ready
                and self._is_live_injection_active()
                and not self.allow_live_backspaces
                and self.typed_in_segment
                and not raw_text.startswith(self.typed_in_segment)
            ):
                return StreamStepOutcome(
                    subtitle_committed=self.committed_text(),
                    subtitle_live=raw_text,
                    patch=LivePatch(0, "", self.typed_in_segment),
                    decode_seconds=dt,
                )

            split_byte = total_bytes
            if max_len_triggered and not pause_triggered:
                split_byte = candidate_split_byte
                if split_byte < total_bytes and (split_byte - self.segment_start_byte) >= int(bytes_per_sec * 1.0):
                    # Re-decode exact cut prefix for clean boundary text
                    cut_text = transcribe_fn(full_pcm[self.segment_start_byte : split_byte], self.sample_rate).strip()
                    if cut_text:
                        raw_text = self.carried_target_prefix + cut_text

            was_live = self._is_live_injection_active()
            patch = self._compute_patch_for_text(raw_text, is_final=True)

            if not patch.is_noop and commit_patch_fn is not None:
                if not commit_patch_fn(patch):
                    # Patch was aborted (e.g. user released Fn mid-decode) or failed to paste:
                    # leave segment/typed_in_segment untouched so finalize() flushes 100% cleanly!
                    return None

            # If live injection couldn't reconcile a tail divergence at segment seal (e.g. 28s hard split while
            # holding Fn on Mac, or >max_live_backspaces on Windows), commit ONLY the matched LCP prefix and
            # carry the unreconciled suffix forward into the next segment so zero characters are ever lost!
            if was_live and patch.is_noop and raw_text != self.typed_in_segment:
                lcp = longest_common_prefix_len(self.typed_in_segment, raw_text)
                matched_prefix = raw_text[:lcp]
                leftover_typed = self.typed_in_segment[lcp:]
                leftover_target = raw_text[lcp:]
                if matched_prefix:
                    self.committed_segments.append(matched_prefix)
                self.segment_start_byte = split_byte
                self.last_decoded_byte = split_byte
                self.carried_target_prefix = leftover_target
                self.typed_in_segment = leftover_typed
                self.current_hypothesis = leftover_target
                self.has_speech_in_segment = False
                self.silence_started_at = None
                self.agreement.reset()
                return StreamStepOutcome(
                    subtitle_committed=self.committed_text(),
                    subtitle_live=leftover_target,
                    patch=LivePatch(0, "", leftover_typed),
                    sealed_segment_text=matched_prefix or None,
                    segment_advanced_to_byte=split_byte,
                    decode_seconds=dt,
                )

            self._apply_patch_bookkeeping(patch)
            self._advance_segment(split_byte, sealed_text=raw_text, injected=was_live)
            return StreamStepOutcome(
                subtitle_committed=self.committed_text(),
                subtitle_live="",
                patch=patch,
                sealed_segment_text=raw_text,
                segment_advanced_to_byte=split_byte,
                decode_seconds=dt,
            )

        # Mid-sentence partial update (atomic 2-phase commit: never advance typed_in_segment or
        # LocalAgreementTracker.confirmed unless commit_patch_fn actually pasted the patch!)
        prev_confirmed = self.agreement.confirmed
        patch = self._compute_patch_for_text(raw_text, is_final=False)
        if not patch.is_noop and commit_patch_fn is not None:
            if not commit_patch_fn(patch):
                self.agreement.confirmed = prev_confirmed
                return None
        self._apply_patch_bookkeeping(patch)
        return StreamStepOutcome(
            subtitle_committed=self.committed_text(),
            subtitle_live=raw_text,
            patch=patch,
            decode_seconds=dt,
        )

    def finalize(
        self,
        full_pcm: bytes,
        transcribe_fn: Callable[[bytes, int], str],
    ) -> StreamStepOutcome:
        """
        Finalize any remaining unsealed audio when the user stops recording.
        Guaranteed to return the exact remaining patch needed so the input box matches
        the full polished transcript (including trailing punctuation & ITN).
        """
        import time

        bytes_per_sec = self.sample_rate * 2
        total_bytes = len(full_pcm) - (len(full_pcm) % 2)
        seg_pcm = full_pcm[self.segment_start_byte : total_bytes]
        seg_seconds = len(seg_pcm) / bytes_per_sec

        final_seg_only = ""
        dt = 0.0
        if seg_pcm and seg_seconds >= 0.12 and compute_pcm16_rms_fast(seg_pcm) >= max(18.0, self.min_rms * 0.45):
            decode_pcm = seg_pcm
            if self.last_decoded_byte > self.segment_start_byte and self.current_hypothesis:
                unseen_pcm = full_pcm[self.last_decoded_byte : total_bytes]
                unseen_sec = len(unseen_pcm) / bytes_per_sec
                silence_floor = max(22.0, self.min_rms * 0.60)
                if len(unseen_pcm) == 0 or (
                    unseen_sec <= 0.36 and compute_pcm16_rms_fast(unseen_pcm) < silence_floor
                ):
                    decode_pcm = full_pcm[self.segment_start_byte : self.last_decoded_byte]
            t0 = time.monotonic()
            final_seg_only = transcribe_fn(decode_pcm, self.sample_rate).strip()
            dt = time.monotonic() - t0
        elif self.current_hypothesis:
            if self.carried_target_prefix and self.current_hypothesis.startswith(self.carried_target_prefix):
                final_seg_only = self.current_hypothesis[len(self.carried_target_prefix) :]
            else:
                final_seg_only = self.current_hypothesis

        final_seg_text = (self.carried_target_prefix + final_seg_only) if self.carried_target_prefix else final_seg_only
        self.carried_target_prefix = ""

        pending_prefix = "".join(self.unflushed_committed)
        self.unflushed_committed.clear()

        if final_seg_text or pending_prefix:
            patch = self._compute_final_flush_patch(final_seg_text, pending_prefix=pending_prefix)
            self._apply_patch_bookkeeping(patch)
            self._advance_segment(total_bytes, sealed_text=final_seg_text or None, injected=True)
            return StreamStepOutcome(
                subtitle_committed=self.committed_text(),
                subtitle_live="",
                patch=patch,
                sealed_segment_text=final_seg_text or pending_prefix,
                segment_advanced_to_byte=total_bytes,
                decode_seconds=dt,
            )

        return StreamStepOutcome(
            subtitle_committed=self.committed_text(),
            subtitle_live="",
            patch=LivePatch(0, "", self.typed_in_segment),
            decode_seconds=dt,
        )

    def _compute_patch_for_text(self, raw_text: str, *, is_final: bool) -> LivePatch:
        if not self._is_live_injection_active():
            return LivePatch(0, "", self.typed_in_segment)

        if self.live_mode == LIVE_MODE_DIFF_PATCH:
            target = raw_text if is_final else strip_trailing_unstable_punct(raw_text)
            return compute_live_diff(
                self.typed_in_segment,
                target,
                max_backspaces=self.max_live_backspaces,
                allow_backspace=self.allow_live_backspaces,
            )

        if self.live_mode == LIVE_MODE_STABLE_PREFIX:
            if not is_final:
                delta = self.agreement.update(raw_text)
                if delta:
                    return LivePatch(0, delta, self.typed_in_segment + delta)
                return LivePatch(0, "", self.typed_in_segment)
            # Sealing segment in stable_prefix mode: pure append always safe; NEVER send backspace if forbidden!
            if raw_text.startswith(self.typed_in_segment):
                return LivePatch(0, raw_text[len(self.typed_in_segment) :], raw_text)
            if self.allow_live_backspaces:
                return compute_live_diff(
                    self.typed_in_segment,
                    raw_text,
                    max_backspaces=self.max_live_backspaces,
                    allow_backspace=True,
                )
            return LivePatch(0, "", self.typed_in_segment)

        return LivePatch(0, "", self.typed_in_segment)

    def _compute_final_flush_patch(self, final_seg_text: str, *, pending_prefix: str = "") -> LivePatch:
        """
        Compute the final reconciliation patch when stopping recording (AFTER all modifier keys are released).
        Guarantees the input box converges to match `final_seg_text` (the exact HUD text) cleanly,
        including fixing any 1-24 char mid-sentence homophone/tail revisions in stable_prefix or diff_patch mode!
        """
        if self.window_switched:
            # User clicked into another app mid-speech: only insert the unsealed tail cleanly, zero backspaces!
            tail = pending_prefix + final_seg_text
            return LivePatch(0, tail, final_seg_text)

        if pending_prefix and not self.typed_in_segment:
            return LivePatch(0, pending_prefix + final_seg_text, final_seg_text)

        if not final_seg_text:
            return LivePatch(0, pending_prefix, self.typed_in_segment)

        # Modifiers (including Fn) are 100% released at finalize time -> reconcile exact diff cleanly!
        patch = compute_live_diff(
            self.typed_in_segment,
            final_seg_text,
            max_backspaces=self.max_final_backspaces,
            allow_backspace=True,
        )
        if patch.is_noop and self.typed_in_segment and self.typed_in_segment != final_seg_text:
            # Early char/comma revised beyond max_final_backspaces: anchor on the trailing suffix of
            # typed_in_segment so any remaining untyped tail at the end of final_seg_text is never dropped!
            max_k = min(12, len(self.typed_in_segment))
            for k in range(max_k, 2, -1):
                anchor = self.typed_in_segment[-k:]
                pos = final_seg_text.rfind(anchor)
                if pos != -1 and (pos + k) < len(final_seg_text):
                    tail = final_seg_text[pos + k :]
                    return LivePatch(0, tail, self.typed_in_segment + tail)
        return patch

    def _apply_patch_bookkeeping(self, patch: LivePatch) -> None:
        if not patch.is_noop:
            self.total_typed_chars = max(0, self.total_typed_chars - patch.backspaces) + len(patch.insert_text)
        self.typed_in_segment = patch.new_typed

    def _advance_segment(self, next_start_byte: int, sealed_text: str | None, *, injected: bool = True) -> None:
        if sealed_text:
            self.committed_segments.append(sealed_text)
            if not injected:
                self.unflushed_committed.append(sealed_text)
        self.segment_start_byte = next_start_byte
        self.last_decoded_byte = next_start_byte
        self.typed_in_segment = ""
        self.carried_target_prefix = ""
        self.current_hypothesis = ""
        self.has_speech_in_segment = False
        self.silence_started_at = None
        self.agreement.reset()
