"""Contextual Markdown-aware chunking with [project][type] title header."""

from __future__ import annotations

import re
from typing import Any

from subiculum.models import AtomRecord

HEADING_RE = re.compile(r"^\s*#{1,6}\s+")


def extract_retrieval_hints(frontmatter: dict[str, Any] | None) -> tuple[list[str], str]:
    """Extract optional grounded aliases list and 1-sentence summary from frontmatter."""
    if not isinstance(frontmatter, dict):
        return [], ""
    raw_aliases = frontmatter.get("aliases")
    aliases: list[str] = []
    if isinstance(raw_aliases, str):
        for part in raw_aliases.split(","):
            s = part.strip()
            if s:
                aliases.append(s)
    elif isinstance(raw_aliases, (list, tuple)):
        for item in raw_aliases:
            if item is not None:
                s = str(item).strip()
                if s:
                    aliases.append(s)
    raw_summary = frontmatter.get("summary")
    summary = str(raw_summary).strip() if isinstance(raw_summary, str) else ""
    return aliases[:8], summary[:300]


def chunk_atom_text(
    project_name: str,
    note_type: str,
    title: str,
    body: str,
    *,
    max_chars: int = 350,
    overlap: int = 60,
) -> list[str]:
    """Split Markdown body into contextual chunks prefixed with [project][type] title."""
    header = f"[{project_name}][{note_type}] {title}".strip()
    stripped = body.strip()
    if not stripped:
        return [header[:max_chars]]
    if max_chars <= 3:
        return [f"{header}\n{stripped}"[:max_chars]]
    max_header_chars = min(max_chars - 2, max(1, max_chars // 2))
    if len(header) > max_header_chars:
        header = header[:max_header_chars].rstrip()

    blocks: list[str] = []
    cur_heading = ""
    buf: list[str] = []

    def flush() -> None:
        nonlocal buf
        text = "\n".join(buf).strip()
        if text:
            blocks.append(
                f"{cur_heading}\n{text}".strip()
                if cur_heading and not text.startswith("#")
                else text
            )
        buf = []

    for line in stripped.splitlines():
        if HEADING_RE.match(line):
            flush()
            cur_heading = line.strip()
        elif not line.strip():
            flush()
        else:
            buf.append(line)
    flush()

    budget = max(1, max_chars - len(header) - 1)
    eff_overlap = min(max(0, overlap), max(0, budget // 2))
    chunks: list[str] = []
    acc = ""

    def _carry_tail(prev_text: str) -> str:
        if eff_overlap <= 0 or not prev_text:
            return ""
        tail = prev_text[-eff_overlap:].strip()
        if not tail:
            return ""
        # Prefer starting the overlap at a clean line boundary if available inside the tail
        nl = tail.find("\n")
        if 0 < nl < len(tail) - 10:
            tail = tail[nl + 1 :].strip()
        return tail

    for blk in blocks:
        if len(blk) > budget:
            if acc:
                chunks.append(f"{header}\n{acc}")
                acc = ""
            start = 0
            step = max(1, budget - eff_overlap)
            while start < len(blk):
                piece = blk[start : start + budget].strip()
                if piece:
                    chunks.append(f"{header}\n{piece}")
                if start + budget >= len(blk):
                    break
                start += step
        else:
            cand = f"{acc}\n\n{blk}" if acc else blk
            if len(cand) <= budget:
                acc = cand
            else:
                chunks.append(f"{header}\n{acc}")
                tail = _carry_tail(acc)
                if tail and (len(tail) + 2 + len(blk)) <= budget:
                    acc = f"{tail}\n\n{blk}"
                else:
                    acc = blk
    if acc:
        chunks.append(f"{header}\n{acc}")
    return chunks or [header[:max_chars]]


def build_atom_chunks(
    project_name: str,
    note_type: str,
    title: str,
    body: str,
    frontmatter: dict[str, Any] | None = None,
    *,
    max_chars: int = 350,
    overlap: int = 60,
) -> list[str]:
    """Chunk body with optional grounded aliases/summary hint chunks strictly respecting max_chars."""
    body_chunks = chunk_atom_text(
        project_name,
        note_type,
        title,
        body,
        max_chars=max_chars,
        overlap=overlap,
    )
    aliases, summary = extract_retrieval_hints(frontmatter)
    if not (aliases or summary):
        return body_chunks

    hint_parts: list[str] = []
    if summary:
        hint_parts.append(f"摘要: {summary}")
    if aliases:
        hint_parts.append("别名: " + " / ".join(aliases))
    hint_body = "\n".join(hint_parts)
    # Split hint text through the same budget-enforced chunker (capped at 2 hint chunks)
    hint_chunks = chunk_atom_text(
        project_name,
        note_type,
        title,
        hint_body,
        max_chars=max_chars,
        overlap=min(overlap, 30),
    )[:2]
    return [*hint_chunks, *body_chunks]


def chunk_atom(
    atom: AtomRecord,
    *,
    max_chars: int = 350,
    overlap: int = 60,
) -> list[str]:
    """Chunk an AtomRecord with its project, note_type, title, and optional grounded hints."""
    return build_atom_chunks(
        atom.project_name,
        atom.note_type,
        atom.title,
        atom.body,
        atom.frontmatter,
        max_chars=max_chars,
        overlap=overlap,
    )


__all__ = [
    "HEADING_RE",
    "extract_retrieval_hints",
    "chunk_atom_text",
    "build_atom_chunks",
    "chunk_atom",
]
