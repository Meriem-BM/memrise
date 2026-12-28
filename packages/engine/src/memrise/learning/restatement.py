"""Decide whether two similar sentences can state different facts.

Embeddings score "timeout is 30s" and "timeout is 60s" as near-identical, so similarity
alone must never merge two memories. These checks are deliberately conservative: a false
alarm keeps an extra memory, while a miss silently discards a fact.
"""

import re
from dataclasses import dataclass

_WORD = re.compile(r"[^\W_]+(?:[-'\u2019./@:_][^\W_]+)*")
_NUMBER = re.compile(r"\d+(?:[.,:]\d+)*")
_SENTENCE_START = re.compile(r"(?:^|[.!?]\s+)\W*(\w[^\s]*)")
_NEGATIONS = frozenset(
    {
        "not",
        "never",
        "no",
        "none",
        "without",
        "cannot",
        "avoid",
        "avoids",
        "stop",
        "stopped",
        "prohibited",
        "forbidden",
        "disallowed",
        "banned",
        "disabled",
    }
)
_FUNCTION_WORDS = frozenset(
    {"a", "an", "the", "its", "their", "his", "her", "our", "your", "is", "are", "was", "for", "to"}
    | {"of", "in", "on", "at", "by", "with", "as", "and", "will", "should", "must", "uses", "using"}
)


@dataclass(frozen=True, slots=True)
class Statement:
    subject: str
    content: str


def numbers_differ(left: str, right: str) -> bool:
    return set(_NUMBER.findall(left)) != set(_NUMBER.findall(right))


def facts_may_differ(left: Statement, right: Statement) -> bool:
    return (
        numbers_differ(left.content, right.content)
        or _is_negated(left.content) != _is_negated(right.content)
        or _name_different_things(left.content, right.content)
        or _names_other_subject(left, right)
        or _one_word_replaced(left.content, right.content)
    )


def _words(text: str) -> list[str]:
    return [word.casefold() for word in _WORD.findall(text)]


def _is_negated(text: str) -> bool:
    return any(word in _NEGATIONS or word.endswith(("n't", "n\u2019t")) for word in _words(text))


def _names(text: str) -> set[str]:
    """Proper names and identifiers: capitalised mid-sentence, or mixed like eu-west-1."""
    starts = {match.start(1) for match in _SENTENCE_START.finditer(text)}
    names: set[str] = set()
    for match in _WORD.finditer(text):
        word = match.group()
        capitalised = any(char.isupper() for char in word) and word != "I"
        inner_capital = any(char.isupper() for char in word[1:])
        identifier = any(char.isdigit() for char in word) and not word.isalnum()
        if identifier or inner_capital or (capitalised and match.start() not in starts):
            names.add(word.casefold())
    return names


def _name_different_things(left: str, right: str) -> bool:
    return bool(_names(left) - set(_words(right))) and bool(_names(right) - set(_words(left)))


def _names_other_subject(left: Statement, right: Statement) -> bool:
    """Each sentence mentions its own subject, and the other sentence never does."""
    left_words, right_words = _split_words(left.content), _split_words(right.content)
    left_own = _split_words(left.subject) & left_words
    right_own = _split_words(right.subject) & right_words
    return bool(left_own - right_words) and bool(right_own - left_words)


def _split_words(text: str) -> set[str]:
    return {part for part in re.split(r"[\W_]+", text.casefold()) if part}


def _one_word_replaced(left: str, right: str) -> bool:
    """Same sentence with one slot changed: "uses npm" and "uses pnpm"."""
    left_words, right_words = _words(left), _words(right)
    if len(left_words) != len(right_words):
        return False
    changed = [(a, b) for a, b in zip(left_words, right_words, strict=True) if a != b]
    if len(changed) != 1:
        return False
    before, after = changed[0]
    if before in _FUNCTION_WORDS and after in _FUNCTION_WORDS:
        return False
    return not _same_stem(before, after)


def _same_stem(left: str, right: str) -> bool:
    shorter, longer = sorted((left, right), key=len)
    return len(shorter) >= 4 and longer.startswith(shorter) and len(longer) - len(shorter) <= 3
