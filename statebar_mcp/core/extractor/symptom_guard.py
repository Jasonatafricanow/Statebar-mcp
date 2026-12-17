"""Conservative discourse & self-assertion guard for health symptoms.

Prevents quoted dialogue, forwarded group-chat jokes, reported speech, pure
questions (e.g. "问我膝盖痛不痛", "我现在膝盖疼吗？"), negations, hypotheticals,
and third-person statements from being promoted into confirmed self health
symptoms ("宁漏勿误").
"""

from __future__ import annotations

import re
from typing import List, Tuple

# Body-part → canonical key / display value. Shared by fast_overlay & validator.
SYMPTOM_LEXICON: List[Tuple[str, str, str]] = [
    ("胃", "stomach_pain", "stomach discomfort"),
    ("肚子", "abdominal_pain", "abdominal discomfort"),
    ("头", "headache", "headache"),
    ("嗓子", "sore_throat", "sore throat"),
    ("喉咙", "sore_throat", "sore throat"),
    ("牙", "toothache", "toothache"),
    ("腰", "back_pain", "lower back pain"),
    ("背", "back_pain", "back pain"),
    ("腿", "leg_pain", "leg pain"),
    ("脚", "foot_pain", "foot pain"),
    ("手", "hand_pain", "hand pain"),
    ("膝盖", "knee_pain", "knee pain"),
    ("眼睛", "eye_discomfort", "eye discomfort"),
]

BODY_ALT = "|".join(p for p, _, _ in SYMPTOM_LEXICON)

_QUOTED_SPAN_RE = re.compile(
    r"“[^”]*”|「[^」]*」|『[^』]*』|‘[^’]*’|\"[^\"]*\""
)
_MARKDOWN_QUOTE_LINE_RE = re.compile(r"(?m)^\s*>.*$")

# Quoted / reported speech / joke / forwarded-chat framing cues.
_REPORTED_OR_JOKE_RE = re.compile(
    r"问我|问他|问她|问你|问咱|问谁|问起|追问|反问|调侃|开玩笑|"
    r"说我|说他|说她|跟我说|对我说|跟他说|跟她说|有人说|别人说|朋友说|群友说|网友说|"
    r"听说|据说|据称|转述|转发|群里|群聊|段子|笑话|笑死|热梗|台词|歌词|"
    r"小说|电影|剧里|电视剧|视频里|帖子|评论区|热搜|新闻里|故事里|书里|书中"
)

# Preceding clause that introduces reported speech / dialogue in the next clause.
_SPEECH_INTRO_TAIL_RE = re.compile(
    r"(?:说道?|问道?|讲道?|写道?|发来|转发|段子|笑话|台词|来了一?句|说了句|问了句)\s*[:：]?$"
)

# Pure question / A-not-A / interrogative cues.
_QUESTION_RE = re.compile(
    r"[?？]\s*$|"
    r"(?:疼不疼|痛不痛|难不难受|舒不舒服|好不好|行不行|累不累|困不困|烧不烧|晕不晕|痒不痒|酸不酸|胀不胀)|"
    r"(?:有没有|是不是|会不会|能不能|要不要|算不算)|"
    r"(?:为什么|为啥|怎么会|怎么回事|啥时候|什么时候|哪儿|哪里|难道|岂不是)|"
    r"(?:吗|么)(?=$|[，,。！？!?、；;\s])"
)

# Negation / denial cues for active symptom assertions.
_NEGATION_RE = re.compile(
    r"(?:不疼|不痛|没疼|没痛|没有疼|没有痛|不再疼|不再痛|没再疼|没再痛|"
    r"不难受|没难受|没不舒服|并不舒服|不是.*?[疼痛]|并非|"
    r"一点都不|完全不|根本不|没觉得|不觉得|别疼|不要疼|未出现)|"
    r"(?:不|没|没有|不再|没再)\s*(?:流鼻涕|流涕|打喷嚏|鼻塞|咳嗽|发烧|发热|感冒|头晕|头昏|恶心|拉肚子|腹泻|发痒|刺挠|发冷|耳鸣|心慌|胸闷|气短|反酸|烧心|失眠|起疹)|"
    rf"(?:没|没有|不|并非|并不是|不是)\s*(?:觉得|感觉)?\s*(?:{BODY_ALT})"
)

# Hypothetical / conditional / speculative cues.
_HYPOTHETICAL_RE = re.compile(
    r"如果|要是|假如|假设|万一|生怕|担心|免得|以免|容易|可能会|或许|也许|大概|恐怕|好像会"
)

# Non-self grammatical subjects (blocked for self health symptom admission).
_NON_SELF_SUBJECT_RE = re.compile(
    r"他们|她们|它们|你们|别人|人家|大家|有人|朋友|同事|老板|客户|医生|大夫|"
    r"网友|群友|老哥|哥们|闺蜜|同学|老师|那人|那个人|那位|病人|患者|小孩|孩子|老人|"
    r"老婆|老公|媳妇|对象|室友|邻居|爸爸|妈妈|爸|妈|女儿|儿子|闺女|娃|他|她|它|你|您"
)

# Historical-only cues (rejected unless anchored to the present).
_PAST_ONLY_RE = re.compile(
    r"以前|从前|去年|前年|小时候|那时候|当年|曾经|上个月|上周|上回|上次"
)
_PRESENT_ANCHOR_RE = re.compile(
    r"现在|今天|今日|此刻|目前|刚才|刚刚|这会儿|还是|依然|还在|一直|又|今天又"
)

# Allowed prefix before a body part inside a single self-report clause.
_SELF_PREFIX_RE = re.compile(
    r"^(?:"
    r"哎呀|哎|唉|诶|嗯|啊|呃|哦|就是|而且|然后|但是|不过|可是|结果|感觉|觉得|"
    r"我自己|我|本人|咱|今天|今日|现在|此刻|目前|刚才|刚刚|刚|这会儿|此时|"
    r"一早|早上|上午|中午|下午|傍晚|晚上|今晚|夜里|半夜|昨晚到今天|从刚才开始|从早上开始|这几天|最近|"
    r"一直|老是|总是|还是|依然|还在|又|突然|忽然|开始|真是|实在|真的|居然|竟然|稍微|有点儿|有点|"
    r"浑身|全身|整个|左侧|右侧|左边|右边|左|右|后|前|上|下|偏|的|也|还|就|都|太|好|很|挺|真|更|越来越|[\s\-·•]"
    r")*$"
)

# Active symptom pattern inside a single vetted clause.
SYMPTOM_ACTIVE_RE = re.compile(
    rf"({BODY_ALT})"
    r"(?:现在|今天|突然|忽然|一直|还在|又|开始|有点儿|有点|有些|很|非常|特别|太|好|挺|巨|超|蛮|怪|一阵一阵|老|点)*"
    r"(?:疼得|痛得|疼(?!不疼)|痛(?!不痛)|不舒服|难受)"
)

# General health symptom lexical evidence for non-lexicon keys (e.g., fever, cough).
_GENERAL_SYMPTOM_LEXICAL_RE = re.compile(
    r"发烧|高烧|低烧|烧到|烧得|发热|感冒|着凉|受凉|伤风|流感|咳嗽|咳得|头晕|晕乎|晕得|眩晕|恶心|想吐|反胃|"
    r"拉肚子|腹泻|过敏|发炎|上火|难受|不舒服|疼|痛|酸痛|胀痛|发痒|刺挠|瘙痒|乏力|没劲|虚弱|发冷|鼻塞|流鼻涕|流涕|打喷嚏|喷嚏|耳鸣|心慌|胸闷|气短|"
    r"偏头痛|偏头疼|宿醉|失眠|睡不着|好饿|很饿|饿死了|饿了|头昏|昏沉|发懵|有点懵|迷糊|不太清醒|有点不清晰|没睡醒|胀气|便秘|反酸|烧心|起疹|"
    r"\b(?:fever|cold|flu|cough|dizzy|dizziness|nausea|diarrhea|allergy|allergic|fatigue|chills|tinnitus|migraine|hangover|insomnia|hungry|pain|ache|groggy|drowsy|sneez(?:e|ing)|runny|bloat(?:ed|ing)|constipat(?:ed|ion)|reflux|rash)\b",
    re.I,
)

# Exact lexical grounding per non-body-part symptom key ("严进宽出": never admit
# an unrelated symptom key just because the user said "疼" about another part).
NON_BODY_SYMPTOM_LEXICON: dict[str, re.Pattern] = {
    "fever": re.compile(r"发烧|高烧|低烧|烧到|烧得|发热|\bfever\b", re.I),
    "cold": re.compile(r"感冒|着凉|受凉|伤风|流感|\bcold\b|\bflu\b", re.I),
    "cough": re.compile(r"咳嗽|咳得|干咳|咳痰|\bcough(?:ing)?\b", re.I),
    "dizziness": re.compile(r"头晕|晕乎|晕得|眩晕|眼花|\bdizz(?:y|iness)\b|\bvertigo\b", re.I),
    "nausea": re.compile(r"恶心|想吐|反胃|作呕|呕吐|\bnausea(?:ted)?\b|\bvomit(?:ing)?\b", re.I),
    "diarrhea": re.compile(r"拉肚子|腹泻|拉稀|\bdiarrhea\b", re.I),
    "allergy": re.compile(r"过敏|起疹|荨麻疹|\ballerg(?:y|ic)\b", re.I),
    "inflammation": re.compile(r"发炎|红肿|化脓|\binflammation\b", re.I),
    "fatigue": re.compile(r"乏力|没劲|虚弱|浑身无力|\bfatigue\b", re.I),
    "chills": re.compile(r"发冷|畏寒|打寒战|\bchills?\b", re.I),
    "nasal_congestion": re.compile(r"鼻塞|鼻子不通|流鼻涕|流涕|打喷嚏|\bnasal\b|\bcongestion\b|\bstuffy\b", re.I),
    "runny_nose": re.compile(r"流鼻涕|流涕|流清涕|淌鼻涕|吸鼻涕|擦鼻涕|\brunny\s+nose\b|\brunny_nose\b|\brhinorrhea\b|\bsniffl(?:e|ing)\b", re.I),
    "sneezing": re.compile(r"打喷嚏|喷嚏|\bsneez(?:e|ing)\b", re.I),
    "groggy": re.compile(
        r"头昏|昏沉|昏昏沉沉|发懵|有点懵|脑子.{0,8}(?:不清晰|不清醒|发懵|昏沉|糊涂|转不动|发木)|"
        r"不太清醒|有点不清晰|迷糊|迷迷糊糊|晕沉|没睡醒|\bgrogg(?:y|iness)\b|\bbrain\s+fog\b|\bdrows(?:y|iness)\b",
        re.I,
    ),
    "tinnitus": re.compile(r"耳鸣|\btinnitus\b", re.I),
    "palpitation": re.compile(r"心慌|心悸|\bpalpitation\b", re.I),
    "chest_tightness": re.compile(r"胸闷|气短|喘不上气|\bchest\s+tightness\b|\bshortness\s+of\s+breath\b", re.I),
    "itch": re.compile(r"发痒|好痒|很痒|瘙痒|刺挠|\bitch(?:y|ing)?\b", re.I),
    "rash": re.compile(r"起疹|皮疹|红疹|荨麻疹|长痘|\brash\b|\bhives\b", re.I),
    "bloating": re.compile(r"胀气|腹胀|肚子胀|\bbloat(?:ed|ing)\b", re.I),
    "constipation": re.compile(r"便秘|拉不出|\bconstipat(?:ed|ion)\b", re.I),
    "acid_reflux": re.compile(r"反酸|烧心|胃酸|泛酸|\bacid\s+reflux\b|\bheartburn\b|\breflux\b", re.I),
    "neck_pain": re.compile(r"(?:脖子|颈椎|肩颈).{0,8}(?:疼|痛|酸|僵|不舒服|难受)|\bneck\b", re.I),
    "shoulder_pain": re.compile(r"(?:肩膀|肩部|肩).{0,8}(?:疼|痛|酸|僵|不舒服|难受)|\bshoulder\b", re.I),
    "chest_pain": re.compile(r"(?:胸口|胸部|胸).{0,8}(?:疼|痛|不舒服|难受)|\bchest\s+pain\b", re.I),
    "ear_pain": re.compile(r"(?:耳朵|耳).{0,8}(?:疼|痛|不舒服|难受)|\bearache\b|\bear\s+pain\b", re.I),
    "migraine": re.compile(r"偏头痛|偏头疼|\bmigraine\b", re.I),
    "hangover": re.compile(r"宿醉|\bhangover\b", re.I),
    "insomnia": re.compile(r"失眠|睡不着|\binsomnia\b", re.I),
    "hunger": re.compile(r"好饿|很饿|饿死了|饿了|\bhung(?:ry|er)\b", re.I),
    "soreness": re.compile(r"酸痛|浑身酸|肌肉酸|\bsore(?:ness)?\b", re.I),
}

# Common LLM-emitted English symptom key synonyms → canonical lexicon key.
# Prevents dropping valid Chinese self-reports when a host model emits e.g.
# "cold_symptoms" instead of "cold" or "skin_itching" instead of "itch".
SYMPTOM_KEY_ALIASES: dict[str, str] = {
    "cold_symptoms": "cold",
    "common_cold": "cold",
    "flu": "cold",
    "flu_symptoms": "cold",
    "high_fever": "fever",
    "low_fever": "fever",
    "stuffy_nose": "nasal_congestion",
    "blocked_nose": "nasal_congestion",
    "rhinitis": "nasal_congestion",
    "nasal_drip": "runny_nose",
    "rhinorrhea": "runny_nose",
    "sniffling": "runny_nose",
    "sneeze": "sneezing",
    "brain_fog": "groggy",
    "grogginess": "groggy",
    "drowsy": "groggy",
    "drowsiness": "groggy",
    "skin_itching": "itch",
    "itching": "itch",
    "itchy": "itch",
    "pruritus": "itch",
    "skin_rash": "rash",
    "hives": "rash",
    "body_ache": "soreness",
    "body_aches": "soreness",
    "muscle_soreness": "soreness",
    "muscle_ache": "soreness",
    "shortness_of_breath": "chest_tightness",
    "dyspnea": "chest_tightness",
    "coughing": "cough",
    "dizzy": "dizziness",
    "vertigo": "dizziness",
    "nauseated": "nausea",
    "vomiting": "nausea",
    "weakness": "fatigue",
    "heartburn": "acid_reflux",
    "sore_eyes": "eye_discomfort",
    "eye_strain": "eye_discomfort",
    "throat_pain": "sore_throat",
    "scratchy_throat": "sore_throat",
    "stomach_ache": "stomach_pain",
    "stomachache": "stomach_pain",
    "lower_back_pain": "back_pain",
    "low_back_pain": "back_pain",
    "tummy_ache": "abdominal_pain",
    "belly_ache": "abdominal_pain",
}

_MEDIA_CLARITY_RE = re.compile(r"图片|照片|截图|画面|视频|声音|录音|屏幕|字迹")

_GENERIC_SYMPTOM_TOKENS = frozenset({
    "pain", "ache", "discomfort", "symptom", "ill", "sick", "issue", "problem", "health", "sore",
})

_BODY_KEY_TO_PARTS: dict[str, tuple[str, ...]] = {}
for _part, _k, _ in SYMPTOM_LEXICON:
    _BODY_KEY_TO_PARTS.setdefault(_k, ())
    _BODY_KEY_TO_PARTS[_k] = _BODY_KEY_TO_PARTS[_k] + (_part,)

# Split into clauses while keeping trailing `?`/`？` attached to the preceding clause.
_CLAUSE_SPLIT_RE = re.compile(r"(?<=[?？])|[，,。！!；;\n\r]+")


def strip_quoted_spans(text: str) -> str:
    """Remove quoted dialogue and markdown quote lines from text."""
    if not text:
        return ""
    cleaned = _MARKDOWN_QUOTE_LINE_RE.sub(" ", text)
    cleaned = _QUOTED_SPAN_RE.sub(" ", cleaned)
    return cleaned


def _split_clauses(text: str) -> List[str]:
    return [c.strip() for c in _CLAUSE_SPLIT_RE.split(text) if c and c.strip()]


def _message_has_joke_or_forward_frame(text: str) -> bool:
    """Detect whole-message forwarded group chat / joke framing."""
    return bool(re.search(r"转发|群聊|段子|笑话", text or ""))


def is_question_clause(clause: str) -> bool:
    return bool(_QUESTION_RE.search(clause or ""))


def is_reported_or_joke_clause(clause: str) -> bool:
    return bool(_REPORTED_OR_JOKE_RE.search(clause or ""))


def _valid_declarative_clauses(text: str, *, is_self: bool = True) -> List[str]:
    """Return unquoted, non-reported, non-question, non-negated declarative clauses."""
    if not text or not text.strip():
        return []
    # Strip quoted spans first so quoted lines/dialogue never count as assertions.
    unquoted = strip_quoted_spans(text)
    if not unquoted.strip():
        return []
    # If the message explicitly frames itself as a forwarded joke/group chat,
    # require strict handling: clauses containing or following the frame are rejected.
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
            or bool(_NEGATION_RE.search(clause))
            or bool(_HYPOTHETICAL_RE.search(clause))
        )
        if not blocked and _PAST_ONLY_RE.search(clause) and not _PRESENT_ANCHOR_RE.search(clause):
            blocked = True
        if not blocked and is_self and _NON_SELF_SUBJECT_RE.search(clause):
            blocked = True
        if not blocked:
            valid.append(clause)
        prev_introduced_speech = introduces_next
    return valid


def _find_symptom_key(body: str) -> Tuple[str, str]:
    for part, key, value in SYMPTOM_LEXICON:
        if body.startswith(part):
            return key, value
    return "symptom", "discomfort"


def extract_self_symptoms(text: str) -> List[Tuple[str, str]]:
    """Extract high-confidence first-person current self health symptoms as (key, value)."""
    if not text or not text.strip():
        return []
    if _message_has_joke_or_forward_frame(text):
        # Forwarded joke / group chat messages are rejected as self-symptom sources
        # unless a separate clause explicitly asserts first-person present self-state
        # outside the joke framing (handled below by requiring explicit "我" + present).
        clauses = [
            c for c in _valid_declarative_clauses(text, is_self=True)
            if "我" in c and _PRESENT_ANCHOR_RE.search(c)
        ]
    else:
        clauses = _valid_declarative_clauses(text, is_self=True)

    found: List[Tuple[str, str]] = []
    seen_keys = set()
    for clause in clauses:
        for m in SYMPTOM_ACTIVE_RE.finditer(clause):
            prefix = clause[: m.start()].strip()
            if not _SELF_PREFIX_RE.match(prefix):
                continue
            key, value = _find_symptom_key(m.group(1))
            if key not in seen_keys:
                seen_keys.add(key)
                found.append((key, value))
    return found


def is_valid_resolve_text(text: str) -> bool:
    """Ensure a symptom resolve/improvement statement is not a quote or question."""
    if not text or not text.strip():
        return False
    unquoted = strip_quoted_spans(text)
    if not unquoted.strip():
        return False
    for clause in _split_clauses(unquoted):
        if is_question_clause(clause) or is_reported_or_joke_clause(clause):
            continue
        return True
    return False


def _unlisted_key_grounded(key: str, clauses: List[str]) -> bool:
    """For an unlisted symptom key (e.g. 'rash', 'wrist_pain'), require its specific
    non-generic English tokens to appear in a vetted clause alongside symptom wording."""
    tokens = [
        t for t in re.split(r"[^a-z0-9]+", (key or "").lower())
        if len(t) >= 3 and t not in _GENERIC_SYMPTOM_TOKENS
    ]
    if not tokens:
        return False
    for clause in clauses:
        if all(re.search(rf"\b{re.escape(tok)}\b", clause, re.I) for tok in tokens):
            if _GENERAL_SYMPTOM_LEXICAL_RE.search(clause) or re.search(
                r"\b(?:hurt|hurts|hurting|ache|aches|aching|pain|sore|rash|cramp|ulcer|gout)\b",
                clause,
                re.I,
            ):
                return True
    return False


def validate_symptom_admission(
    source_text: str,
    *,
    key: str = "",
    is_self: bool = True,
) -> bool:
    """Conservative admission gate for active health symptoms (validator layer).

    Enforces "严进宽出": rejects quoted dialogue, reported speech/jokes, pure
    questions, negations, hypotheticals, (for self) non-self statements, AND
    key-mismatched proposals (e.g. user says "我腿疼" must NEVER admit
    "headache", "migraine", or any unrelated symptom key).
    """
    if not source_text or not source_text.strip():
        return False
    raw_key = (key or "").strip().lower()
    norm_key = SYMPTOM_KEY_ALIASES.get(raw_key, raw_key)
    lexicon_keys = {k for _, k, _ in SYMPTOM_LEXICON}

    if is_self:
        if _message_has_joke_or_forward_frame(source_text):
            clauses = [
                c for c in _valid_declarative_clauses(source_text, is_self=True)
                if "我" in c and _PRESENT_ANCHOR_RE.search(c)
            ]
        else:
            clauses = _valid_declarative_clauses(source_text, is_self=True)
        if not clauses:
            return False

        if norm_key in lexicon_keys:
            extracted = {k for k, _ in extract_self_symptoms(source_text)}
            if norm_key in extracted:
                return True
            # Also accept explicit English self-report for a lexicon key (e.g. "I have a headache").
            eng_pat = re.compile(rf"\b{re.escape(norm_key.replace('_', ' '))}\b|\b{re.escape(norm_key)}\b", re.I)
            return any(eng_pat.search(c) for c in clauses)

        if norm_key in NON_BODY_SYMPTOM_LEXICON:
            pat = NON_BODY_SYMPTOM_LEXICON[norm_key]
            if norm_key == "groggy":
                return any(pat.search(c) and not _MEDIA_CLARITY_RE.search(c) for c in clauses)
            return any(pat.search(c) for c in clauses)

        if not norm_key:
            return any(_GENERAL_SYMPTOM_LEXICAL_RE.search(c) for c in clauses)

        return _unlisted_key_grounded(norm_key, clauses)

    # Family member symptom (is_self=False): still reject quotes/questions/jokes/negation
    # and require key-specific lexical grounding.
    clauses = _valid_declarative_clauses(source_text, is_self=False)
    if not clauses:
        return False
    if norm_key in lexicon_keys:
        parts = _BODY_KEY_TO_PARTS.get(norm_key, ())
        return any(
            any(p in c for p in parts) and _GENERAL_SYMPTOM_LEXICAL_RE.search(c)
            for c in clauses
        )
    if norm_key in NON_BODY_SYMPTOM_LEXICON:
        pat = NON_BODY_SYMPTOM_LEXICON[norm_key]
        if norm_key == "groggy":
            return any(pat.search(c) and not _MEDIA_CLARITY_RE.search(c) for c in clauses)
        return any(pat.search(c) for c in clauses)
    if not norm_key:
        return any(_GENERAL_SYMPTOM_LEXICAL_RE.search(c) for c in clauses)
    return _unlisted_key_grounded(norm_key, clauses)
