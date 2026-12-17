"""Conservative discourse & self-assertion guard for fine-grained activity and emotion observations.

Mirrors ``symptom_guard.py`` ("宁漏勿误"): prevents quoted dialogue, forwarded
jokes/group chats, reported speech, pure questions, negations, hypotheticals,
third-person statements, historical-only mentions, and meta-talk ("记录心情和睡眠的 App")
from creating confirmed self activity or emotion states.
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Tuple

from ..reports import minute_mentions
from .symptom_guard import (
    _HYPOTHETICAL_RE,
    _NON_SELF_SUBJECT_RE,
    _PAST_ONLY_RE,
    _PRESENT_ANCHOR_RE,
    _SPEECH_INTRO_TAIL_RE,
    _message_has_joke_or_forward_frame,
    _split_clauses,
    is_question_clause,
    is_reported_or_joke_clause,
    is_valid_resolve_text,
    strip_quoted_spans,
)

# ---------------------------------------------------------------------------
# Emotion lexicon, valence, intensity & resolution
# ---------------------------------------------------------------------------

VALENCE_NEGATIVE = "negative"
VALENCE_POSITIVE = "positive"
VALENCE_NEUTRAL = "neutral"

INTENSITY_MILD = "mild"
INTENSITY_MODERATE = "moderate"
INTENSITY_HIGH = "high"
VALID_INTENSITIES = {INTENSITY_MILD, INTENSITY_MODERATE, INTENSITY_HIGH}
VALID_VALENCES = {VALENCE_NEGATIVE, VALENCE_POSITIVE, VALENCE_NEUTRAL}

# Canonical emotion valence registry (orthogonal somatic/energy states like
# tired/bored use neutral so they can coexist with happy/sad without superseding).
EMOTION_VALENCE: Dict[str, str] = {
    "anxious": VALENCE_NEGATIVE,
    "stressed": VALENCE_NEGATIVE,
    "frustrated": VALENCE_NEGATIVE,
    "angry": VALENCE_NEGATIVE,
    "sad": VALENCE_NEGATIVE,
    "overwhelmed": VALENCE_NEGATIVE,
    "lonely": VALENCE_NEGATIVE,
    "tired": VALENCE_NEUTRAL,
    "bored": VALENCE_NEUTRAL,
    "happy": VALENCE_POSITIVE,
    "excited": VALENCE_POSITIVE,
    "calm": VALENCE_POSITIVE,
    "relieved": VALENCE_POSITIVE,
}

# Emotions that deserve gentle follow-up when confirmed by the user.
FOLLOWUP_EMOTIONS = frozenset({
    "anxious",
    "stressed",
    "frustrated",
    "angry",
    "sad",
    "overwhelmed",
    "lonely",
    "tired",
})

# Ordered patterns (more specific negative phrases like 不开心 come before 开心).
_EMOTION_PATTERNS: List[Tuple[re.Pattern, str, str]] = [
    (re.compile(r"不开心|心情不好|心情很差|心情差|心情低落|难过|伤心|低落|沮丧|委屈|失落|\bemo\b", re.I), "sad", VALENCE_NEGATIVE),
    (re.compile(r"焦虑|焦躁|忐忑|发慌|心慌慌|好紧张|很紧张|有点紧张|挺紧张|紧张死了|不安"), "anxious", VALENCE_NEGATIVE),
    (re.compile(r"压力山大|压力很大|压力太大|压力大|压力好大|亚历山大|紧绷|喘不过气"), "stressed", VALENCE_NEGATIVE),
    (re.compile(r"烦躁|心烦|烦死了|很烦|好烦|太烦|有点烦|挺烦|憋屈|郁闷|抓狂|窝火|闹心|好烦躁|很烦躁"), "frustrated", VALENCE_NEGATIVE),
    (re.compile(r"生气|气死了|气炸|很气|好气|太气|火大|恼火|愤怒|来气"), "angry", VALENCE_NEGATIVE),
    (re.compile(r"快崩了|崩溃|撑不住|顶不住|心累"), "overwhelmed", VALENCE_NEGATIVE),
    (re.compile(r"好孤单|很孤单|有点孤单|挺孤单|孤单|寂寞"), "lonely", VALENCE_NEGATIVE),
    (re.compile(r"筋疲力尽|累死了|累瘫|好累|很累|太累|有点累|挺累|特别累|超累|疲惫|没电了|乏了|困死了|好困|很困|太困|有点困"), "tired", VALENCE_NEUTRAL),
    (re.compile(r"好无聊|很无聊|太无聊|有点无聊|挺无聊"), "bored", VALENCE_NEUTRAL),
    (re.compile(r"松了口气|松口气|释怀|轻松多了|踏实多了|轻松了"), "relieved", VALENCE_POSITIVE),
    (re.compile(r"心情很好|心情不错|心情好|开心|高兴|愉快|好爽|很爽|超爽|爽死了|美滋滋|欣慰|舒坦"), "happy", VALENCE_POSITIVE),
    (re.compile(r"兴奋|激动|超期待|好期待|很期待"), "excited", VALENCE_POSITIVE),
    (re.compile(r"平静|安心|踏实|很放松|好放松|放松了|舒心"), "calm", VALENCE_POSITIVE),
]

# Explicit emotion resolution / easing patterns.
_EMOTION_RESOLVE_MAP: List[Tuple[str, str]] = [
    ("焦虑", "anxious"),
    ("紧张", "anxious"),
    ("慌", "anxious"),
    ("压力大", "stressed"),
    ("压力", "stressed"),
    ("烦躁", "frustrated"),
    ("烦", "frustrated"),
    ("郁闷", "frustrated"),
    ("生气", "angry"),
    ("气", "angry"),
    ("难过", "sad"),
    ("伤心", "sad"),
    ("低落", "sad"),
    ("委屈", "sad"),
    ("emo", "sad"),
    ("崩溃", "overwhelmed"),
    ("累", "tired"),
    ("困", "tired"),
    ("无聊", "bored"),
    ("孤单", "lonely"),
]
_EMO_WORD_ALT = "|".join(re.escape(w) for w, _ in _EMOTION_RESOLVE_MAP)

_EMOTION_IMPROVING_SPECIFIC = re.compile(
    rf"(?:现在|已经|终于)?(?:没那么|不那么|没之前那么|没刚才那么|少了很多|轻多了)\s*({_EMO_WORD_ALT})了?",
    re.I,
)
_EMOTION_RESOLVED_SPECIFIC = re.compile(
    rf"(?:现在|已经|终于)?(?:不再|没再|不|没)\s*({_EMO_WORD_ALT})了",
    re.I,
)
_EMOTION_IMPROVING_GENERIC = re.compile(
    r"心情好多了|心情好些了|心情好点了|情绪好多了|情绪好点了|好受多了|舒坦多了"
)
_EMOTION_RESOLVED_GENERIC = re.compile(
    r"缓过来了|想通了|想开了|心情平复了|情绪稳住了|情绪平复了|彻底不烦了"
)

# Negation cues blocking active emotion assertion (note: 不开心 is handled as sad, not negation).
_EMOTION_NEGATION_RE = re.compile(
    r"(?:不焦虑|没焦虑|不紧张|没紧张|不慌|没慌|不烦|没烦|不烦躁|没烦躁|"
    r"不生气|没生气|不难过|没难过|不伤心|没伤心|不委屈|没委屈|不累|没累|不困|没困|"
    r"不无聊|没无聊|不孤单|没孤单|不兴奋|不激动|没压力|没有压力|"
    r"一点都不|完全不|根本不|并不|并非|不是|没觉得|不觉得)"
)

# Meta-talk about tracking/recording mood or querying statebar itself.
_EMOTION_META_RE = re.compile(
    r"记录心情|心情记录|情绪记录|心情和睡眠|情绪状态|心情状态|状态里|为什么还有|系统显示|"
    r"\bapp\b|应用|插件|功能|字段|测试一下",
    re.I,
)

# Intensity cues from the user's own words.
_INTENSITY_HIGH_RE = re.compile(
    r"死了|透了|极了|炸了|瘫了|崩了|得不行|得厉害|得要命|山大|筋疲力尽|"
    r"非常|特别|极其|超级|超|太|巨|极度|十分|彻底|严重"
)
_INTENSITY_MILD_RE = re.compile(
    r"有点儿|有点|有些|稍微|略微|一点点|微微|小|略"
)

# General lexical grounding for validator-layer emotion admission.
_GENERAL_EMOTION_LEXICAL_RE = re.compile(
    r"心情|情绪|焦虑|焦躁|紧张|忐忑|发慌|不安|压力|紧绷|喘不过气|"
    r"烦躁|心烦|很烦|好烦|太烦|有点烦|烦死|憋屈|郁闷|抓狂|窝火|闹心|"
    r"生气|气死|气炸|火大|恼火|愤怒|难过|伤心|低落|沮丧|委屈|失落|emo|"
    r"崩溃|撑不住|顶不住|心累|孤单|寂寞|好累|很累|太累|有点累|挺累|累死|累瘫|疲惫|筋疲力尽|没电|乏了|好困|很困|困死|有点困|"
    r"无聊|开心|高兴|愉快|好爽|很爽|爽死|美滋滋|欣慰|舒坦|兴奋|激动|期待|平静|安心|踏实|放松|舒心|松了口气|松口气|释怀|轻松|"
    r"anxious|stressed|frustrated|angry|sad|overwhelmed|lonely|tired|bored|happy|excited|calm|relieved|mood|emotion",
    re.I,
)

# Allowed first-person prefix before an emotion phrase inside a single vetted clause.
_SELF_EMO_PREFIX_RE = re.compile(
    r"^(?:"
    r"哎呀|哎|唉|诶|嗯|啊|呃|哦|哇|哈哈+|呜+|就是|而且|然后|但是|不过|可是|结果|感觉|觉得|搞得|弄得|"
    r"我自己|我|本人|咱|今天|今日|现在|此刻|目前|刚才|刚刚|刚|这会儿|此时|突然|忽然|终于|真是|实在|真的|确实|居然|竟然|"
    r"一早|早上|上午|中午|下午|傍晚|晚上|今晚|夜里|半夜|这几天|最近|一整天|一直|还是|依然|还在|又|开始|"
    r"人|心里|内心|整个人|状态|情绪|心情|稍微|有点儿|有点|有些|非常|特别|超级|极其|太|好|很|挺|真|超|巨|蛮|更|越来越|也|还|就|都|[\s\-·•]"
    r")*$"
)


def emotion_valence(key: str) -> str:
    return EMOTION_VALENCE.get(key, VALENCE_NEUTRAL)


def infer_intensity(text: str) -> str:
    if _INTENSITY_HIGH_RE.search(text or ""):
        return INTENSITY_HIGH
    if _INTENSITY_MILD_RE.search(text or ""):
        return INTENSITY_MILD
    return INTENSITY_MODERATE


def _find_emotion_key_from_word(word: str) -> str:
    w = (word or "").lower()
    for term, key in _EMOTION_RESOLVE_MAP:
        if w == term.lower():
            return key
    return ""


_PARENTING_OBJ_RE = re.compile(r"(?:带|陪|哄|接|送|给|帮)娃")


def _has_non_self_subject(clause: str, *, allow_parenting_object: bool = False) -> bool:
    check = _PARENTING_OBJ_RE.sub("", clause) if allow_parenting_object else clause
    return bool(_NON_SELF_SUBJECT_RE.search(check))


def _valid_clauses(
    text: str,
    *,
    negation_re: Optional[re.Pattern] = None,
    meta_re: Optional[re.Pattern] = None,
    require_self: bool = True,
    allow_parenting_object: bool = False,
) -> List[str]:
    if not text or not text.strip():
        return []
    unquoted = strip_quoted_spans(text)
    if not unquoted.strip():
        return []
    raw_clauses = _split_clauses(unquoted)
    valid: List[str] = []
    prev_introduced_speech = False
    for clause in raw_clauses:
        introduces_next = bool(_SPEECH_INTRO_TAIL_RE.search(clause)) or bool(
            re.search(r"(?:转发|群聊|段子|笑话)\s*[:：]?", clause)
        )
        blocked = (
            prev_introduced_speech
            or is_reported_or_joke_clause(clause)
            or is_question_clause(clause)
            or bool(_HYPOTHETICAL_RE.search(clause))
            or bool(negation_re and negation_re.search(clause))
            or bool(meta_re and meta_re.search(clause))
        )
        if not blocked and _PAST_ONLY_RE.search(clause) and not _PRESENT_ANCHOR_RE.search(clause):
            blocked = True
        if not blocked and require_self and _has_non_self_subject(clause, allow_parenting_object=allow_parenting_object):
            blocked = True
        if not blocked:
            valid.append(clause)
        prev_introduced_speech = introduces_next
    return valid


def extract_self_emotion_resolutions(text: str) -> List[Tuple[str, str]]:
    """Extract explicit emotion easing/resolution statements as (key, 'improving'|'resolved')."""
    if not text or not text.strip():
        return []
    clauses = _valid_clauses(text, negation_re=None, meta_re=_EMOTION_META_RE, require_self=True)
    if _message_has_joke_or_forward_frame(text):
        clauses = [c for c in clauses if "我" in c and _PRESENT_ANCHOR_RE.search(c)]
    found: List[Tuple[str, str]] = []
    seen = set()
    for clause in clauses:
        for m in _EMOTION_IMPROVING_SPECIFIC.finditer(clause):
            key = _find_emotion_key_from_word(m.group(1))
            if key and (key, "improving") not in seen:
                seen.add((key, "improving"))
                found.append((key, "improving"))
        for m in _EMOTION_RESOLVED_SPECIFIC.finditer(clause):
            key = _find_emotion_key_from_word(m.group(1))
            if key and (key, "resolved") not in seen and (key, "improving") not in seen:
                seen.add((key, "resolved"))
                found.append((key, "resolved"))
        if _EMOTION_IMPROVING_GENERIC.search(clause) and ("", "improving") not in seen:
            seen.add(("", "improving"))
            found.append(("", "improving"))
        elif _EMOTION_RESOLVED_GENERIC.search(clause) and ("", "resolved") not in seen:
            seen.add(("", "resolved"))
            found.append(("", "resolved"))
    return found


def extract_self_emotions(text: str) -> List[Tuple[str, str, Dict[str, Any]]]:
    """Extract high-confidence first-person current self emotions.

    Returns list of ``(key, value_intensity, details_dict)``.
    """
    if not text or not text.strip():
        return []
    clauses = _valid_clauses(
        text,
        negation_re=_EMOTION_NEGATION_RE,
        meta_re=_EMOTION_META_RE,
        require_self=True,
    )
    if _message_has_joke_or_forward_frame(text):
        clauses = [c for c in clauses if "我" in c and _PRESENT_ANCHOR_RE.search(c)]

    resolved_keys = {k for k, _ in extract_self_emotion_resolutions(text) if k}
    found: List[Tuple[str, str, Dict[str, Any]]] = []
    seen_keys = set()
    for clause in clauses:
        # Skip clauses that are purely reporting emotion easing/resolution.
        if (
            _EMOTION_IMPROVING_SPECIFIC.search(clause)
            or _EMOTION_RESOLVED_SPECIFIC.search(clause)
            or _EMOTION_IMPROVING_GENERIC.search(clause)
            or _EMOTION_RESOLVED_GENERIC.search(clause)
        ):
            continue
        masked = clause
        for pat, key, valence in _EMOTION_PATTERNS:
            m = pat.search(masked)
            if not m:
                continue
            prefix = masked[: m.start()].strip()
            if not _SELF_EMO_PREFIX_RE.match(prefix):
                continue
            if key in seen_keys or key in resolved_keys:
                masked = masked[: m.start()] + " " * (m.end() - m.start()) + masked[m.end():]
                continue
            intensity = infer_intensity(clause)
            seen_keys.add(key)
            found.append(
                (
                    key,
                    intensity,
                    {"intensity": intensity, "valence": valence},
                )
            )
            masked = masked[: m.start()] + " " * (m.end() - m.start()) + masked[m.end():]
    return found


# Key-specific lexical patterns for validator-layer emotion admission ("严进宽出").
# Each canonical emotion key requires lexical evidence matching THAT specific emotion
# (e.g. "今天挺开心的" must never admit "sad" or "anxious").
_EMOTION_VALIDATOR_PATTERNS: Dict[str, re.Pattern] = {
    "sad": re.compile(r"不开心|心情不好|心情很差|心情差|心情低落|难过|伤心|低落|沮丧|委屈|失落|\b(?:emo|sad|depressed|down)\b", re.I),
    "anxious": re.compile(r"焦虑|焦躁|忐忑|发慌|心慌|紧张|不安|\b(?:anxious|anxiety|nervous)\b", re.I),
    "stressed": re.compile(r"压力|亚历山大|紧绷|喘不过气|\bstress(?:ed)?\b", re.I),
    "frustrated": re.compile(r"烦躁|心烦|烦死|很烦|好烦|太烦|有点烦|挺烦|憋屈|郁闷|抓狂|窝火|闹心|\bfrustrat(?:ed|ing)\b", re.I),
    "angry": re.compile(r"生气|气死|气炸|很气|好气|太气|火大|恼火|愤怒|来气|\bangry\b|\bfurious\b", re.I),
    "overwhelmed": re.compile(r"快崩了|崩溃|撑不住|顶不住|心累|\boverwhelmed\b", re.I),
    "lonely": re.compile(r"孤单|寂寞|\blonely\b", re.I),
    "tired": re.compile(r"筋疲力尽|累死|累瘫|好累|很累|太累|有点累|挺累|特别累|超累|疲惫|疲倦|没电了|乏了|困死|好困|很困|太困|有点困|\b(?:tired|exhausted|sleepy)\b", re.I),
    "bored": re.compile(r"无聊|\bbored\b", re.I),
    "relieved": re.compile(r"松了口气|松口气|释怀|轻松多了|踏实多了|轻松了|\brelieved\b", re.I),
    "happy": re.compile(r"心情很好|心情不错|心情好|开心|高兴|愉快|好爽|很爽|超爽|爽死|美滋滋|欣慰|舒坦|\b(?:happy|glad|joyful)\b", re.I),
    "excited": re.compile(r"兴奋|激动|超期待|好期待|很期待|\bexcited\b", re.I),
    "calm": re.compile(r"平静|安心|踏实|放松|舒心|\b(?:calm|relaxed|peaceful)\b", re.I),
}
_UNHAPPY_MASK_RE = re.compile(r"不开心|不高兴|不愉快")


def validate_emotion_admission(
    source_text: str,
    *,
    key: str = "",
    value: str = "",
    is_resolve: bool = False,
) -> bool:
    """Conservative admission gate for emotion observations (validator layer).

    Requires lexical grounding for the SPECIFIC proposed emotion key ("严进宽出").
    """
    if not source_text or not source_text.strip():
        return False
    if is_resolve or value in ("improving", "resolved"):
        return is_valid_resolve_text(source_text) and not _EMOTION_META_RE.search(source_text)
    if _message_has_joke_or_forward_frame(source_text):
        clauses = [
            c
            for c in _valid_clauses(
                source_text,
                negation_re=_EMOTION_NEGATION_RE,
                meta_re=_EMOTION_META_RE,
                require_self=True,
            )
            if "我" in c and _PRESENT_ANCHOR_RE.search(c)
        ]
    else:
        clauses = _valid_clauses(
            source_text,
            negation_re=_EMOTION_NEGATION_RE,
            meta_re=_EMOTION_META_RE,
            require_self=True,
        )
    if not clauses:
        return False
    norm_key = (key or "").strip().lower()
    # Reject if the user explicitly negated/resolved this exact emotion key.
    if norm_key and any(k == norm_key for k, _ in extract_self_emotion_resolutions(source_text)):
        return False
    if norm_key in _EMOTION_VALIDATOR_PATTERNS:
        pat = _EMOTION_VALIDATOR_PATTERNS[norm_key]
        for clause in clauses:
            check_clause = _UNHAPPY_MASK_RE.sub(" ", clause) if norm_key == "happy" else clause
            if pat.search(check_clause):
                return True
        return False
    if not norm_key:
        return any(_GENERAL_EMOTION_LEXICAL_RE.search(c) for c in clauses)
    # Unknown emotion key: require explicit key word grounding in a vetted clause.
    tokens = [t for t in re.split(r"[^a-z0-9]+", norm_key) if len(t) >= 3]
    if not tokens:
        return False
    return any(
        all(re.search(rf"\b{re.escape(tok)}\b", c, re.I) for tok in tokens)
        for c in clauses
    )


def build_emotion_details(raw: Dict[str, Any], source_text: str, key: str) -> Dict[str, Any]:
    """Normalize structured fine-grained emotion metadata from a host/LLM item."""
    raw_details = raw.get("details") if isinstance(raw.get("details"), dict) else {}
    intensity = str(
        raw.get("intensity") or raw_details.get("intensity") or ""
    ).strip().lower()
    if intensity not in VALID_INTENSITIES:
        val_low = str(raw.get("value") or "").strip().lower()
        if val_low in VALID_INTENSITIES:
            intensity = val_low
        else:
            intensity = infer_intensity(source_text)

    valence = str(
        raw.get("valence") or raw_details.get("valence") or ""
    ).strip().lower()
    if valence not in VALID_VALENCES:
        valence = emotion_valence(key)

    details: Dict[str, Any] = {"intensity": intensity, "valence": valence}
    trigger = str(
        raw.get("trigger") or raw_details.get("trigger") or raw.get("detail") or raw_details.get("detail") or ""
    ).strip()[:80]
    if trigger:
        details["trigger"] = trigger
    return details


# ---------------------------------------------------------------------------
# Activity lexicon, phase (in_progress vs completed) & guard
# ---------------------------------------------------------------------------

ACTIVITY_PHASE_ACTIVE = "in_progress"
ACTIVITY_PHASE_COMPLETED = "completed"
_COMPLETED_VALUES = frozenset({"", "completed", "done", "finished", "taken"})
_ACTIVE_VALUES = frozenset({"active", "in_progress", "ongoing", "started", "doing"})

# Canonical Chinese activity terms -> slug.
ACTIVITY_LEXICON: List[Tuple[str, str]] = [
    ("视频会议", "meeting"),
    ("开会", "meeting"),
    ("例会", "meeting"),
    ("写代码", "coding"),
    ("敲代码", "coding"),
    ("改代码", "coding"),
    ("调试", "coding"),
    ("写方案", "work"),
    ("写文档", "work"),
    ("写报告", "work"),
    ("工作", "work"),
    ("办公", "work"),
    ("加班", "overtime_work"),
    ("开车", "driving"),
    ("通勤", "commuting"),
    ("坐地铁", "commuting"),
    ("吃早饭", "meal"),
    ("吃午饭", "meal"),
    ("吃晚饭", "meal"),
    ("吃宵夜", "meal"),
    ("吃饭", "meal"),
    ("做饭", "cooking"),
    ("炒菜", "cooking"),
    ("游泳", "swimming"),
    ("跑步", "running"),
    ("健身", "gym"),
    ("看书", "reading"),
    ("学习", "studying"),
    ("上课", "studying"),
    ("写书法", "calligraphy"),
    ("练字", "calligraphy"),
    ("带娃", "parenting"),
    ("陪娃", "parenting"),
    ("哄娃", "parenting"),
    ("逛街", "shopping"),
    ("买菜", "shopping"),
    ("看电影", "watching"),
    ("看剧", "watching"),
    ("出差", "business_trip"),
    ("做家务", "housework"),
    ("打扫", "housework"),
]

_ACT_ALT = "|".join(re.escape(w) for w, _ in ACTIVITY_LEXICON)
_ACT_SUFFIX_TERMS = "开会|加班|开车|通勤|出差|上课|健身|游泳|跑步|做饭|带娃|陪娃|写代码|工作"

_ACTIVITY_ONGOING_PREFIX_RE = re.compile(
    rf"(?:正在|正|在)(?:忙着)?({_ACT_ALT})"
)
_ACTIVITY_ONGOING_SUFFIX_RE = re.compile(
    rf"({_ACT_SUFFIX_TERMS})中(?=$|[，,。！!；;\s])"
)

_ACTIVITY_DONE_MAP: List[Tuple[str, str]] = [
    ("开完会", "meeting"),
    ("写完代码", "coding"),
    ("写完方案", "work"),
    ("写完文档", "work"),
    ("忙完工作", "work"),
    ("加完班", "overtime_work"),
    ("吃完早饭", "meal"),
    ("吃完午饭", "meal"),
    ("吃完晚饭", "meal"),
    ("吃完饭", "meal"),
    ("做完饭", "cooking"),
    ("游完泳", "swimming"),
    ("跑完步", "running"),
    ("健完身", "gym"),
    ("上完课", "studying"),
    ("看完书", "reading"),
    ("练完字", "calligraphy"),
    ("写完书法", "calligraphy"),
    ("带完娃", "parenting"),
    ("哄完娃", "parenting"),
    ("买完菜", "shopping"),
    ("看完电影", "watching"),
    ("出完差", "business_trip"),
]
_ACT_DONE_ALT = "|".join(re.escape(w) for w, _ in _ACTIVITY_DONE_MAP)
_ACTIVITY_DONE_RE = re.compile(rf"(?:刚|刚才|刚刚|已经|终于)?({_ACT_DONE_ALT})了?")

_ACTIVITY_NEGATION_RE = re.compile(
    r"(?:没在|不在|没有在|还没|没去|没开|没写|没吃|没做|没跑|没游|别|不要|不想|不去|取消)"
)
_ACTIVITY_FUTURE_RE = re.compile(
    r"(?:打算|计划|准备|一会儿|等下|等会|待会|晚点|明天|后天|下周|周末|待会儿|要去|准备去|想去)"
)
_ACTIVITY_META_RE = re.compile(
    r"记录|状态里|为什么还有|系统显示|\bapp\b|功能|字段",
    re.I,
)
_SELF_ACT_PREFIX_RE = re.compile(
    r"^(?:"
    r"嗯|啊|哦|就是|然后|但是|不过|可是|"
    r"我自己|我|本人|咱|今天|今日|现在|此刻|目前|刚才|刚刚|刚|这会儿|此时|已经|还在|一直|又|刚好|正好|也|还|就|都|先|[\s\-·•]"
    r")*$"
)


def _find_activity_key(phrase: str) -> str:
    for w, k in ACTIVITY_LEXICON:
        if phrase == w:
            return k
    for w, k in _ACTIVITY_DONE_MAP:
        if phrase == w:
            return k
    return ""


def is_completed_activity_value(value: str, details: Optional[Dict[str, Any]] = None) -> bool:
    """True when an activity observation represents a completed activity (vs ongoing)."""
    if isinstance(details, dict):
        phase = str(details.get("phase") or "").strip().lower()
        if phase == ACTIVITY_PHASE_COMPLETED:
            return True
        if phase == ACTIVITY_PHASE_ACTIVE:
            return False
    low = (value or "").strip().lower()
    if low in _COMPLETED_VALUES:
        return True
    if low.startswith(("completed:", "done:", "finished:")):
        return True
    if low in _ACTIVE_VALUES or low.startswith(("active:", "in_progress:", "ongoing:")):
        return False
    # Any descriptive value not marked active/in_progress defaults to in_progress
    # only if explicitly ongoing; otherwise stay conservative? No: if value is a
    # rich ongoing description like "coding statebar", treat as in_progress unless
    # it uses a completion word.
    return False


def extract_self_activities(text: str) -> List[Tuple[str, str, Dict[str, Any]]]:
    """Extract high-confidence first-person ongoing or just-completed activities.

    Returns list of ``(key, value, details_dict)``.
    """
    if not text or not text.strip():
        return []
    clauses = _valid_clauses(
        text,
        negation_re=_ACTIVITY_NEGATION_RE,
        meta_re=_ACTIVITY_META_RE,
        require_self=True,
        allow_parenting_object=True,
    )
    if _message_has_joke_or_forward_frame(text):
        clauses = [c for c in clauses if "我" in c and _PRESENT_ANCHOR_RE.search(c)]

    found: List[Tuple[str, str, Dict[str, Any]]] = []
    seen_keys = set()
    all_valid_text = "，".join(clauses)
    for clause in clauses:
        # Just-completed first ("刚开完会了" wins over any embedded word)
        m_done = _ACTIVITY_DONE_RE.search(clause)
        if m_done:
            prefix = clause[: m_done.start()].strip()
            if _SELF_ACT_PREFIX_RE.match(prefix):
                key = _find_activity_key(m_done.group(1))
                if key and key not in seen_keys:
                    seen_keys.add(key)
                    details: Dict[str, Any] = {"phase": ACTIVITY_PHASE_COMPLETED}
                    mins = minute_mentions(clause)
                    if len(mins) == 1:
                        details["duration_min"] = next(iter(mins))
                    found.append((key, ACTIVITY_PHASE_COMPLETED, details))
                    continue
        # Reject future-plan clauses from triggering ongoing activity.
        if _ACTIVITY_FUTURE_RE.search(clause):
            continue
        m_on = _ACTIVITY_ONGOING_PREFIX_RE.search(clause) or _ACTIVITY_ONGOING_SUFFIX_RE.search(clause)
        if m_on:
            prefix = clause[: m_on.start()].strip()
            if _SELF_ACT_PREFIX_RE.match(prefix):
                key = _find_activity_key(m_on.group(1))
                if key and key not in seen_keys:
                    seen_keys.add(key)
                    found.append((key, ACTIVITY_PHASE_ACTIVE, {"phase": ACTIVITY_PHASE_ACTIVE}))
    # If the user reported a single completed activity and stated its duration in an
    # adjacent clause ("刚开完会，开了60分钟"), attach that grounded duration.
    completed_items = [item for item in found if item[1] == ACTIVITY_PHASE_COMPLETED]
    if len(completed_items) == 1 and "duration_min" not in completed_items[0][2]:
        mins = minute_mentions(all_valid_text)
        if len(mins) == 1:
            completed_items[0][2]["duration_min"] = next(iter(mins))
    return found


# Key-specific lexical patterns for validator-layer activity admission ("严进宽出").
_ACTIVITY_VALIDATOR_PATTERNS: Dict[str, re.Pattern] = {
    "meeting": re.compile(r"开会|开完会|视频会议|例会|会议|复盘会|\bmeeting\b", re.I),
    "coding": re.compile(r"写代码|敲代码|改代码|写完代码|代码|编程|调试|开发|\bcod(?:ing|e)\b|\bdebug(?:ging)?\b", re.I),
    "work": re.compile(r"工作|办公|写方案|写文档|写报告|写完方案|写完文档|忙完工作|干活|上班|\bwork(?:ing)?\b", re.I),
    "overtime_work": re.compile(r"加班|加完班|\bovertime\b", re.I),
    "driving": re.compile(r"开车|驾车|自驾|\bdriv(?:ing|e)\b", re.I),
    "commuting": re.compile(r"通勤|坐地铁|挤地铁|坐公交|上班路上|下班路上|\bcommut(?:ing|e)\b", re.I),
    "meal": re.compile(r"吃饭|吃早饭|吃午饭|吃晚饭|吃宵夜|吃完饭|吃完早饭|吃完午饭|吃完晚饭|干饭|用餐|\bmeal\b|\beating\b", re.I),
    "lunch": re.compile(r"午饭|午餐|中饭|\blunch\b", re.I),
    "dinner": re.compile(r"晚饭|晚餐|\bdinner\b", re.I),
    "breakfast": re.compile(r"早饭|早餐|\bbreakfast\b", re.I),
    "cooking": re.compile(r"做饭|炒菜|做完饭|下厨|煮饭|\bcook(?:ing)?\b", re.I),
    "swimming": re.compile(r"游泳|游完泳|泳池|游了|\bswim(?:ming|med|swam)?\b", re.I),
    "running": re.compile(r"跑步|跑完步|慢跑|夜跑|晨跑|跑了|\brun(?:ning|ran)?\b|\bjog(?:ging)?\b", re.I),
    "gym": re.compile(r"健身|健完身|撸铁|举铁|健身房|\bgym\b", re.I),
    "exercise": re.compile(r"运动|锻炼|有氧|帕梅拉|力量训练|\bexercise\b|\bworkout\b", re.I),
    "reading": re.compile(r"看书|看完书|读书|阅读|\bread(?:ing)?\b", re.I),
    "studying": re.compile(r"学习|上课|上完课|复习|备考|\bstudy(?:ing)?\b", re.I),
    "calligraphy": re.compile(r"书法|写书法|写完书法|练字|练完字|写字|\bcalligraphy\b", re.I),
    "parenting": re.compile(r"带娃|陪娃|哄娃|带完娃|哄完娃|接娃|送娃|\bparenting\b", re.I),
    "shopping": re.compile(r"逛街|买菜|买完菜|购物|\bshop(?:ping)?\b", re.I),
    "watching": re.compile(r"看电影|看完电影|看剧|追剧|看视频|\bwatch(?:ing)?\b", re.I),
    "resting": re.compile(r"休息|歇会|歇一会|躺会|\brest(?:ing)?\b", re.I),
    "business_trip": re.compile(r"出差|出完差|\bbusiness\s+trip\b", re.I),
    "travel": re.compile(r"旅行|旅游|出去玩|\btravel(?:ing|ling)?\b", re.I),
    "housework": re.compile(r"家务|打扫|扫地|拖地|洗碗|洗衣服|\bhousework\b", re.I),
}


def validate_activity_admission(
    source_text: str,
    *,
    category: str = "activity",
    key: str = "",
    value: str = "",
) -> bool:
    """Conservative discourse gate for host/LLM-proposed activity observations.

    Health/medication and empty-source unit calls pass through; conversational
    activity assertions must not come solely from quotes, questions, jokes,
    negations, hypotheticals, or third-person statements, and known activity
    keys require matching lexical evidence in the vetted clauses ("严进宽出").
    """
    if category != "activity":
        return True
    if not source_text or not source_text.strip():
        return True
    clauses = _valid_clauses(
        source_text,
        negation_re=_ACTIVITY_NEGATION_RE,
        meta_re=_ACTIVITY_META_RE,
        require_self=True,
        allow_parenting_object=True,
    )
    if _message_has_joke_or_forward_frame(source_text):
        clauses = [c for c in clauses if "我" in c and _PRESENT_ANCHOR_RE.search(c)]
    if not clauses:
        return False
    # If claiming in_progress, don't admit purely future-plan clauses ("明天去游泳").
    if not is_completed_activity_value(value):
        if all(_ACTIVITY_FUTURE_RE.search(c) and not _PRESENT_ANCHOR_RE.search(c) for c in clauses):
            return False
    norm_key = (key or "").strip().lower()
    if norm_key in _ACTIVITY_VALIDATOR_PATTERNS:
        pat = _ACTIVITY_VALIDATOR_PATTERNS[norm_key]
        if not any(pat.search(c) for c in clauses):
            return False
    elif norm_key:
        from ..synonyms import match_workout
        joined = "，".join(clauses)
        matched, _, _ = match_workout(norm_key.replace("_", " "), joined)
        if not matched:
            tokens = [t for t in re.split(r"[^a-z0-9]+", norm_key) if len(t) >= 3]
            if not tokens or not any(
                all(re.search(rf"\b{re.escape(tok)}\b", c, re.I) for tok in tokens)
                for c in clauses
            ):
                return False
    return True


def build_activity_details(
    raw: Dict[str, Any],
    source_text: str,
    value: str,
) -> Dict[str, Any]:
    """Normalize structured fine-grained activity metadata from a host/LLM item."""
    raw_details = raw.get("details") if isinstance(raw.get("details"), dict) else {}
    phase_raw = str(raw.get("phase") or raw_details.get("phase") or "").strip().lower()
    if phase_raw in (ACTIVITY_PHASE_ACTIVE, "active", "ongoing"):
        phase = ACTIVITY_PHASE_ACTIVE
    elif phase_raw in (ACTIVITY_PHASE_COMPLETED, "done", "finished"):
        phase = ACTIVITY_PHASE_COMPLETED
    else:
        phase = ACTIVITY_PHASE_COMPLETED if is_completed_activity_value(value) else ACTIVITY_PHASE_ACTIVE

    details: Dict[str, Any] = {"phase": phase}
    detail = str(raw.get("detail") or raw_details.get("detail") or "").strip()[:80]
    if not detail and ":" in (value or ""):
        head, _, tail = value.partition(":")
        if head.strip().lower() in (_ACTIVE_VALUES | _COMPLETED_VALUES):
            detail = tail.strip()[:80]
    elif not detail and value and value.strip().lower() not in (_ACTIVE_VALUES | _COMPLETED_VALUES):
        detail = value.strip()[:80]
    if detail:
        details["detail"] = detail

    dur = raw.get("duration_min") if raw.get("duration_min") is not None else raw_details.get("duration_min")
    if dur not in (None, ""):
        try:
            dur_int = int(dur)
        except (TypeError, ValueError):
            dur_int = 0
        if 0 < dur_int <= 600:
            # Ground stated duration against the user's words when source_text is present.
            if not source_text or dur_int in minute_mentions(source_text):
                details["duration_min"] = dur_int
    return details
