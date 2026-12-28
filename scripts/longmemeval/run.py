"""Run the benchmark. See docs/retrieval-evaluation.md for how to read the result."""

import argparse
import asyncio
import json
import os
import re
import socket
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass
from pathlib import Path

import httpx
import uvicorn
from scripts.longmemeval.dataset import Question, load_sample
from scripts.longmemeval.dry_run import dry_run_upstream
from scripts.longmemeval.proxy import SpendingProxy, paid_upstream

from memrise import Memrise
from memrise.runtime.bootstrap import build_postgres_memory
from memrise.runtime.settings import MemorySettings

AGENT_ID = "longmemeval"
JUDGE_PROMPT = """You grade an assistant's answer against a reference answer.
Reply with exactly one word: yes or no.
Say yes if the response contains the reference answer, is equivalent to it, or states every
fact needed to reach it. For counts of days, weeks or months accept an error of one.
Say no if the response is wrong, incomplete, or says the information is missing.
If the reference describes a preference, say yes when the response respects it; it does not
need to mention every point.
If the question is marked unanswerable, say yes only when the response says that the
information is missing or was never mentioned."""


@dataclass(frozen=True, slots=True)
class Result:
    question_id: str
    question_type: str
    unanswerable: bool
    question: str
    reference: str
    answer: str
    correct: bool
    evidence_turns: int
    # Evidence turns that produced a memory, and that reached the answer's context.
    evidence_stored: int
    evidence_retrieved: int
    memories: int
    failed_extractions: int


async def ingest(memory: Memrise, question: Question, namespace: str) -> tuple[set[str], int]:
    """Store each session in order; return the evidence episode ids and failure count."""
    evidence: set[str] = set()
    failures = 0
    for session in question.sessions:
        for turn in session.turns:
            captured = await memory.capture(
                namespace_id=namespace,
                agent_id=AGENT_ID,
                user_id="user",
                session_id=session.id,
                events=[
                    {
                        "kind": "user_message" if turn.role == "user" else "agent_message",
                        "content": turn.content[:50_000],
                        "occurred_at": session.date,
                    }
                ],
            )
            if turn.is_evidence:
                evidence.update(captured.episode_ids)
            for job_id in captured.job_ids:
                job = await memory.jobs.get_job(job_id)
                assert job is not None
                try:
                    await memory.process_job(job)
                except Exception as exc:
                    if "402" in str(exc):
                        raise
                    failures += 1
                    print(f"  {question.id}: extraction failed: {type(exc).__name__}: {exc}"[:200])
                await memory.jobs.complete(job_id)
    return evidence, failures


async def ask(
    memory: Memrise,
    client: httpx.AsyncClient,
    model: str,
    question: Question,
    namespace: str,
    evidence: set[str],
    failures: int,
) -> Result:
    response = await memory.respond(
        namespace_id=namespace,
        agent_id=AGENT_ID,
        user_id="user",
        query=question.text,
        asked_at=question.date,
    )
    assert response.retrieval is not None
    selected = [*response.retrieval.critical, *response.retrieval.memories]
    retrieved = {episode for item in selected for episode in item.provenance_episode_ids}
    memories = await memory.list_memories(namespace_id=namespace, agent_id=AGENT_ID, user_id="user")
    stored: set[str] = set()
    for item in memories:
        explanation = await memory.explain(item.memory_id)
        stored.update(explanation.provenance_episode_ids)
    return Result(
        question_id=question.id,
        question_type=question.type,
        unanswerable=question.is_unanswerable,
        question=question.text,
        reference=question.answer,
        answer=response.answer,
        correct=await judge(client, model, question, response.answer),
        evidence_turns=len(evidence),
        evidence_stored=len(evidence & stored),
        evidence_retrieved=len(evidence & retrieved),
        memories=len(memories),
        failed_extractions=failures,
    )


async def judge(client: httpx.AsyncClient, model: str, question: Question, answer: str) -> bool:
    marker = "\nThis question is unanswerable." if question.is_unanswerable else ""
    response = await client.post(
        "chat/completions",
        json={
            "model": model,
            "temperature": 0,
            "messages": [
                {"role": "system", "content": JUDGE_PROMPT},
                {
                    "role": "user",
                    "content": f"Question: {question.text}{marker}\n"
                    f"Reference answer: {question.answer}\nResponse: {answer}",
                },
            ],
        },
    )
    response.raise_for_status()
    verdict = response.json()["choices"][0]["message"]["content"]
    return re.match(r"\W*yes\b", verdict, re.IGNORECASE) is not None


def summarize(results: list[Result]) -> dict[str, object]:
    groups: dict[str, list[Result]] = defaultdict(list)
    for result in results:
        groups["all"].append(result)
        groups["unanswerable" if result.unanswerable else result.question_type].append(result)
    summary: dict[str, object] = {}
    for name, group in groups.items():
        turns = sum(result.evidence_turns for result in group)
        summary[name] = {
            "questions": len(group),
            "accuracy": round(sum(result.correct for result in group) / len(group), 3),
            "evidence_stored": _share(sum(r.evidence_stored for r in group), turns),
            "evidence_retrieved": _share(sum(r.evidence_retrieved for r in group), turns),
        }
    return summary


def _share(count: int, total: int) -> float | None:
    return round(count / total, 3) if total else None


async def main(args: argparse.Namespace) -> None:
    source = MemorySettings()
    if source.database_url is None:
        raise SystemExit("DATABASE_URL must name a throwaway, migrated database")
    if args.dry_run:
        upstream = dry_run_upstream
    elif source.alibaba_cloud_api_key:
        upstream = paid_upstream(source.alibaba_cloud_base_url, source.alibaba_cloud_api_key)
    else:
        raise SystemExit("ALIBABA_CLOUD_API_KEY is required without --dry-run")
    cache = args.cache_dir / ("dry-run" if args.dry_run else "paid")
    proxy = SpendingProxy(upstream=upstream, cache_dir=cache, max_usd=args.max_usd)
    spent_before = proxy.spent
    listener = socket.create_server(("127.0.0.1", 0))
    base_url = f"http://127.0.0.1:{listener.getsockname()[1]}/v1"
    server = uvicorn.Server(uvicorn.Config(proxy.app, log_level="warning"))
    serving = asyncio.create_task(server.serve(sockets=[listener]))
    settings = source.model_copy(
        update={"alibaba_cloud_base_url": base_url, "alibaba_cloud_api_key": "local-proxy"}
    )
    memory = build_postgres_memory(settings)
    questions = load_sample(
        args.data, questions=args.questions, distractors=args.distractors, seed=args.seed
    )
    run_id = os.urandom(4).hex()
    slots = asyncio.Semaphore(args.concurrency)

    async with httpx.AsyncClient(base_url=f"{base_url}/", timeout=200) as client:

        async def run_question(question: Question) -> Result:
            async with slots:
                namespace = f"lme-{run_id}-{question.id}"
                evidence, failures = await ingest(memory, question, namespace)
                result = await ask(
                    memory,
                    client,
                    settings.qwen_memory_model,
                    question,
                    namespace,
                    evidence,
                    failures,
                )
                print(f"{question.id} {question.type}: {'yes' if result.correct else 'no'}")
                return result

        outcomes = await asyncio.gather(*map(run_question, questions), return_exceptions=True)
    server.should_exit = True
    await serving

    results = [outcome for outcome in outcomes if isinstance(outcome, Result)]
    errors = Counter(str(outcome)[:200] for outcome in outcomes if isinstance(outcome, Exception))
    report = {
        "settings": {
            "dry_run": args.dry_run,
            "questions": args.questions,
            "distractors": args.distractors,
            "seed": args.seed,
            "model": settings.qwen_memory_model,
        },
        "messages": sum(len(s.turns) for q in questions for s in q.sessions),
        "summary": summarize(results),
        "unfinished": errors,
        "usage": proxy.usage,
        "usd_this_run": round(proxy.spent - spent_before, 4),
        "usd_total": round(proxy.spent, 4),
    }
    print(json.dumps(report, indent=2))
    if args.out:
        full = {**report, "results": [asdict(result) for result in results]}
        args.out.write_text(json.dumps(full, indent=2, ensure_ascii=False), encoding="utf-8")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, required=True, help="longmemeval_s_cleaned.json")
    parser.add_argument("--questions", type=int, default=30)
    parser.add_argument("--distractors", type=int, default=6, help="unrelated sessions kept")
    parser.add_argument("--seed", type=int, default=7)
    parser.add_argument("--concurrency", type=int, default=8)
    parser.add_argument("--max-usd", type=float, default=1.0, help="cap on the cache's total cost")
    parser.add_argument("--cache-dir", type=Path, default=Path(".benchmarks/longmemeval"))
    parser.add_argument("--out", type=Path)
    parser.add_argument("--dry-run", action="store_true", help="no provider calls and no cost")
    return parser.parse_args()


if __name__ == "__main__":
    asyncio.run(main(parse_args()))
