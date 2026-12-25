"""Dual-channel Chinese (jieba + CJK bigrams) and identifier-preserving tokenizer."""

from __future__ import annotations

import re

import jieba

# Silence jieba startup log noise
jieba.setLogLevel(20)

CJK_RUN_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]+")
# Preserve code identifiers, paths, env vars, error codes, versions, ports, flags
IDENT_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_./:-]*[A-Za-z0-9]|[A-Za-z0-9]+")

ZH_STOPWORDS = frozenset(
    "的 了 和 是 在 我 你 他 她 它 们 这 那 有 就 都 也 而 及 与 或 被 把 给 对 从 到 为 吗 呢 啊 吧 呀 么 怎么 什么 为什么 如何 哪些 哪个 一下 一个 一些 可以 需要 应该 不要 不会 没有 已经 还是 但是 如果 因为 所以".split()
)

EN_STOPWORDS = frozenset(
    (
        "a an and are as at be been being but by can could did do does during each few for "
        "from further had has have he her here hers him his how if in into is it its me more "
        "most my no nor not of on once only or other our out over own same she should so some "
        "such than that the their theirs them then there these they this those through to too "
        "under until up us very was we were what when where which while who whom why will with "
        "would you your yours also about above after again against all any because before below "
        "between both"
    ).split()
)

_EN_WORD_RE = re.compile(r"[A-Za-z0-9]+")


def is_code_identifier_raw(raw: str) -> bool:
    """Return True when raw token looks like code/symbol/path/version rather than plain prose."""
    cleaned = raw.strip(".:/-")
    if not cleaned:
        return False
    if any(ch in cleaned for ch in "_./:-"):
        return True
    if any(ch.isdigit() for ch in cleaned):
        return True
    # camelCase / PascalCase / ALL_CAPS acronyms (e.g. FooAlphaSym, MCP, SQL, WAL)
    if len(cleaned) >= 2 and any(ch.isupper() for ch in cleaned[1:]):
        return True
    return False


_CODE_PREFIX_NUM_RE = re.compile(r"^(?:[A-Z]{2,}-\d{2,}(?:-\d+)*|[A-Z]{1,3}\d{3,})$")


def is_english_prose_query(query: str) -> bool:
    """Return True when query contains no CJK and no structured code/path/error-code/camelCase identifiers."""
    if not query or CJK_RUN_RE.search(query):
        return False
    has_alpha = False
    for m in IDENT_RE.finditer(query):
        raw = m.group(0).strip(".:/-")
        if not raw:
            continue
        if any(ch.isalpha() for ch in raw):
            has_alpha = True
        if any(ch in raw for ch in "_./:"):
            return False
        # Route error codes / CVEs / alphanumeric symbols (e.g. CVE-2024-1234, ERR-1234, E501) to exact-anchor fts_zh.
        if _CODE_PREFIX_NUM_RE.match(raw):
            return False
        if len(raw) >= 2 and any(ch.isupper() for ch in raw[1:]) and not raw.isupper():
            return False
    return has_alpha


def extract_en_query_terms(query: str, *, max_terms: int = 24) -> list[str]:
    """Return deduplicated lowercase English terms with stopwords removed (fallback keeps originals)."""
    raw_terms = [m.group(0).lower() for m in _EN_WORD_RE.finditer(query)]
    if not raw_terms:
        return []
    filtered: list[str] = []
    seen: set[str] = set()
    for t in raw_terms:
        if t in EN_STOPWORDS or t in seen:
            continue
        seen.add(t)
        filtered.append(t)
        if len(filtered) >= max_terms:
            break
    if filtered:
        return filtered
    dedup: list[str] = []
    for t in raw_terms:
        if t not in seen:
            seen.add(t)
            dedup.append(t)
            if len(dedup) >= max_terms:
                break
    return dedup


def extract_code_ident_terms(query: str) -> list[str]:
    """Return deduplicated lowercase tokens that genuinely look like code/symbol identifiers."""
    out: list[str] = []
    seen: set[str] = set()
    for m in IDENT_RE.finditer(query):
        raw = m.group(0).strip(".:/-")
        if not raw or not is_code_identifier_raw(raw):
            continue
        low = raw.lower()
        if low not in seen:
            seen.add(low)
            out.append(low)
    return out


def tokenize_jieba_and_idents(text: str) -> str:
    """Produce space-separated tokens preserving exact code identifiers + jieba search segments."""
    tokens: list[str] = []
    for m in IDENT_RE.finditer(text):
        raw = m.group(0).strip(".:/-")
        if not raw:
            continue
        low = raw.lower()
        tokens.append(low)
        if any(sep in low for sep in ("/", ":", "-", ".", "_")):
            for part in re.split(r"[/:\-._]+", low):
                if len(part) >= 2 and part != low:
                    tokens.append(part)
    for run in CJK_RUN_RE.findall(text):
        for w in jieba.cut_for_search(run):
            w = w.strip()
            if w:
                tokens.append(w)
    return " ".join(tokens)


def tokenize_cjk_bigrams(text: str) -> str:
    """Produce CJK character bigrams (and unigrams for 1-char runs) to cover mid-sentence substrings."""
    grams: list[str] = []
    for run in CJK_RUN_RE.findall(text):
        if len(run) == 1:
            grams.append(run)
        else:
            for i in range(len(run) - 1):
                grams.append(run[i : i + 2])
            if len(run) <= 4:
                grams.append(run)
    return " ".join(grams)


def extract_query_terms(query: str) -> tuple[list[str], list[str], list[str]]:
    """Return (ident_terms, zh_word_terms, cjk_bigrams) for dual-FTS matching."""
    ident_terms: list[str] = []
    seen_i: set[str] = set()
    for m in IDENT_RE.finditer(query):
        raw = m.group(0).strip(".:/-")
        if not raw:
            continue
        low = raw.lower()
        if low not in seen_i:
            seen_i.add(low)
            ident_terms.append(low)

    zh_terms: list[str] = []
    seen_z: set[str] = set()
    cjk_bigrams: list[str] = []
    seen_g: set[str] = set()
    for run in CJK_RUN_RE.findall(query):
        for w in jieba.cut(run, cut_all=False):
            w = w.strip()
            if not w or w in ZH_STOPWORDS:
                continue
            if len(w) == 1 and len(run) >= 3:
                continue
            if w not in seen_z:
                seen_z.add(w)
                zh_terms.append(w)
        if len(run) == 1:
            if run not in seen_g:
                seen_g.add(run)
                cjk_bigrams.append(run)
        else:
            for i in range(len(run) - 1):
                g = run[i : i + 2]
                if g not in ZH_STOPWORDS and g not in seen_g:
                    seen_g.add(g)
                    cjk_bigrams.append(g)
    return ident_terms, zh_terms, cjk_bigrams


def extract_cjk_phrase_runs(query: str, *, min_chars: int = 2, max_chars: int = 16) -> list[list[str]]:
    """Return ordered, non-deduplicated CJK bigram sequences per contiguous CJK run.

    Preserves exact contiguous substring boundaries so FTS5 phrase queries never bridge
    across punctuation or drop repeated bigrams.
    """
    runs: list[list[str]] = []
    for run in CJK_RUN_RE.findall(query):
        if len(run) < min_chars or len(run) > max_chars:
            continue
        grams = [run[i : i + 2] for i in range(len(run) - 1)]
        if grams:
            runs.append(grams)
    return runs


def fts_quote(term: str) -> str:
    return '"' + term.replace('"', '""') + '"'


__all__ = [
    "CJK_RUN_RE",
    "EN_STOPWORDS",
    "IDENT_RE",
    "ZH_STOPWORDS",
    "extract_code_ident_terms",
    "extract_en_query_terms",
    "is_code_identifier_raw",
    "is_english_prose_query",
    "tokenize_jieba_and_idents",
    "tokenize_cjk_bigrams",
    "extract_query_terms",
    "extract_cjk_phrase_runs",
    "fts_quote",
]
