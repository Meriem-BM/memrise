import re
from collections.abc import Iterator

from memrise.ports.providers import ExtractedMemoryCandidate

_SECRET_PATTERNS = (
    re.compile(r"(?:secret|passwd|password)[\"']?\s*[:=]\s*\S+", re.IGNORECASE),
    re.compile(r"(?:secret|password)\s+is\s+(?=\S*\d)\S{6,}", re.IGNORECASE),
    # Keys and tokens carry digits; requiring one keeps prose like "token: refresh" usable.
    re.compile(r"(?:api[ _-]?key|token)[\"']?\s*[:=]\s*(?=\S*\d)\S{8,}", re.IGNORECASE),
    re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{16,}", re.IGNORECASE),
    re.compile(r"\bsk-[A-Za-z0-9_-]{16,}"),
    re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    re.compile(r"\b(?:gh[pousr]_|github_pat_)[A-Za-z0-9_]{20,}"),
    re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}"),
    re.compile(r"\bAIza[A-Za-z0-9_-]{30,}"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\."),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"\b[a-z][a-z0-9+.-]*://[^\s:/@]*:[^\s@/]+@", re.IGNORECASE),
)


def contains_secret_like_text(text: str) -> bool:
    return any(pattern.search(text) for pattern in _SECRET_PATTERNS)


def candidate_contains_secret(candidate: ExtractedMemoryCandidate) -> bool:
    """Check every candidate field that would be stored, indexed, or embedded."""
    texts = [
        candidate.subject,
        candidate.content,
        candidate.evidence_quote,
        candidate.search_text or "",
        candidate.embedding_text or "",
        *_flatten(candidate.structured_value),
        *_flatten(candidate.applicability),
    ]
    return any(contains_secret_like_text(text) for text in texts)


def _flatten(value: object, label: str = "") -> Iterator[str]:
    if isinstance(value, dict):
        for key, item in value.items():
            yield from _flatten(item, str(key))
    elif isinstance(value, list):
        for item in value:
            yield from _flatten(item, label)
    elif value is not None:
        yield f"{label}: {value}"
