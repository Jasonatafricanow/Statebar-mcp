"""Deterministic synonym / alias normalization for medication and workout reports.

Used by ``core/reports.py`` so that host models normalizing user colloquialisms
(e.g. ``美林`` <-> ``布洛芬``, ``撸铁`` <-> ``力量训练``) are accepted while
invented medicines/activities (e.g. generic ``吃了药`` -> ``布洛芬``) remain
strictly rejected.

Operators may extend the built-in synonym groups without code changes via
``STATEBAR_MEDICATION_ALIASES`` and ``STATEBAR_WORKOUT_ALIASES`` (JSON list of
alias lists, or ``{canonical: [aliases...]}``).
"""

from __future__ import annotations

import json
import os
import re
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

# Curated medication synonym groups (brand names, generic names, common
# abbreviations and high-frequency typos). Generic category words such as
# "退烧药" are intentionally NOT merged with specific active ingredients like
# 布洛芬 or 对乙酰氨基酚 because dosing-interval safety depends on the actual drug.
DEFAULT_MEDICATION_GROUPS: Tuple[Tuple[str, ...], ...] = (
    ("美林", "布洛芬", "芬必得", "迪尔诺", "ibuprofen"),
    ("泰诺林", "泰诺", "对乙酰氨基酚", "扑热息痛", "必理通", "百服宁", "acetaminophen", "paracetamol"),
    ("999感冒灵", "三九感冒灵", "感冒灵", "999", "三九"),
    ("感康", "复方氨酚烷胺", "快克"),
    ("白加黑", "氨酚伪麻美芬"),
    ("康泰克", "新康泰克"),
    ("连花清瘟", "莲花清瘟"),
    ("小柴胡", "小柴胡颗粒"),
    ("蒲地蓝", "蒲地蓝消炎"),
    ("蓝芩", "蓝芩口服液"),
    ("板蓝根", "板蓝根颗粒"),
    ("藿香正气", "藿香正气水", "藿香正气液"),
    ("奥司他韦", "达菲", "可威", "oseltamivir"),
    ("阿奇霉素", "阿奇", "希舒美", "azithromycin"),
    ("头孢克洛", "希刻劳", "cefaclor"),
    ("头孢克肟", "世福素", "cefixime"),
    ("头孢地尼", "全泽复", "cefdinir"),
    ("阿莫西林", "阿莫", "amoxicillin"),
    ("左氧氟沙星", "左氧", "可乐必妥", "levofloxacin"),
    ("氯雷他定", "开瑞坦", "loratadine"),
    ("西替利嗪", "仙特明", "cetirizine"),
    ("孟鲁司特钠", "孟鲁司特", "顺尔宁", "montelukast"),
    ("氨溴索", "沐舒坦", "ambroxol"),
    ("氨溴特罗", "易坦静"),
    ("布地奈德", "普米克", "budesonide"),
    ("沙丁胺醇", "万托林", "salbutamol"),
    ("蒙脱石散", "蒙脱石", "思密达", "smecta"),
    ("口服补液盐", "补液盐", "ors"),
    ("益生菌", "妈咪爱", "枯草杆菌二联活菌", "布拉氏酵母菌", "亿活", "probiotics"),
    ("铝碳酸镁", "达喜"),
    ("多潘立酮", "吗丁啉", "domperidone"),
    ("奥美拉唑", "洛赛克", "omeprazole"),
    ("雷贝拉唑", "波利特", "rabeprazole"),
    ("诺氟沙星", "氟哌酸", "norfloxacin"),
    ("盐酸小檗碱", "小檗碱", "黄连素", "berberine"),
    ("健胃消食片", "健胃消食", "消食片"),
    ("阿司匹林", "拜阿司匹灵", "aspirin"),
    ("阿托伐他汀", "立普妥", "atorvastatin"),
    ("氨氯地平", "络活喜", "amlodipine"),
    ("硝苯地平", "拜新同", "nifedipine"),
    ("二甲双胍", "格华止", "metformin"),
    ("左甲状腺素钠", "左甲状腺素", "优甲乐", "levothyroxine"),
    ("维生素c", "维c", "vc", "vitamin c", "vitc"),
    ("维生素d", "维d", "vd", "维生素d3", "维d3", "vd3", "d3", "vitamin d", "vitamin d3"),
    ("维生素b", "维b", "vb", "复合维生素b", "b族维生素", "vitamin b"),
    ("褪黑素", "melatonin"),
    ("辅酶q10", "q10", "coq10"),
    ("鱼油", "深海鱼油", "omega-3", "omega3"),
    ("钙片", "碳酸钙", "液体钙", "柠檬酸钙"),
    ("退烧药", "退热药"),
    ("止痛药", "止疼药"),
    ("止咳药", "止咳糖浆"),
    ("生理性海水", "海盐水", "洗鼻盐水"),
)

# Curated workout synonym / colloquialism groups.
DEFAULT_WORKOUT_GROUPS: Tuple[Tuple[str, ...], ...] = (
    ("跑步", "慢跑", "晨跑", "夜跑", "越野跑", "跑圈", "跑步机", "开跑", "长跑", "短跑", "跑了", "去跑", "running", "jogging", "run", "jog"),
    ("游泳", "自由泳", "蛙泳", "仰泳", "蝶泳", "泳池", "游了", "去游", "swimming", "swim"),
    ("健身", "力量训练", "力量", "无氧", "无氧训练", "撸铁", "举铁", "举重", "器械", "器械训练", "健身房", "练胸", "练背", "练腿", "练肩", "练臂", "核心训练", "深蹲", "硬拉", "卧推", "引体向上", "俯卧撑", "平板支撑", "卷腹", "gym", "strength", "weightlifting", "workout"),
    ("骑行", "骑车", "骑单车", "单车", "自行车", "动感单车", "公路车", "山地车", "踩单车", "cycling", "biking", "bike"),
    ("散步", "步行", "走路", "走步", "走步机", "快走", "健走", "暴走", "遛弯", "溜弯", "压马路", "饭后走", "walking", "walk"),
    ("徒步", "爬山", "登山", "越野徒步", "hiking", "hike"),
    ("爬楼", "登楼", "爬楼梯", "楼梯机"),
    ("瑜伽", "流瑜伽", "阴瑜伽", "阿斯汤加", "yoga"),
    ("普拉提", "pilates"),
    ("拉伸", "拉筋", "放松拉伸", "伸展", "stretching", "stretch"),
    ("有氧操", "有氧运动", "有氧", "跳操", "健身操", "燃脂操", "帕梅拉", "刘畊宏", "尊巴", "操课", "hiit", "tabata", "波比跳", "开合跳", "cardio", "aerobics", "zumba"),
    ("跳绳", "jump rope", "skipping"),
    ("椭圆机", "elliptical"),
    ("划船机", "划船", "rowing"),
    ("羽毛球", "羽球", "badminton"),
    ("篮球", "野球", "basketball"),
    ("足球", "踢球", "football", "soccer"),
    ("乒乓球", "乒乓", "pingpong", "table tennis"),
    ("网球", "tennis"),
    ("排球", "volleyball"),
    ("高尔夫", "golf"),
    ("台球", "桌球", "billiards", "snooker"),
    ("拳击", "打拳", "搏击", "散打", "泰拳", "跆拳道", "空手道", "自由搏击", "boxing", "kickboxing"),
    ("太极拳", "太极", "taichi"),
    ("八段锦", "站桩", "五禽戏", "易筋经"),
    ("滑雪", "单板", "双板", "skiing", "snowboarding"),
    ("滑冰", "溜冰", "轮滑", "滑板", "skating", "skateboarding"),
    ("攀岩", "抱石", "rock climbing", "bouldering"),
    ("跳舞", "舞蹈", "街舞", "爵士舞", "民族舞", "拉丁舞", "跳舞机", "dancing", "dance"),
)

_DOSAGE_SUFFIXES = (
    "缓释胶囊", "软胶囊", "缓释片", "分散片", "咀嚼片", "泡腾片", "肠溶片", "糖衣片",
    "消炎口服液", "口服溶液", "混悬滴剂", "混悬液", "口服液", "喷雾剂", "滴眼液", "滴鼻液",
    "颗粒剂", "颗粒", "冲剂", "胶囊", "含片", "滴丸", "糖浆", "滴剂", "喷雾", "软膏", "乳膏",
    "凝胶", "片", "散", "栓", "丸", "膏", "贴",
)
_MED_STOPWORDS = frozenset({"药", "感冒", "退烧", "退热", "止痛", "止疼", "止咳", "消炎", "口服", "儿童", "成人"})
_WORKOUT_PREFIXES = ("去", "做", "打", "踢", "练", "踩", "跳")
_WORKOUT_STOPWORDS = frozenset({"运动", "锻炼", "训练", "活动", "球"})

_ASCII_TOKEN_RE = re.compile(r"^[a-z0-9][a-z0-9\- ]*[a-z0-9]$|^[a-z0-9]$")
_SPLIT_PARTS_RE = re.compile(r"[()（）\[\]【】/／、,，;；]+")


def _norm(value: str) -> str:
    return re.sub(r"\s+", " ", (value or "").strip()).lower()


def _compact(value: str) -> str:
    return re.sub(r"\s+", "", (value or "").strip()).lower()


def _term_in_text(term: str, text_norm: str, text_compact: str) -> bool:
    t_norm = _norm(term)
    t_compact = _compact(term)
    if not t_compact:
        return False
    if _ASCII_TOKEN_RE.fullmatch(t_norm):
        # Guard pure-ASCII tokens with alphanumeric boundaries so "vc" never
        # matches "service" and "run" never matches "brunch", while still
        # matching adjacent CJK like "吃了vc" or "去gym了".
        pat = re.compile(rf"(?<![a-z0-9]){re.escape(t_norm)}(?![a-z0-9])")
        return bool(pat.search(text_norm))
    return t_compact in text_compact


def _strip_dosage_form(name: str) -> str:
    cur = _compact(name)
    for suf in _DOSAGE_SUFFIXES:
        if cur.endswith(suf) and len(cur) - len(suf) >= 2:
            stem = cur[: -len(suf)]
            if stem not in _MED_STOPWORDS:
                return stem
    return ""


def _strip_workout_prefix(name: str) -> str:
    cur = _compact(name)
    for pre in _WORKOUT_PREFIXES:
        if cur.startswith(pre) and len(cur) - len(pre) >= 2:
            stem = cur[len(pre) :]
            if stem not in _WORKOUT_STOPWORDS:
                return stem
    return ""


def _candidate_forms(name: str, *, kind: str) -> List[str]:
    forms: List[str] = []
    seen = set()

    def add(v: str) -> None:
        c = _compact(v)
        if not c or c in seen:
            return
        seen.add(c)
        forms.append(_norm(v))

    add(name)
    for part in _SPLIT_PARTS_RE.split(name or ""):
        part = part.strip()
        if part:
            add(part)

    if kind == "medication":
        for existing in list(forms):
            stem = _strip_dosage_form(existing)
            if stem:
                add(stem)
    elif kind == "workout":
        for existing in list(forms):
            stem = _strip_workout_prefix(existing)
            if stem:
                add(stem)
    return forms


def parse_alias_groups(raw: Any) -> List[Tuple[str, ...]]:
    """Parse operator-supplied alias groups from JSON string, list, or dict."""
    if not raw:
        return []
    if isinstance(raw, str):
        raw = raw.strip()
        if not raw:
            return []
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError:
            return []
    groups: List[Tuple[str, ...]] = []
    if isinstance(raw, dict):
        for canonical, aliases in raw.items():
            items = [str(canonical).strip()]
            if isinstance(aliases, (list, tuple)):
                items.extend(str(a).strip() for a in aliases if isinstance(a, str) and a.strip())
            elif isinstance(aliases, str) and aliases.strip():
                items.append(aliases.strip())
            clean = tuple(dict.fromkeys(x for x in items if x))
            if clean:
                groups.append(clean)
    elif isinstance(raw, (list, tuple)):
        for group in raw:
            if isinstance(group, (list, tuple)):
                clean = tuple(dict.fromkeys(str(x).strip() for x in group if isinstance(x, str) and x.strip()))
                if clean:
                    groups.append(clean)
    return groups


def _load_env_groups(env_var: str) -> List[Tuple[str, ...]]:
    return parse_alias_groups(os.environ.get(env_var, ""))


def _match_against_groups(
    name: str,
    text: str,
    *,
    kind: str,
    default_groups: Sequence[Tuple[str, ...]],
    env_var: str,
    extra_groups: Optional[Sequence[Tuple[str, ...]]] = None,
) -> Tuple[bool, str, str]:
    """Return ``(matched, matched_term, match_mode)`` where match_mode is
    ``"exact"``, ``"synonym"``, or ``""``."""
    if not (name or "").strip() or not (text or "").strip():
        return False, "", ""

    text_norm = _norm(text)
    text_compact = _compact(text)
    forms = _candidate_forms(name, kind=kind)
    if not forms:
        return False, "", ""

    # 1. Direct literal match on the full name (case/whitespace normalized)
    primary = forms[0]
    if _term_in_text(primary, text_norm, text_compact):
        return True, primary, "exact"

    # 2. Direct match on split/stripped form (e.g. "布洛芬混悬液" -> "布洛芬", "布洛芬（美林）" -> "美林")
    for form in forms[1:]:
        if _term_in_text(form, text_norm, text_compact):
            return True, form, "synonym"

    # 3. Synonym group lookup (built-in + operator env + explicit extra groups)
    all_groups: List[Tuple[str, ...]] = list(default_groups)
    all_groups.extend(_load_env_groups(env_var))
    if extra_groups:
        all_groups.extend(extra_groups)

    form_compacts = {_compact(f) for f in forms}
    matched_group_terms: List[str] = []
    seen_terms = set()
    for group in all_groups:
        group_compacts = {_compact(t) for t in group}
        if form_compacts & group_compacts:
            for term in group:
                tc = _compact(term)
                if tc and tc not in seen_terms:
                    seen_terms.add(tc)
                    matched_group_terms.append(term)

    for term in matched_group_terms:
        if _term_in_text(term, text_norm, text_compact):
            return True, term, "synonym"

    return False, "", ""


def match_medication(
    name: str,
    text: str,
    *,
    extra_groups: Optional[Sequence[Tuple[str, ...]]] = None,
) -> Tuple[bool, str, str]:
    """Check whether ``name`` appears in ``text`` literally or via a known medication alias."""
    return _match_against_groups(
        name,
        text,
        kind="medication",
        default_groups=DEFAULT_MEDICATION_GROUPS,
        env_var="STATEBAR_MEDICATION_ALIASES",
        extra_groups=extra_groups,
    )


def match_workout(
    name: str,
    text: str,
    *,
    extra_groups: Optional[Sequence[Tuple[str, ...]]] = None,
) -> Tuple[bool, str, str]:
    """Check whether ``name`` appears in ``text`` literally or via a known workout colloquialism."""
    return _match_against_groups(
        name,
        text,
        kind="workout",
        default_groups=DEFAULT_WORKOUT_GROUPS,
        env_var="STATEBAR_WORKOUT_ALIASES",
        extra_groups=extra_groups,
    )
