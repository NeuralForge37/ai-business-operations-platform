"""Deterministic, size-bounded policy chunking and FTS5 / PostgreSQL search sanitization."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Sequence
from dataclasses import dataclass

from app.core.exceptions import ValidationDomainError
from app.models.policy import normalize_turkish_search_text
from app.schemas.policy import PolicySectionInput

MAX_POLICY_CONTENT_CHARS = 200_000
MIN_POLICY_CONTENT_CHARS = 10
MAX_CHUNKS_PER_POLICY = 200
MAX_SEARCH_QUERY_CHARS = 200
MAX_SEARCH_TOKENS = 12

_MARKDOWN_HEADING_RE = re.compile(r"^\s{0,3}(#{1,4})\s+(.+?)\s*$")
_CLAUSE_HEADING_RE = re.compile(
    r"^\s*((?:Madde|Bölüm|Bolum|Article|Section)\s+[A-Za-z0-9]+(?:\.[A-Za-z0-9]+)*)"
    r"(?:\s*[:\-–.]\s*(.+))?\s*$",
    re.IGNORECASE,
)
_NUMBERED_HEADING_RE = re.compile(
    r"^\s*([0-9]{1,2}(?:\.[0-9]{1,2})+)\s*[:\-–.]?\s+([^\d\s].{1,120})\s*$"
)
_SAFE_TOKEN_RE = re.compile(r"[a-z0-9]+")


@dataclass(frozen=True)
class PreparedPolicyChunk:
    """Single deterministic chunk anchored to a policy document version."""

    section_ref: str
    heading: str
    content: str
    search_text_normalized: str
    chunk_sha256: str
    chunk_order: int


@dataclass(frozen=True)
class PreparedPolicyPayload:
    """Canonical policy content hash and bounded ordered chunks ready for persistence."""

    canonical_content: str
    content_sha256: str
    chunks: tuple[PreparedPolicyChunk, ...]


def canonicalize_policy_text(raw: str) -> str:
    """Normalize line endings cleanly while rejecting NUL bytes and extreme sizes."""
    if "\x00" in raw:
        raise ValidationDomainError(
            "Policy text cannot contain NUL bytes.",
            error_code="INVALID_POLICY_CONTENT",
        )
    normalized = raw.replace("\r\n", "\n").replace("\r", "\n").strip()
    if len(normalized) < MIN_POLICY_CONTENT_CHARS:
        raise ValidationDomainError(
            f"Policy content must be at least {MIN_POLICY_CONTENT_CHARS} characters.",
            error_code="INVALID_POLICY_CONTENT",
        )
    if len(normalized) > MAX_POLICY_CONTENT_CHARS:
        raise ValidationDomainError(
            f"Policy content exceeds maximum length of {MAX_POLICY_CONTENT_CHARS} characters.",
            error_code="POLICY_CONTENT_TOO_LARGE",
        )
    return normalized


def compute_policy_content_sha256(canonical_content: str) -> str:
    """Return lowercase hex SHA-256 digest of canonical UTF-8 policy content."""
    return hashlib.sha256(canonical_content.encode("utf-8")).hexdigest()


def compute_chunk_sha256(content: str) -> str:
    """Return lowercase hex SHA-256 digest of chunk source content."""
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def _split_oversized_line(line: str, *, max_chunk_chars: int) -> list[str]:
    stripped = line.strip()
    if not stripped:
        return []
    if len(stripped) <= max_chunk_chars:
        return [stripped]

    parts: list[str] = []
    words = stripped.split()
    current = ""
    for word in words:
        if len(word) > max_chunk_chars:
            if current:
                parts.append(current)
                current = ""
            for idx in range(0, len(word), max_chunk_chars):
                parts.append(word[idx : idx + max_chunk_chars])
            continue
        candidate = f"{current} {word}" if current else word
        if len(candidate) <= max_chunk_chars:
            current = candidate
        else:
            parts.append(current)
            current = word
    if current:
        parts.append(current)
    return parts


def _split_text_bounded(text: str, *, max_chunk_chars: int) -> list[str]:
    """Split text deterministically at paragraph/line/word boundaries without altering source."""
    cleaned = text.strip()
    if not cleaned:
        return []
    if len(cleaned) <= max_chunk_chars:
        return [cleaned]

    units: list[str] = []
    for paragraph in re.split(r"\n{2,}", cleaned):
        para = paragraph.strip()
        if not para:
            continue
        if len(para) <= max_chunk_chars:
            units.append(para)
            continue
        for raw_line in para.split("\n"):
            units.extend(_split_oversized_line(raw_line, max_chunk_chars=max_chunk_chars))

    chunks: list[str] = []
    buf = ""
    for unit in units:
        sep = "\n\n" if buf else ""
        if len(buf) + len(sep) + len(unit) <= max_chunk_chars:
            buf = f"{buf}{sep}{unit}"
        else:
            if buf:
                chunks.append(buf)
            buf = unit
    if buf:
        chunks.append(buf)
    return chunks


def _parse_heading_line(line: str) -> tuple[str, str] | None:
    md_match = _MARKDOWN_HEADING_RE.match(line)
    if md_match is not None:
        heading_body = md_match.group(2).strip()[:200]
        clause_inside = _CLAUSE_HEADING_RE.match(heading_body)
        if clause_inside is not None:
            ref = clause_inside.group(1).strip()[:64]
            title = (clause_inside.group(2) or ref).strip()[:200]
            return ref, title
        num_inside = _NUMBERED_HEADING_RE.match(heading_body)
        if num_inside is not None:
            return f"Section {num_inside.group(1)}"[:64], num_inside.group(2).strip()[:200]
        return heading_body[:64], heading_body

    clause_match = _CLAUSE_HEADING_RE.match(line)
    if clause_match is not None:
        ref = clause_match.group(1).strip()[:64]
        title = (clause_match.group(2) or ref).strip()[:200]
        return ref, title

    num_match = _NUMBERED_HEADING_RE.match(line)
    if num_match is not None:
        return f"Section {num_match.group(1)}"[:64], num_match.group(2).strip()[:200]

    return None


def _build_prepared_chunk(
    *,
    policy_code: str,
    section_ref: str,
    heading: str,
    content: str,
    chunk_order: int,
) -> PreparedPolicyChunk:
    search_text = normalize_turkish_search_text(
        f"{policy_code} {section_ref} {heading} {content}"
    )
    return PreparedPolicyChunk(
        section_ref=section_ref[:64],
        heading=heading[:200],
        content=content,
        search_text_normalized=search_text,
        chunk_sha256=compute_chunk_sha256(content),
        chunk_order=chunk_order,
    )


def prepare_policy_chunks_from_text(
    *,
    policy_code: str,
    title: str,
    raw_content: str,
    max_chunk_chars: int = 1200,
) -> PreparedPolicyPayload:
    """Split untrusted raw policy text deterministically into bounded immutable chunks."""
    if max_chunk_chars < 200 or max_chunk_chars > 4000:
        raise ValidationDomainError(
            "max_chunk_chars must be between 200 and 4000.",
            error_code="INVALID_CHUNK_SIZE",
        )
    canonical = canonicalize_policy_text(raw_content)
    content_sha = compute_policy_content_sha256(canonical)
    norm_code = policy_code.strip().upper()
    default_heading = title.strip()[:200] or norm_code

    blocks: list[tuple[str, str, str]] = []
    cur_ref = "Section 1"
    cur_heading = default_heading
    cur_lines: list[str] = []
    fallback_idx = 1

    for line in canonical.split("\n"):
        parsed_head = _parse_heading_line(line)
        if parsed_head is not None:
            body_text = "\n".join(cur_lines).strip()
            if body_text:
                blocks.append((cur_ref, cur_heading, body_text))
                fallback_idx += 1
            cur_ref, cur_heading = parsed_head
            cur_lines = []
        else:
            cur_lines.append(line)

    tail_text = "\n".join(cur_lines).strip()
    if tail_text:
        blocks.append((cur_ref if blocks else f"Section {fallback_idx}", cur_heading, tail_text))
    elif not blocks:
        # Document consisted solely of heading line(s)
        blocks.append((cur_ref, cur_heading, canonical))

    prepared: list[PreparedPolicyChunk] = []
    for base_ref, heading, body in blocks:
        pieces = _split_text_bounded(body, max_chunk_chars=max_chunk_chars)
        for part_idx, piece in enumerate(pieces):
            chunk_order = len(prepared)
            if chunk_order >= MAX_CHUNKS_PER_POLICY:
                raise ValidationDomainError(
                    f"Policy produces more than {MAX_CHUNKS_PER_POLICY} chunks.",
                    error_code="TOO_MANY_POLICY_CHUNKS",
                )
            ref = (
                base_ref
                if len(pieces) == 1
                else f"{base_ref} (part {part_idx + 1})"[:64]
            )
            prepared.append(
                _build_prepared_chunk(
                    policy_code=norm_code,
                    section_ref=ref,
                    heading=heading,
                    content=piece,
                    chunk_order=chunk_order,
                )
            )

    if not prepared:  # pragma: no cover
        raise ValidationDomainError(
            "Policy produced zero searchable chunks.",
            error_code="INVALID_POLICY_CONTENT",
        )
    return PreparedPolicyPayload(
        canonical_content=canonical,
        content_sha256=content_sha,
        chunks=tuple(prepared),
    )


def prepare_policy_chunks_from_sections(
    *,
    policy_code: str,
    sections: Sequence[PolicySectionInput],
    max_chunk_chars: int = 1200,
) -> PreparedPolicyPayload:
    """Validate structured policy sections and produce bounded deterministic chunks."""
    if max_chunk_chars < 200 or max_chunk_chars > 4000:
        raise ValidationDomainError(
            "max_chunk_chars must be between 200 and 4000.",
            error_code="INVALID_CHUNK_SIZE",
        )
    if not sections:
        raise ValidationDomainError(
            "At least one policy section is required.",
            error_code="INVALID_POLICY_CONTENT",
        )

    norm_code = policy_code.strip().upper()
    canonical_sections: list[str] = []
    prepared: list[PreparedPolicyChunk] = []

    for sec in sections:
        sec_ref = sec.section_ref.strip()
        heading = sec.heading.strip()
        body = sec.content.replace("\r\n", "\n").replace("\r", "\n").strip()
        canonical_sections.append(f"[{sec_ref}] {heading}\n{body}")
        pieces = _split_text_bounded(body, max_chunk_chars=max_chunk_chars)
        for part_idx, piece in enumerate(pieces):
            chunk_order = len(prepared)
            if chunk_order >= MAX_CHUNKS_PER_POLICY:
                raise ValidationDomainError(
                    f"Policy produces more than {MAX_CHUNKS_PER_POLICY} chunks.",
                    error_code="TOO_MANY_POLICY_CHUNKS",
                )
            ref = (
                sec_ref
                if len(pieces) == 1
                else f"{sec_ref} (part {part_idx + 1})"[:64]
            )
            prepared.append(
                _build_prepared_chunk(
                    policy_code=norm_code,
                    section_ref=ref,
                    heading=heading,
                    content=piece,
                    chunk_order=chunk_order,
                )
            )

    canonical_full = canonicalize_policy_text("\n\n".join(canonical_sections))
    content_sha = compute_policy_content_sha256(canonical_full)
    return PreparedPolicyPayload(
        canonical_content=canonical_full,
        content_sha256=content_sha,
        chunks=tuple(prepared),
    )


def extract_safe_search_tokens(raw_query: str) -> tuple[str, ...]:
    """Fold Turkish/diacritics and strip ALL FTS operators/punctuation cleanly."""
    if "\x00" in raw_query:
        raise ValidationDomainError(
            "Search query cannot contain NUL bytes.",
            error_code="INVALID_SEARCH_QUERY",
        )
    stripped = raw_query.strip()
    if not stripped:
        raise ValidationDomainError(
            "Search query cannot be empty.",
            error_code="INVALID_SEARCH_QUERY",
        )
    if len(stripped) > MAX_SEARCH_QUERY_CHARS:
        raise ValidationDomainError(
            f"Search query cannot exceed {MAX_SEARCH_QUERY_CHARS} characters.",
            error_code="SEARCH_QUERY_TOO_LONG",
        )

    folded = normalize_turkish_search_text(stripped)
    tokens = tuple(_SAFE_TOKEN_RE.findall(folded))
    if not tokens:
        raise ValidationDomainError(
            "Search query must contain at least one alphanumeric search term.",
            error_code="INVALID_SEARCH_QUERY",
        )
    if len(tokens) > MAX_SEARCH_TOKENS:
        raise ValidationDomainError(
            f"Search query cannot exceed {MAX_SEARCH_TOKENS} search terms.",
            error_code="SEARCH_QUERY_TOO_MANY_TERMS",
        )
    return tokens


def build_safe_sqlite_fts5_match_expr(tokens: Sequence[str]) -> str:
    """Build a strictly literal double-quoted FTS5 expression bound to search_text_normalized."""
    if not tokens:
        raise ValueError("tokens cannot be empty.")
    safe_terms: list[str] = []
    for tok in tokens:
        if not _SAFE_TOKEN_RE.fullmatch(tok):
            raise ValueError(f"Unsafe FTS5 token rejected: {tok!r}")
        safe_terms.append(f'search_text_normalized : "{tok}"')
    return " AND ".join(safe_terms)


def build_safe_postgres_tsquery_input(tokens: Sequence[str]) -> str:
    """Build plain whitespace-joined token string for PostgreSQL plainto_tsquery."""
    if not tokens:
        raise ValueError("tokens cannot be empty.")
    for tok in tokens:
        if not _SAFE_TOKEN_RE.fullmatch(tok):
            raise ValueError(f"Unsafe tsquery token rejected: {tok!r}")
    return " ".join(tokens)
