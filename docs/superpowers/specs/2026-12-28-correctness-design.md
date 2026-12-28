# Memrise correctness (stage 1)

Status: approved in conversation on 2026-12-28.

## Why

The architecture is sound, but an audit reproduced bugs that lose, corrupt, and leak memories
while every existing check passes. Ranking work is pointless until stored memory can be trusted.

## Approaches considered

1. **Fix in place, test first (chosen).** Keeps the ports, schema, and lifecycle model.
2. Rewrite the engine. Discards sound work and re-learns the same edge cases.
3. Add features first. Builds on corrupted data, so any benchmark gain is unreliable.

## Decisions approved by the owner

- An explicit `remember()` replaces the current value instead of contesting it.
- Similarity alone never merges facts whose numbers or names differ.
- Secret-looking text never becomes a memory. Episodes stay immutable, so the raw episode remains.

## Behaviour

**Jobs.** A `running` job whose lease expired is claimed again; one that has used all attempts is
marked `failed`. A worker that lost its lease cannot complete or fail the newer attempt. Enqueueing
a dedupe key whose job `failed` revives that job.

**Extraction.** All candidate stages of an episode are saved in one transaction. One failing
candidate does not stop the others, and a retry resumes `failed` stages. Replaying an idempotent
capture always ensures that the extraction job exists.

**Consolidation.** The job key covers scope and the newest episode, so new episodes allow a new
run. Episodes are read in order and consolidated separately per user and project.

**Reconciliation.** Version numbers follow the highest version of the memory. Superseding retires
every other live version. A neighbour found by similarity may only be reinforced, never contested
or superseded. Contested groups of any size resolve to one winner. Historical versions keep their
original status and validity window.

**Extracted restatements of a historical value** are still ignored unless the text signals a
change. Only an explicit write or an explicit change can bring an old value back.

**Retrieval.** `must_include` memories that do not fit the reserved 20% compete for the general
budget, and every one considered is recorded in the trace. The packed context stays in budget.

**Isolation.** The graph neighborhood returns only paths backed by live memories the caller can
see. As in `list_memories`, omitting `user_id` or `project_id` means "any".

**API.** Unknown retrievals return 404, rejected memories 422, and unexpected errors are logged
with a traceback. The body limit covers chunked requests. Every response has a request ID.

**Evaluation.** The labeled corpus uses oracle embeddings, so it tests fusion, not semantic
quality. The docs say so, and a lexical-only baseline is asserted separately.

## Not in this stage

Moving duplicate search into PostgreSQL, splitting large files, CI placement, and graph edge
cleanup in AGE are stage 2. A public benchmark and ranking changes are stage 3.
