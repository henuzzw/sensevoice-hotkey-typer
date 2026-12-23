from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Any

import httpx

DEFAULT_AI_POLISH_URL = "https://api.siliconflow.cn/v1/chat/completions"
DEFAULT_AI_POLISH_MODEL = "Qwen/Qwen2.5-7B-Instruct"
DEFAULT_AI_POLISH_PROMPT = (
    "你是专业的中文语音口述润色助手。请将用户的口语转写文本润色为自然、简洁、通顺的书面表达："
    "修正明显同音错别字、理顺语序、补全合适标点，但必须严格忠实原意，不要扩写、不要解释、不要加前缀或引号，直接输出润色后的最终正文。"
)

# Sentence-initial spoken fillers (only stripped when followed by pause/comma or clearly pure interjection)
_LEADING_FILLER_RE = re.compile(
    r"^(?:"
    r"(?:嗯+|呃+|额+|啊+|哦+|唔+)[，,、\s]*"
    r"|(?:那个|就是说|然后呢|怎么说呢|其实吧|那什么)[，,、\s]+"
    r")+"
)

# Mid-sentence standalone fillers explicitly bounded by commas/pauses (never touches real words like "打开那个文件")
_MID_FILLER_RE = re.compile(
    r"([，,；;。！？])\s*(?:嗯+|呃+|额+|唔+|那个|就是说|怎么说呢|然后呢)\s*([，,、])"
)
# One-sided punctuation or un-comma'd mid-phrase thinking grunts (e.g. "此外，关于嗯记忆上也更新一下")
_LEFT_PUNCT_GRUNT_RE = re.compile(r"([，,；;。！？])\s*(?:嗯+|唔+|呃+(?!逆))\s*(?=[\u4e00-\u9fff])")
_RIGHT_PUNCT_GRUNT_RE = re.compile(r"(?<=[\u4e00-\u9fff])\s*(?:嗯+|唔+)\s*([，,、])")
_BARE_MID_EN_FILLER_RE = re.compile(r"(?<=[\u4e00-\u9fff])嗯+(?![哼呐啊哦呀吧呢嘛])(?=[\u4e00-\u9fff])")

# Repeated consecutive oral stutters: "就是就是" -> "就是", "那个那个" -> "那个"
_STUTTER_REPEAT_RE = re.compile(r"(就是|然后|但是|所以|因为|其实|如果|我觉得)\1+")

# CJK <-> ASCII Latin/digit Pangu spacing (protects URLs and stays clear of punctuation)
_URL_TOKEN_RE = re.compile(
    r"(https?://[A-Za-z0-9._~:/?#\[\]@!$&'()*+,;=%-]+|www\.[A-Za-z0-9._~:/?#\[\]@!$&'()*+,;=%-]+|[A-Za-z0-9_.+-]+@[A-Za-z0-9-]+\.[A-Za-z0-9.-]+)"
)
_CJK_TO_ASCII_RE = re.compile(r"([\u4e00-\u9fff])([A-Za-z0-9])")
_ASCII_TO_CJK_RE = re.compile(r"([A-Za-z0-9])([\u4e00-\u9fff])")
_MULTISPACE_RE = re.compile(r"[ \t]{2,}")

# Standalone or cleanly paused trailing voice commands (high-precision to prevent false triggers)
_STANDALONE_UNDO_RE = re.compile(r"^(?:撤销上一句|撤回上一句|删掉上一句)[。！？.!?]?$")
_STANDALONE_NEWLINE_RE = re.compile(r"^(?:换行|换一行)[。！？.!?]?$")
_TRAILING_NEWLINE_RE = re.compile(r"[，,。.\s]+(?:换行|换一行)[。！？.!?]?$")
_STANDALONE_SEND_RE = re.compile(r"^(?:发送|直接发送|发送消息|回车发送)[。！？.!?]?$")
_TRAILING_SEND_RE = re.compile(r"[，,。.\s]+(?:直接发送|回车发送|发送消息)[。！？.!?]?$")
# Also allow concise "，发送。" when explicitly separated by comma/period at the end
_TRAILING_SHORT_SEND_RE = re.compile(r"[，,。.\s]+发送[。.]?$")

# Trailing partial holdback pattern so streaming partials ending in "麦克" / "m克" don't flip to "Mac" before "风" arrives
_TRAILING_MAC_PARTIAL_RE = re.compile(r"(?:(?<![麦])麦克|(?<![0-9A-Za-z])[mM]\s*克)$")

# High-precision built-in bilingual tech homophone & casing rules (zero false positives)
_TECH_HOMOPHONE_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    # "麦克" / "m克" -> "Mac", strictly protecting "麦克风" / "麦克白" / "麦克尔" / "麦克斯" / "麦克韦" & numeric units
    (re.compile(r"(?<![麦])麦克(?![风白尔斯韦阿])"), "Mac"),
    (re.compile(r"(?<![0-9A-Za-z])[mM]\s*克(?![风白尔斯韦阿])"), "Mac"),
    (re.compile(r"温斗斯|温都斯|温道斯"), "Windows"),
    (re.compile(r"派森"), "Python"),
    (re.compile(r"吉特哈布|基特哈布|给特哈布"), "GitHub"),
    (re.compile(r"吉特拉布|基特拉布|给特拉布"), "GitLab"),
    (re.compile(r"森斯语音"), "SenseVoice"),
    (re.compile(r"安提格拉维蒂"), "Antigravity"),
    (re.compile(r"(?<![A-Za-z])work\s+tree(?![A-Za-z])", re.IGNORECASE), "worktree"),
    (re.compile(r"(?<![A-Za-z])work\s*吹"), "worktree"),
    (re.compile(r"我可吹"), "worktree"),
    (re.compile(r"(?<![A-Za-z])worker\s+train(?![A-Za-z])", re.IGNORECASE), "worktree"),
    (re.compile(r"(?:铺视|铺设|[pP]\s*制)到(?=远[程端])"), "push 到"),
    (re.compile(r"会画(?=[里中]|的?(?:上下文|日志|历史|记录|窗口|列表|消息|摘要))"), "会话"),
    (re.compile(r"(最后一个|上一个|下一个|新建|切到|打开)(?:会画|绘画)(?=[里中。！？，,\s]|$)"), r"\1会话"),
    (re.compile(r"(当前|本|这个|上个|历史|聊天)绘画(?=的?(?:上下文|日志|历史|记录|窗口|列表|Token|token|消息|摘要))"), r"\1会话"),
    (re.compile(r"绘画(?=的上下文|上下文|[里中]最后一个)"), "会话"),
    (re.compile(r"重事(?=会|逻辑|机制|策略|次数|失败|能力|任务)"), "重试"),
    (re.compile(r"(?:QA|QOA|KOA|QV)\s*(?:分值|分制|分之)"), "QA 分支"),
    (re.compile(r"(?:QOA|KOA|QV)\s*分支"), "QA 分支"),
    (re.compile(r"本分之"), "本分支"),
    (re.compile(r"(?<![A-Za-z])(?:readdis|readies)(?![A-Za-z])", re.IGNORECASE), "Redis"),
    (re.compile(r"(?<![A-Za-z])buUg(?![A-Za-z])"), "bug"),
    (re.compile(r"AIAent|AIA\s*镜态"), "AI Agent"),
    (re.compile(r"(?:不属|不署)(?:预发|浴发)"), "部署预发"),
    (re.compile(r"部署理发机器"), "部署预发机器"),
    (re.compile(r"一发(?=分支|环境|机器)"), "预发"),
    (re.compile(r"(?<![A-Za-z])tage(?=\s*分支)", re.IGNORECASE), "stage"),
    (re.compile(r"神册"), "神策"),
    (re.compile(r"(?<=配置|新增|加个|两个|一个)买点"), "埋点"),
    (re.compile(r"买点(?=给我列|上报|事件|校验|文档|需求)"), "埋点"),
    (re.compile(r"(?<![A-Za-z])ORCHESTRAATTOR(?![A-Za-z])", re.IGNORECASE), "Orchestrator"),
)

_TECH_CASING_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?<![A-Za-z])macos(?![A-Za-z])", re.IGNORECASE), "macOS"),
    (re.compile(r"(?<![A-Za-z])mac(?![A-Za-z])", re.IGNORECASE), "Mac"),
    (re.compile(r"(?<![A-Za-z])ios(?![A-Za-z])", re.IGNORECASE), "iOS"),
    (re.compile(r"(?<![A-Za-z])windows(?![A-Za-z])", re.IGNORECASE), "Windows"),
    (re.compile(r"(?<![A-Za-z])win(?![A-Za-z])(?=\s*(?:系统|电脑|端|版|平台|下|上|10|11))", re.IGNORECASE), "Win"),
    (re.compile(r"(?<![A-Za-z])github(?![A-Za-z])", re.IGNORECASE), "GitHub"),
    (re.compile(r"(?<![A-Za-z])gitlab(?![A-Za-z])", re.IGNORECASE), "GitLab"),
    (re.compile(r"(?<![A-Za-z])python(?![A-Za-z])", re.IGNORECASE), "Python"),
    (re.compile(r"(?<![A-Za-z])api(?![A-Za-z])", re.IGNORECASE), "API"),
    (re.compile(r"(?<![A-Za-z])cpu(?![A-Za-z])", re.IGNORECASE), "CPU"),
    (re.compile(r"(?<![A-Za-z])gpu(?![A-Za-z])", re.IGNORECASE), "GPU"),
    (re.compile(r"(?<![A-Za-z])sql(?![A-Za-z])", re.IGNORECASE), "SQL"),
    (re.compile(r"(?<![A-Za-z])json(?![A-Za-z])", re.IGNORECASE), "JSON"),
    (re.compile(r"(?<![A-Za-z])llm(?![A-Za-z])", re.IGNORECASE), "LLM"),
    (re.compile(r"(?<![A-Za-z])ai(?![A-Za-z])", re.IGNORECASE), "AI"),
    (re.compile(r"(?<![A-Za-z])ui(?![A-Za-z])", re.IGNORECASE), "UI"),
    (re.compile(r"(?<![A-Za-z])pr(?![A-Za-z])", re.IGNORECASE), "PR"),
)


def apply_builtin_tech_glossary(text: str, *, is_final: bool = True) -> str:
    """
    Correct common Chinese-English bilingual tech homophones (e.g. '麦克' -> 'Mac' while preserving '麦克风')
    and normalize standard tech English casing ('win 系统' -> 'Win 系统', 'github' -> 'GitHub').
    During non-final streaming partials (`is_final=False`), holds back replacing a trailing '麦克'
    so '麦克风' never prematurely flips to 'Mac' before the character '风' arrives!
    """
    if not text:
        return ""

    def _fix_segment(seg: str, *, segment_is_tail: bool) -> str:
        s = seg
        for idx, (pat, rep) in enumerate(_TECH_HOMOPHONE_RULES):
            if idx in (0, 1) and not is_final and segment_is_tail:
                # Hold back '麦克' / 'm克' -> 'Mac' if right at the trailing edge of an incomplete partial
                stripped_tail = s.rstrip("。！？.!?,，、；;：: ")
                m_tail = _TRAILING_MAC_PARTIAL_RE.search(stripped_tail)
                if m_tail:
                    prefix_cut = m_tail.start()
                    s = pat.sub(rep, s[:prefix_cut]) + s[prefix_cut:]
                    continue
            s = pat.sub(rep, s)
        for pat, rep in _TECH_CASING_RULES:
            s = pat.sub(rep, s)
        return s

    parts = _URL_TOKEN_RE.split(text)
    out: list[str] = []
    last_idx = len(parts) - 1
    for idx, part in enumerate(parts):
        out.append(part if idx % 2 == 1 else _fix_segment(part, segment_is_tail=(idx == last_idx)))
    return "".join(out)


@dataclass(frozen=True)
class PostprocessResult:
    text: str
    command: str | None = None  # "newline" | "send" | "undo_last" | None


def remove_spoken_fillers(text: str) -> str:
    """
    WeChat-IME style oral smoothing:
    Removes meaningless spoken fillers ("嗯、呃、啊、那个，、就是说，") and stutter repeats
    while strictly preserving meaningful pronouns/phrases like "打开那个文件" or "好啊".
    """
    if not text:
        return ""
    out = text.strip()
    # Keep stripping leading fillers until stable (e.g. "嗯，那个，我觉得..." -> "我觉得...")
    prev = None
    while prev != out:
        prev = out
        out = _LEADING_FILLER_RE.sub("", out).lstrip("，,、 ")
    # Remove comma-bounded and mid-phrase grunt fillers
    prev = None
    while prev != out:
        prev = out
        out = _MID_FILLER_RE.sub(r"\1", out)
        out = _LEFT_PUNCT_GRUNT_RE.sub(r"\1", out)
        out = _RIGHT_PUNCT_GRUNT_RE.sub(r"\1", out)
    out = _BARE_MID_EN_FILLER_RE.sub("", out)
    # Collapse consecutive stutters
    out = _STUTTER_REPEAT_RE.sub(r"\1", out)
    # Remove orphan leading punctuation left behind after cleanup
    out = out.lstrip("，,、 ")
    # Never delete the entire utterance if only punctuation remains (e.g. intentional short reply "嗯。")
    if not out or not any(ch.isalnum() or "\u4e00" <= ch <= "\u9fff" for ch in out):
        return text.strip()
    return out


def apply_custom_replacements(text: str, replacements: dict[str, str] | None) -> str:
    """Apply user-defined hotword / homophone corrections (longest key first, 0ms cost)."""
    if not text or not replacements:
        return text
    pairs = [(str(k), str(v)) for k, v in replacements.items() if k]
    if not pairs:
        return text
    pairs.sort(key=lambda kv: len(kv[0]), reverse=True)
    out = text
    for src, dst in pairs:
        if src.isascii():
            out = re.sub(re.escape(src), lambda _m, rep=dst: rep, out, flags=re.IGNORECASE)
        else:
            out = out.replace(src, dst)
    return out


def format_cjk_english_spacing(text: str) -> str:
    """
    Insert clean Pangu spacing between Chinese characters and English words/numbers
    (e.g. '在Mac上耗时50ms' -> '在 Mac 上耗时 50ms'), while preserving URLs and emails untouched.
    """
    if not text:
        return ""

    def _space_segment(seg: str) -> str:
        s = _CJK_TO_ASCII_RE.sub(r"\1 \2", seg)
        s = _ASCII_TO_CJK_RE.sub(r"\1 \2", s)
        return _MULTISPACE_RE.sub(" ", s)

    parts = _URL_TOKEN_RE.split(text)
    rebuilt: list[str] = []
    for idx, part in enumerate(parts):
        if idx % 2 == 1:
            # URL / email token: keep intact, add clean single space if abutting CJK
            if rebuilt and rebuilt[-1] and "\u4e00" <= rebuilt[-1][-1] <= "\u9fff":
                rebuilt.append(" ")
            rebuilt.append(part)
        else:
            spaced = _space_segment(part)
            if rebuilt and spaced and "\u4e00" <= spaced[0] <= "\u9fff" and idx > 0:
                rebuilt.append(" ")
            rebuilt.append(spaced)
    return _MULTISPACE_RE.sub(" ", "".join(rebuilt)).strip()


def parse_voice_command(text: str, *, enabled: bool = True) -> PostprocessResult:
    """
    High-precision trailing/standalone voice commands (only invoked at finalization/seal):
      - '换行' / '……，换行' -> inserts newline
      - '发送' / '直接发送' / '……，发送。' -> triggers Enter send
      - '撤销上一句' / '撤回上一句' -> undoes last committed utterance
    Ordinary sentences like '我要发送一封邮件' or '帮我换行看看' are NEVER mis-triggered.
    """
    if not text or not enabled:
        return PostprocessResult(text=text, command=None)

    stripped = text.strip()
    if _STANDALONE_UNDO_RE.match(stripped):
        return PostprocessResult(text="", command="undo_last")
    if _STANDALONE_NEWLINE_RE.match(stripped):
        return PostprocessResult(text="\n", command="newline")
    if _STANDALONE_SEND_RE.match(stripped):
        return PostprocessResult(text="", command="send")

    m_nl = _TRAILING_NEWLINE_RE.search(stripped)
    if m_nl:
        body = stripped[: m_nl.start()].rstrip("，, ")
        return PostprocessResult(text=(body + "\n") if body else "\n", command="newline")

    m_send = _TRAILING_SEND_RE.search(stripped) or _TRAILING_SHORT_SEND_RE.search(stripped)
    if m_send:
        body = stripped[: m_send.start()].rstrip("，, ")
        return PostprocessResult(text=body, command="send")

    return PostprocessResult(text=stripped, command=None)


# SenseVoiceSmall silence/breath English hallucinations when language='auto' hits brief noise before/after Chinese
_PHANTOM_PURE_NOISE_RE = re.compile(r"^(?:the|yeah|yep|oh|uh|um|hmm|hm|ah|eh)[.!?,。！？]*$", re.IGNORECASE)
_PHANTOM_PREFIX_NOISE_RE = re.compile(r"^(?:the|yeah|oh|uh|um|hmm)\.\s*(?=[\u4e00-\u9fff])", re.IGNORECASE)
_PHANTOM_SUFFIX_NOISE_RE = re.compile(
    r"(?<=[\u4e00-\u9fff。！？?!])\s*(?:the|yeah|yep|okay|oh|uh|um|hmm)[.!?。！？]*$",
    re.IGNORECASE,
)


def strip_silence_hallucinations(text: str) -> str:
    """Drop SenseVoiceSmall's breath/click English artifacts ('The.', 'Yeah.', '？Yeah.') & bare punctuation."""
    if not text:
        return ""
    s = text.strip()
    if _PHANTOM_PURE_NOISE_RE.match(s):
        return ""
    s = _PHANTOM_PREFIX_NOISE_RE.sub("", s)
    s = _PHANTOM_SUFFIX_NOISE_RE.sub("", s)
    s = s.strip()
    # Reject lone punctuation marks with zero actual letters/digits/Chinese characters (e.g. "." or "。")
    if not any(ch.isalnum() or "\u4e00" <= ch <= "\u9fff" for ch in s):
        return ""
    return s


def postprocess_transcript(
    text: str,
    *,
    remove_fillers: bool = True,
    cjk_spacing: bool = True,
    tech_glossary: bool = True,
    replacements: dict[str, str] | None = None,
    enable_voice_commands: bool = False,
    is_final: bool = False,
) -> PostprocessResult:
    """Unified zero-latency WeChat-IME style text post-processing pipeline."""
    if not text:
        return PostprocessResult(text="", command=None)

    out = strip_silence_hallucinations(text)
    if not out:
        return PostprocessResult(text="", command=None)
    if replacements:
        out = apply_custom_replacements(out, replacements)
    if tech_glossary:
        out = apply_builtin_tech_glossary(out, is_final=is_final)
    if remove_fillers:
        out = remove_spoken_fillers(out)
    if cjk_spacing:
        out = format_cjk_english_spacing(out)
    if is_final and enable_voice_commands:
        return parse_voice_command(out, enabled=True)
    return PostprocessResult(text=out, command=None)


def polish_text_with_ai(
    text: str,
    *,
    api_key: str,
    base_url: str = DEFAULT_AI_POLISH_URL,
    model: str = DEFAULT_AI_POLISH_MODEL,
    system_prompt: str = DEFAULT_AI_POLISH_PROMPT,
    timeout: float = 15.0,
) -> str:
    """
    On-demand zero-local-load AI text polish via OpenAI-compatible Chat Completions API
    (defaults to SiliconFlow free/fast Qwen2.5-7B-Instruct, or works with any OpenAI/Ollama endpoint).
    Uses ZERO idle RAM/CPU on your Mac — only runs when explicitly requested.
    """
    cleaned = text.strip()
    if not cleaned:
        return ""
    is_local_url = "127.0.0.1" in base_url or "localhost" in base_url
    if not api_key and not is_local_url:
        raise RuntimeError("未配置 AI 润色 API Key（可复用 siliconflow_api_key 或设置 ai_polish_api_key）")

    headers = {"Content-Type": "application/json", "Connection": "close"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    payload: dict[str, Any] = {
        "model": model,
        "temperature": 0.2,
        "max_tokens": min(1024, max(128, len(cleaned) * 3)),
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": cleaned},
        ],
    }

    with httpx.Client(
        timeout=httpx.Timeout(timeout, connect=6.0),
        trust_env=False,
        http2=False,
    ) as client:
        resp = client.post(base_url, headers=headers, json=payload)
        resp.raise_for_status()
        data = resp.json()

    choices = data.get("choices") or []
    if not choices:
        raise RuntimeError("AI 润色返回为空")
    content = str((choices[0].get("message") or {}).get("content") or "").strip()
    return content or cleaned
