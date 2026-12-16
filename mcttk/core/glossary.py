"""mcttk/core/glossary.py — 词表加载、术语匹配、注入提示与译名校验。"""

import json
import os
import re
from functools import lru_cache

from mcttk.core.log_setup import log_debug, log_error, log_info, log_warning
from mcttk.core.utils import GLOSSARY_DIR

# ── 懒加载全局词表 ────────────────────────────────────
_GLOSSARY = None


def _get_glossary() -> dict:
    global _GLOSSARY
    if _GLOSSARY is None:
        _GLOSSARY = load_glossary()
    return _GLOSSARY


# ── 词汇表加载 ─────────────────────────────────────────
GLOSSARY_FILE = "glossary.json"           # 手写覆盖层（人工维护，优先级最高）
GLOSSARY_AUTO_FILE = "glossary.auto.json"  # 自动层（mcttk/tools/sync_glossary.py 生成）


def _read_glossary_file(glossary_path: str) -> dict:
    """读取单个词汇表文件，缺失或损坏时返回 {}

    用 isfile 而不是 exists：docker-compose 挂载一个不存在的文件时，
    会在容器内建出同名目录，这种情况要当成"没有这个词表"，而不是读取失败。
    """
    if not os.path.isfile(glossary_path):
        return {}

    try:
        with open(glossary_path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError, UnicodeDecodeError) as e:
        log_error(f"[词汇表] 加载失败 {os.path.basename(glossary_path)}: {e}")
        return {}
    if not isinstance(data, dict):
        log_error(f"[词汇表] 顶层必须是对象 {os.path.basename(glossary_path)}")
        return {}
    return {
        "terms": data.get("terms", {}),
        "release_names": data.get("release_names", {}),
        "soft": data.get("soft", {}),
        "soft_strict": data.get("soft_strict", {}),
        "ambiguous": data.get("ambiguous", {}),
        "placeholders": data.get("placeholders", {}),
        "promote": data.get("promote", []),
    }


def _merge_glossaries(manual: dict, auto: dict) -> dict:
    """合并手写层与自动层：同名条目一律以手写层为准

    三层走同一套规则：按优先级依次收进来，同名（大小写不敏感）只留最先出现的那条。
    优先级从高到低：手写 terms → release_names → 自动 terms → 手写 soft / soft_strict
    → 自动 soft / soft_strict。这样

    * 手写层能声明 soft / soft_strict，把"多半是普通英文词"的条目降级成条件注入；
    * 手写层的 soft 也能压过自动层的 soft_strict，注入强度以手写层为准；
    * 同一词条只会落进一层，不会出现两条只差大小写的词条在匹配时互相遮挡
      （`_build_term_index` 遇到同名同长度的候选是取先来的那条）。

    promote 是反方向：手写层只点名英文、不重复译名，把条件层的条目提回强制层，
    注入强度与译名一致性校验都按 hard 走。
    """
    if not manual and not auto:
        return {}

    # 越靠前优先级越高，第二项决定落进哪一层（也就是命中后的注入强度）
    sources = (
        (manual.get("terms"), "terms"),
        (manual.get("release_names"), "terms"),
        (auto.get("terms"), "terms"),
        (manual.get("soft"), "soft"),
        (manual.get("soft_strict"), "soft_strict"),
        (auto.get("soft"), "soft"),
        (auto.get("soft_strict"), "soft_strict"),
    )
    merged = {"terms": {}, "soft": {}, "soft_strict": {}}
    taken = set()   # 小写英文：同一词条只保留优先级最高的那条
    for layer, tier in sources:
        for key, value in (layer or {}).items():
            low = key.lower()
            if low in taken:
                continue
            taken.add(low)
            merged[tier][key] = value

    # promote：只点名英文，译名仍然只来自词条本身
    unpromoted = []
    for name in manual.get("promote") or []:
        wanted = str(name).lower()
        for tier in ("soft", "soft_strict"):
            key = next((k for k in merged[tier] if k.lower() == wanted), None)
            if key is not None:
                merged["terms"][key] = merged[tier].pop(key)
                break
        else:
            unpromoted.append(str(name))
    if unpromoted:
        # 已经在强制层、或者词条压根不存在（例如没挂自动词表）都会落到这里
        log_debug(f"[词汇表] promote 名单未命中条件层词条: {', '.join(unpromoted)}")

    # 手写层已经用条件说明表达过歧义，这里只补自动层的歧义记录。
    # 用 promote 之后的强制层做判断：进了强制层就等于"译名已定"，不再挂着歧义备注。
    hard = {k.lower() for k in merged["terms"]}
    merged_ambiguous = {
        k: v for k, v in (auto.get("ambiguous") or {}).items() if k.lower() not in hard
    }

    return {
        "terms": merged["terms"],
        "soft": merged["soft"],
        "soft_strict": merged["soft_strict"],
        "ambiguous": merged_ambiguous,
        "placeholders": manual.get("placeholders") or auto.get("placeholders") or {},
    }


def load_glossary(glossary_path: str = None) -> dict:
    """加载词汇表

    - 传入路径：只读该文件，但同样走一遍合并归一（release_names 并进强制层、
      promote 生效），否则自定义词表里的这两段会被静默忽略
    - 不传路径：读取 glossary.json（手写）并叠加 glossary.auto.json（自动生成），
      同名条目以手写为准
    """
    if glossary_path is not None:
        return _merge_glossaries(_read_glossary_file(glossary_path), {})

    here = GLOSSARY_DIR
    manual = _read_glossary_file(os.path.join(here, GLOSSARY_FILE))
    auto = _read_glossary_file(os.path.join(here, GLOSSARY_AUTO_FILE))
    if manual.get("terms") and not auto:
        log_info(f"[词汇表] 未找到 {GLOSSARY_AUTO_FILE}，仅使用手写词表"
                 f"（运行 python -m mcttk.tools.sync_glossary 可同步官方术语）")
        if manual.get("promote"):
            # promote 只是点名，译名都来自自动层；没有自动层这些词就真的没有译名可用，
            # 必须显式报出来，否则表现为"安静地少了一批术语"
            log_warning(f"[词汇表] 未加载 {GLOSSARY_AUTO_FILE}，promote 名单里 "
                        f"{len(manual['promote'])} 个词没有译名来源，本次不会注入")
    return _merge_glossaries(manual, auto)

@lru_cache(maxsize=8192)
def _parse_pattern(pattern: str) -> tuple:
    r"""
    解析模式字符串，返回 (基础词, 正则表达式, 是否有可选后缀)

    例如:
    - "undead * (mobs)" -> ("undead", r"undead\s+\w+(?:\s+mobs)?", True)
    - "baby *" -> ("baby", r"baby(?:\s+\w+)?", False)
    """

    # 提取可选后缀 (xxx)
    optional_suffix = ""
    has_optional = False
    if pattern.endswith(")"):
        match = re.search(r'\(([^)]+)\)$', pattern)
        if match:
            optional_suffix = match.group(1)
            pattern = pattern[:match.start()].strip()
            has_optional = True

    # 计算 * 的数量
    star_count = pattern.count("*")
    base_term = pattern.replace("*", "").strip()

    # 构建正则表达式
    if star_count == 0:
        # 无通配符，精确匹配
        regex_pattern = re.escape(pattern)
    else:
        parts = pattern.split("*")
        regex_parts = []
        for i, part in enumerate(parts):
            part = part.strip()
            if part:
                regex_parts.append(re.escape(part))
            if i < len(parts) - 1:  # 不是最后一个
                # * 匹配 0-1 个词
                regex_parts.append(r"(?:\s+\w+)?")
        regex_pattern = "".join(regex_parts)

    # 添加可选后缀
    if has_optional:
        regex_pattern += r"(?:\s+" + re.escape(optional_suffix) + r")?"

    return (base_term, regex_pattern, has_optional)


_OPTIONAL_SUFFIX_RE = re.compile(r"\(([^)]+)\)$")
_TERM_WORD_RE = re.compile(r"[a-z0-9][a-z0-9'&:+-]*")
_TEXT_NOISE_RE = re.compile(r"[A-Za-z0-9\u4e00-\u9fff]")
# 词尾允许的英文变形，避免 Striders / Snapshot(s) 之类漏匹配；
# 同时挡住 Firework 这类"长词里套短词"的误命中
_INFLECTIONS = ("'s", "es", "ed", "ing", "s")
# 桶键取首词前 N 个字符：既能按整词前缀命中，也允许复数等变形
_BUCKET_PREFIX = 3


def _looks_like_pattern(term: str) -> bool:
    return "*" in term or bool(_OPTIONAL_SUFFIX_RE.search(term))


def _bucket_key(word: str) -> str:
    return word[:_BUCKET_PREFIX]


def _build_term_index(glossary: dict) -> dict:
    """把词表编译成索引：字面量按首词前缀建桶，通配符条目单独留作正则

    逐条 `re.finditer` 的写法在 5000 条词表上要 400ms/批，建桶后是 0.1ms/批。
    """
    literal = {}
    patterned = []
    for tier, layer in (
        ("hard", glossary.get("terms")),
        ("soft", glossary.get("soft")),
        ("soft_strict", glossary.get("soft_strict")),
    ):
        for term, zh in (layer or {}).items():
            if not term or not zh:
                continue
            low = term.lower()
            first_word = _TERM_WORD_RE.match(low)
            if _looks_like_pattern(term):
                base, regex, _ = _parse_pattern(term)
                patterned.append((regex, base, zh, tier))
                continue
            if first_word is None or len(first_word.group(0)) < _BUCKET_PREFIX:
                # 以符号开头或首词过短的极少数条目退回正则匹配
                patterned.append((re.escape(low), term, zh, tier))
                continue
            literal.setdefault(_bucket_key(first_word.group(0)), []).append((low, term, zh, tier))
    for bucket in literal.values():
        bucket.sort(key=lambda c: -len(c[0]))   # 同桶内优先匹配更长的词条
    return {"literal": literal, "patterned": patterned}


_TERM_INDEX_CACHE = {}


def _get_term_index(glossary: dict) -> dict:
    """按对象身份缓存索引（生产环境词表是单例，只建一次）"""
    cached = _TERM_INDEX_CACHE.get(id(glossary))
    if cached is not None and cached[0] is glossary:
        return cached[1]
    index = _build_term_index(glossary)
    if len(_TERM_INDEX_CACHE) >= 8:
        _TERM_INDEX_CACHE.clear()
    _TERM_INDEX_CACHE[id(glossary)] = (glossary, index)   # 持引用，避免 id 被复用
    return index


def _is_term_boundary(text_lower: str, end: int) -> bool:
    """命中右侧必须是词边界（允许英文复数/时态后缀）"""
    if end >= len(text_lower):
        return True
    if not (text_lower[end].isalnum() or text_lower[end] == "'"):
        return True
    return text_lower.startswith(_INFLECTIONS, end)


def _iter_term_matches(text: str, index: dict):
    low = text.lower()
    for match in _TERM_WORD_RE.finditer(low):
        for low_term, term, zh, tier in index["literal"].get(_bucket_key(match.group(0)), ()):
            start = match.start()
            end = start + len(low_term)
            if low.startswith(low_term, start) and _is_term_boundary(low, end):
                yield start, end, term, zh, tier
    for regex, base, zh, tier in index["patterned"]:
        for match in re.finditer(regex, text, re.IGNORECASE):
            yield match.start(), match.end(), base, zh, tier


def _collect_matches(text: str, index: dict) -> list:
    """收集全部命中并按"位置优先、同位置取最长"去重叠"""
    if not text:
        return []
    matches = sorted(_iter_term_matches(text, index), key=lambda m: (m[0], -(m[1] - m[0])))
    kept = []
    last_end = -1
    for match in matches:
        if match[0] < last_end:
            continue
        kept.append(match)
        last_end = match[1]
    return kept


def find_relevant_terms(text: str, glossary: dict) -> dict:
    """查找文本中出现的专业术语

    支持模糊匹配: * 表示0-1个词, (xxx) 表示可选后缀；
    词条重叠时优先匹配更长的（如 "Java Edition" 优先于 "Edition"）。

    Args:
        text: 待翻译的文本
        glossary: 词汇表字典 {"terms": {...}, "soft": {...}, "placeholders": {...}}

    Returns:
        相关术语的字典 {基础词: 中文}
    """
    if not text or not glossary:
        return {}
    return {term: zh for _, _, term, zh, _ in _collect_matches(text, _get_term_index(glossary))}


def _is_standalone(text: str, start: int, end: int) -> bool:
    """判断命中是否"整段独立出现"（前后没有字母/数字/汉字）"""
    return not _TEXT_NOISE_RE.search(text[:start]) and not _TEXT_NOISE_RE.search(text[end:])


def select_relevant_terms(text, glossary: dict) -> dict:
    """按分层策略挑选要注入的术语

    - hard：命中即注入（多词专有名词）
    - soft：整段独立出现，或原文大小写与词条完全一致时注入
    - soft_strict：仅在整段独立出现时注入（Speed→迅捷，而句中的 speed 是"速度"）

    Args:
        text: 单个文本，或文本列表（列表中每项单独判定"独立出现"）

    Returns:
        {英文: {"zh": 译名, "tier": 层级, "standalone": 是否独立出现}}
    """
    if not text or not glossary:
        return {}
    items = [text] if isinstance(text, str) else list(text)
    index = _get_term_index(glossary)

    chosen = {}
    for item in items:
        if not item:
            continue
        for start, end, term, zh, tier in _collect_matches(item, index):
            standalone = _is_standalone(item, start, end)
            if tier == "soft_strict" and not standalone:
                continue
            if tier == "soft" and not (standalone or item[start:end] == term):
                continue
            info = chosen.get(term)
            if info is None:
                chosen[term] = {"zh": zh, "tier": tier, "standalone": standalone}
            elif standalone:
                info["standalone"] = True
    return chosen


def build_glossary_prompt(relevant_terms: dict, placeholders: dict = None,
                          soft_terms: dict = None, ambiguous: dict = None) -> str:
    """根据相关术语构建提示词片段，支持占位符替换

    Args:
        relevant_terms: 强制译名 {英文: 中文}
        placeholders: 占位符配置 {占位符: 说明}
        soft_terms: 条件译名 {英文: 中文}，用于"仅当指游戏术语时"的提示
        ambiguous: 同英文多译名记录 {英文: {"primary": ..., "others": [...]}}

    Returns:
        提示词字符串
    """
    relevant_terms = relevant_terms or {}
    soft_terms = soft_terms or {}
    if not relevant_terms and not soft_terms:
        return ""

    placeholders = placeholders or {}
    ambiguous = ambiguous or {}

    def _format(en: str, zh: str) -> str:
        zh_expanded = zh
        # 将占位符替换为对应的说明文字或英文原词
        for placeholder, description in placeholders.items():
            if placeholder in zh_expanded:
                if placeholder == "(*)":
                    zh_expanded = zh_expanded.replace(placeholder, f"({en})")
                else:
                    zh_expanded = zh_expanded.replace(placeholder, f"({description})")
        note = ambiguous.get(en) or {}
        if note.get("others"):
            zh_expanded += f"（另有官方译名：{'／'.join(note['others'])}，按语境选择）"
        return f"  - {en} → {zh_expanded}"

    parts = []
    if relevant_terms:
        parts.append("\n专业术语对照（请严格使用以下译名）：\n"
                     + "\n".join(_format(en, zh) for en, zh in relevant_terms.items()))
    if soft_terms:
        parts.append("\n术语提示（仅当该词在此处指游戏术语时使用译名，否则按普通词翻译）：\n"
                     + "\n".join(_format(en, zh) for en, zh in soft_terms.items()))
    return "".join(parts)


def build_glossary_prompt_for(text, glossary: dict, label: str = "") -> str:
    """挑选术语并生成提示词片段，无命中时返回空串

    Args:
        text: 单个文本或文本列表
        glossary: 词汇表字典
        label: 日志前缀（如 "批次 3"）
    """
    selected = select_relevant_terms(text, glossary)
    if not selected:
        return ""
    hard_terms = {en: i["zh"] for en, i in selected.items() if i["tier"] == "hard"}
    soft_terms = {en: i["zh"] for en, i in selected.items() if i["tier"] != "hard"}
    prompt = build_glossary_prompt(
        hard_terms, glossary.get("placeholders"), soft_terms, glossary.get("ambiguous")
    )
    prefix = f"[词汇表] {label} " if label else "[词汇表] "
    log_debug(f"{prefix}添加 {len(selected)} 个术语（强制 {len(hard_terms)}／提示 {len(soft_terms)}）")
    return prompt


# ── 译名一致性校验（方案 C）──────────────────────────
#
# 只校验"强制层"(hard) 且译名是纯中文短词的条目：
#   * 提示层(soft) 本来就是"看语境"，模型不用它是对的，校验会误判
#   * "Minecraft: 基岩版"、"混沌立方(*)"这类值没法做包含判断
# 收敛性由三点保证，不依赖重试纪律：
#   1. 判定是纯本地子串包含，同一输入永远同一结论，不存在 A/B 振荡
#   2. 轮数固定（默认 1 轮），代码里是 for 不是 while
#   3. 只重译仍未通过的条目，且新译文"通过校验才替换"，结果单调不变差

_VERIFIABLE_ZH_RE = re.compile(r"[\u4e00-\u9fff]{2,12}")
_PLACEHOLDER_MARKS = ("(*)", "(~)", "(-)")


def _verification_core(zh: str) -> str | None:
    """取出可用于包含判断的译名；说明性/带占位符/含 ASCII 的值返回 None"""
    if not zh:
        return None
    core = zh.strip()
    if any(mark in core for mark in _PLACEHOLDER_MARKS):
        return None
    # 纯中文短词才校验：排除 "只有是状态效果时译为…" 这类说明和 "Minecraft: 基岩版"
    return core if _VERIFIABLE_ZH_RE.fullmatch(core) else None


def select_verifiable_terms(text, glossary: dict) -> dict:
    """挑出"承诺必用且校验得动"的译名 {英文: 中文}"""
    if not text or not glossary:
        return {}
    ambiguous = glossary.get("ambiguous") or {}
    verifiable = {}
    for en, info in select_relevant_terms(text, glossary).items():
        if info["tier"] != "hard" or en in ambiguous:
            continue
        core = _verification_core(info["zh"])
        if core:
            verifiable[en] = core
    return verifiable


def find_missing_terms(source: str, translated: str, glossary: dict) -> dict:
    """返回译文中缺失的官方译名 {英文: 译名}"""
    if not source or not translated:
        return {}
    return {
        en: zh
        for en, zh in select_verifiable_terms(source, glossary).items()
        if zh not in translated
    }


def repair_glossary_misses(items, translations: dict, glossary: dict, run_batch,
                           prompts: dict, max_rounds: int = 1, max_items: int = 20) -> dict:
    """校验并对未使用官方译名的条目做定点重译（有界、单调）

    Args:
        items: [{"id": "t0000", "text": ...}, ...]
        translations: {translate_idx: 译文}
        glossary: 词汇表
        run_batch: (batch_items, system_prompt) -> {translate_idx: 译文}
        prompts: 配置里的 prompts 段（取 translate_blocks_system）
        max_rounds: 最多重译轮数（0 表示只校验不重译）
        max_items: 每轮最多重译多少条

    Returns:
        更新后的 translations（原地修改并返回）
    """
    if not items or not glossary or max_rounds <= 0:
        return translations

    total_repaired = 0
    for round_no in range(max_rounds):
        misses = {}
        for idx, item in enumerate(items):
            missing = find_missing_terms(item["text"], translations.get(idx, ""), glossary)
            if missing:
                misses[idx] = missing
        if not misses:
            break

        batch, notes = [], []
        for idx, missing in list(misses.items())[:max_items]:
            item = items[idx]
            batch.append(item)
            notes.append(
                f"  - {item['id']}: " + "；".join(f"{en} 必须译为「{zh}」" for en, zh in missing.items())
            )
        repair_prompt = prompts["translate_blocks_system"] + (
            "\n以下条目漏用了指定译名，请重新翻译。必须让「」里的中文原样出现在译文中：\n"
            + "\n".join(notes)
        )
        fixed = run_batch(batch, repair_prompt) or {}

        applied = 0
        for item in batch:
            idx = int(str(item["id"])[1:])
            new_text = fixed.get(idx)
            if not new_text:
                continue
            if find_missing_terms(item["text"], new_text, glossary):
                continue   # 重译仍不合规 → 丢弃，保留旧译文，绝不来回横跳
            translations[idx] = new_text
            applied += 1

        total_repaired += applied
        log_info(f"[词汇表校验] 第 {round_no + 1} 轮: {len(misses)} 项译名缺失，"
              f"重译 {len(batch)} 项，修复 {applied} 项")
        if applied == 0:
            break   # 模型不配合，再试也是白烧 token

    remaining = sum(
        1 for idx, item in enumerate(items)
        if translations.get(idx) and find_missing_terms(item["text"], translations[idx], glossary)
    )
    if remaining:
        log_info(f"[词汇表校验] 仍有 {remaining} 项未使用官方译名（已重译 {total_repaired} 项），放行并保留原译")
    return translations


# ── 工具函数 ─────────────────────────────────────────
