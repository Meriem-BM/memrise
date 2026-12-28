"""Load LongMemEval and cut it down to an affordable, reproducible sample."""

import json
import random
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path


@dataclass(frozen=True, slots=True)
class Turn:
    role: str
    content: str
    is_evidence: bool


@dataclass(frozen=True, slots=True)
class Session:
    id: str
    date: datetime
    turns: list[Turn]


@dataclass(frozen=True, slots=True)
class Question:
    id: str
    type: str
    text: str
    answer: str
    date: datetime
    sessions: list[Session]

    @property
    def is_unanswerable(self) -> bool:
        return self.id.endswith("_abs")


def load_sample(path: Path, *, questions: int, distractors: int, seed: int) -> list[Question]:
    """Pick questions evenly across types, keeping evidence plus some unrelated sessions.

    Fewer unrelated sessions make the task easier than the full benchmark, so scores from
    a sample are only comparable with other runs that use the same settings.
    """
    by_type: dict[str, list[dict[str, object]]] = defaultdict(list)
    for raw in json.loads(path.read_text(encoding="utf-8")):
        by_type[raw["question_type"]].append(raw)
    rng = random.Random(seed)
    for group in by_type.values():
        rng.shuffle(group)
    chosen: list[dict[str, object]] = []
    while len(chosen) < questions and any(by_type.values()):
        for question_type in sorted(by_type):
            if by_type[question_type] and len(chosen) < questions:
                chosen.append(by_type[question_type].pop())
    return [_question(raw, distractors=distractors, seed=seed) for raw in chosen]


def _question(raw: dict, *, distractors: int, seed: int) -> Question:  # type: ignore[type-arg]
    evidence_ids = set(raw["answer_session_ids"])
    sessions = [
        Session(
            id=session_id,
            date=parse_date(date),
            turns=[
                Turn(turn["role"], turn["content"], bool(turn.get("has_answer")))
                for turn in turns
                if turn["content"].strip()
            ],
        )
        for session_id, date, turns in zip(
            raw["haystack_session_ids"],
            raw["haystack_dates"],
            raw["haystack_sessions"],
            strict=True,
        )
    ]
    others = [session for session in sessions if session.id not in evidence_ids]
    rng = random.Random(f"{seed}:{raw['question_id']}")
    kept = {session.id for session in rng.sample(others, min(distractors, len(others)))}
    return Question(
        id=raw["question_id"],
        type=raw["question_type"],
        text=raw["question"],
        answer=str(raw["answer"]),
        date=parse_date(raw["question_date"]),
        sessions=sorted(
            (session for session in sessions if session.id in evidence_ids | kept),
            key=lambda session: session.date,
        ),
    )


def parse_date(value: str) -> datetime:
    """Parse the dataset's "2023/05/30 (Tue) 23:40"."""
    day, _, time = value.split()
    return datetime.strptime(f"{day} {time}", "%Y/%m/%d %H:%M").replace(tzinfo=UTC)
