<p align="center">
  <img src="docs/logo.png" alt="Memrise" width="240" />
</p>

<p align="center">
  <b>Capture experience, recall what matters, forget what's stale</b>, so your agents get sharper every session.
</p>

---

Most agents forget everything the moment a session ends. **Memrise gives them a memory that lasts.** It captures what happens, keeps what matters, retires what goes stale, and surfaces the critical facts on demand, even inside a tight context window and across many turns and sessions.

Under the hood it's a **temporal, hybrid memory engine**. It stores raw experience as **immutable episodes**, distills durable knowledge into **versioned canonical memories**, projects accepted facts into a **temporal knowledge graph**, and retrieves by fusing **lexical, semantic, and graph** signals, then **learns from what actually helped**, without ever rewriting the truth it stored.

**PostgreSQL is the single source of truth.** Episodes, canonical memories, embeddings, full-text search, graph claims and projection, retrieval traces, feedback, and background jobs all live in one database.

---

## Table of contents

- [The problem this solves](#the-problem-this-solves)
- [System architecture](#system-architecture)
- [Models used for inference and embedding](#models-used-for-inference-and-embedding)
- [The write path: accumulating experience](#the-write-path-accumulating-experience)
- [The read path: recall under a context budget](#the-read-path-recall-under-a-context-budget)
- [Forgetting: keeping memory sharp over time](#forgetting-keeping-memory-sharp-over-time)
- [Outcome learning](#outcome-learning)
- [Deduplication and consolidation](#deduplication-and-consolidation)
- [Memory lifecycle](#memory-lifecycle)
- [Data model](#data-model)
- [API & SDK surface](#api--sdk-surface)
- [Quick start](#quick-start)
- [Repository map](#repository-map)
- [Development](#development)
- [Current limitations](#current-limitations)

---

## The problem this solves

An agent needs to "autonomously accumulate experience, remember user preferences, and make increasingly accurate decisions across multi-turn, cross-session interactions," which comes down to **efficient storage and retrieval**, **timely forgetting of outdated information**, and **recalling critical memories within limited context windows**.

Memrise maps each of those to a concrete mechanism:

| Focus                                      | How Memrise implements it                                                                                                                                                                                                                                                  |
| ------------------------------------------ | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **Efficient storage & retrieval**          | Immutable episodes vs. versioned canonical memories; three retrieval channels (exact-lexical FTS, semantic pgvector, temporal graph) fused with Reciprocal Rank Fusion; per-channel candidate caps so cost is bounded.                                                     |
| **Timely forgetting**                      | A background lifecycle job that expires memories past their validity interval, **decays usefulness on a 30-day half-life toward neutral**, resolves contested pairs, and supersedes facts through temporal reconciliation, history is preserved, never physically deleted. |
| **Recall within a limited context window** | A **critical-memory reservation** (up to 3 `must_include` facts within 20% of the token budget, packed first; more when relevant) plus a greedy token-budget packer and utility-aware ranking, so the constraints that matter survive even a small budget.                 |

---

## System architecture

Agents talk to Memrise only through the **HTTP API** and the **TypeScript SDK**, never to PostgreSQL directly. The Python engine owns all memory logic; the worker runs background jobs; PostgreSQL (with pgvector + Apache AGE) is the source of truth; Qwen models provide extraction, consolidation, answering, duplicate judging, and embeddings.

The diagram below is the target memory lifecycle; agents reach it through the Memory Gateway (the HTTP API + SDK).

![Memrise memory architecture](docs/memory-architecture.png)

---

## Models used for inference and embedding

All model access goes through the **Qwen adapter** (`packages/engine/src/memrise/integrations/qwen`), which speaks to **Alibaba Cloud DashScope** over its OpenAI-compatible endpoint. There is intentionally **no in-app model fallback**, capture, remember, retrieve, and respond require a configured API key.

| Purpose                                | Default model       | Config (env)           | Notes                                                                                                                                                                                  |
| -------------------------------------- | ------------------- | ---------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **Memory extraction & classification** | `qwen3.6-flash`     | `QWEN_MEMORY_MODEL`    | Reads episode text, proposes candidate memories with type + criticality, emits validated JSON (`memory_extraction_v2` prompt).                                                         |
| **Session consolidation**              | `qwen3.6-flash`     | `QWEN_MEMORY_MODEL`    | Replays a session's episodes to consolidate durable knowledge (`consolidation_v2` prompt).                                                                                             |
| **Agent answer generation**            | `qwen3.6-flash`     | `QWEN_MEMORY_MODEL`    | `POST /v1/agent/respond`: answers a query grounded in retrieved memories (`agent_answer_v2` prompt).                                                                                   |
| **Duplicate equivalence judge**        | `qwen3.6-flash`     | `QWEN_MEMORY_MODEL`    | Decides whether two ambiguous memories state the same thing when embeddings can't (`duplicate_judge_v1` prompt).                                                                       |
| **Embeddings**                         | `text-embedding-v4` | `QWEN_EMBEDDING_MODEL` | **1024 dimensions** (`QWEN_EMBEDDING_DIMENSIONS`), stored in a pgvector column and used for the semantic retrieval channel. Batched on the write path and cached for repeated queries. |

Connection is configured with `ALIBABA_CLOUD_API_KEY` and `ALIBABA_CLOUD_BASE_URL`; calls use a 30s timeout (`QWEN_TIMEOUT_SECONDS`) and up to 2 retries (`QWEN_MAX_RETRIES`). Hybrid Qwen models reason before answering by default and bill that as output, so Memrise turns it off unless `QWEN_ENABLE_THINKING=true`. Every stored memory version records the `embedding_model` and the extraction `model_name` / `prompt_version` for provenance.

---

## The write path: accumulating experience

An agent submits experience with `capture` (raw events, processed asynchronously) or `remember` (a direct fact). Both flow through the same pipeline: a cheap importance gate, LLM extraction + classification, deterministic validation, and **temporal reconciliation** against what is already known.

```mermaid
sequenceDiagram
  autonumber
  participant A as Agent
  participant API as FastAPI
  participant W as WriteService
  participant G as ImportanceGate
  participant Q as Qwen (extraction)
  participant R as Reconciler
  participant DB as PostgreSQL
  participant AGE as Apache AGE

  A->>API: capture(events) / remember(fact)
  API->>DB: persist immutable episode(s)
  API-->>A: 202 Accepted (job queued) / 201 Created

  Note over W,DB: worker picks up EXTRACT_EPISODE job
  W->>G: should_extract(text)?
  alt trivial (empty / 1–2 word ack, no marker)
    G-->>W: skip: no LLM call
  else durable content
    G-->>W: extract
    W->>Q: extract_memories(text, context)
    Q-->>W: candidates + classification (type, criticality)
    W->>W: deterministic guardrails (extraction_validation)
    W->>Q: embed_many(all candidates)  %% one batched round trip, 1024-d
    loop each candidate
      W->>R: decide(candidate vs. existing / semantic neighbor)
      R-->>W: ADD · REINFORCE · SUPERSEDE · CONTEST · NOOP
      W->>DB: write canonical memory version + search doc + embedding
      W->>DB: write graph claims (claims-first)
      W->>AGE: project accepted relations into temporal graph
    end
  end
```

Candidate embeddings are computed in a single batched provider call (`embed_many`), not one request per candidate, so extraction jobs drain faster.

**Importance gate** (`write/importance.py`): a recall-oriented pre-filter, not the precision layer. It only skips content that cannot hold durable knowledge (empty text, one- or two-word acknowledgements), while rescue markers like `always`, `never`, `must`, `use`, `prefer`, `decision`, `constraint` keep short imperatives ("use pnpm") in play. Everything else is handed to the LLM classifier to accept or reject.

**Reconciliation** (`learning/reconciliation.py`) is what makes memory temporal instead of append-only. Comparing a new candidate against the existing active memory yields one operation:

- **ADD**: no related memory exists yet.
- **REINFORCE**: same value again; adds evidence / confidence.
- **SUPERSEDE**: a newer value replaces an older one (driven by temporal cues like "used to", "now instead of", "no longer", "switched from", "corrected"). Every other live version is retained as `superseded`, never deleted. An explicit `remember()` always supersedes: it is a direct instruction, not an inference to weigh.
- **CONTEST**: a conflicting value arrives; both sides stay retrievable, ranked below settled facts, until resolved.
- **NOOP**: provider marked the candidate as noise.

**Secrets** (`write/secret_detection.py`): text that looks like a password, key, or token never becomes a memory, whatever sensitivity the model assigned. `remember()` answers `422 memory_rejected`; an extracted candidate is rejected and only the reason is kept.

**Failure recovery**: candidates are applied independently, so one failure does not discard the rest, and the job retry resumes only what is missing. A job whose worker died is claimed again after `MEMRISE_JOB_LEASE_SECONDS` (default 900).

Reconciliation is keyed on a memory's `subject`/`key`, so it would miss a restatement phrased under a different subject. To prevent that, the write path also runs a **scope-wide semantic nearest-neighbor check**: if a plain candidate is near-identical (by cosine) to an existing memory under a different subject/key, it reinforces that memory instead of creating a duplicate. Corrections and provider-flagged conflicts are exempt so they keep their own identity.

**Claims-first graph writes**: accepted relations are persisted in PostgreSQL (`graph_entities`, `graph_claims`) and then projected into the Apache AGE temporal graph. Graph edges are always projections of accepted memory versions, never written from raw episodes.

---

## The read path: recall under a context budget

`retrieve` takes a query, a **token budget**, an optional `task_type`, and a `limit`. It gathers **bounded** candidate sets from up to five channels, fuses them, ranks by utility, **reserves budget for critical memories**, and packs the final context, writing a full retrieval trace for every decision.

Two properties keep it fast under load. **Candidate generation is bounded and SQL-side**: each channel returns a capped result set (lexical/semantic/structured top ~50, critical top ~20, graph by traversed paths), so Python only ever ranks a few hundred candidates regardless of how many memories the scope holds, no full-scope scan. The independent channels run **concurrently** (`asyncio.gather`, each on its own database session), and the query embedding is served from a **bounded LRU cache** so repeated or near-identical queries skip a provider round trip.

```mermaid
flowchart TB
  Q[retrieve · query · token_budget · task_type] --> F{scope + lifecycle filter<br/>ACTIVE / CONTESTED · valid_from / valid_until}
  F --> C1[Critical lookup<br/>must_include]
  F --> C2[Structured match<br/>subject · key]
  F --> C3[Lexical FTS<br/>term overlap]
  F --> C4[Semantic<br/>pgvector cosine]
  F --> C5[Graph traversal<br/>Apache AGE · gated]

  C2 & C3 & C4 & C5 --> RRF[Weighted normalized RRF<br/>k = 60]
  RRF --> RR[Optional bounded reranker<br/>top 30 candidates]
  RR --> RANK[Relevance-first ranking<br/>+ bounded usefulness + confidence<br/>+ scope specificity + task match<br/>− contested penalty]

  C1 --> RES[Reserve critical budget<br/>20% of tokens · ≤ 3 facts]
  RES --> PACK
  RANK --> PACK[Greedy token-budget packer<br/>critical first, then ranked]
  PACK --> CTX[Packed context]
  PACK --> TRACE[(Retrieval trace<br/>per-item scores + tokens)]
```

**Channels** (`read/channels.py`)

| Channel               | Technology                                                                                             | Retrieval role                                                                                                                             |
| --------------------- | ------------------------------------------------------------------------------------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------ |
| **Critical lookup**   | Bounded SQL query over active `must_include` memories                                                  | Reserves space for non-negotiable constraints even when query overlap is weak.                                                             |
| **Structured match**  | Bounded SQL `LIKE` over normalized `subject` and `key`                                                 | Finds identifier-like memories before looser text matching.                                                                                |
| **Lexical / keyword** | `pg_textsearch` BM25 over memory content and extractor-provided search text                            | Finds and relevance-ranks exact terms such as names, flags, versions, and package names.                                                   |
| **Semantic**          | Qwen `text-embedding-v4` embeddings, 1024 dimensions, stored in pgvector with HNSW `vector_cosine_ops` | Finds memories with similar meaning; filtered HNSW uses configurable iterative scans and `ef_search`.                                      |
| **Graph**             | Apache AGE inside PostgreSQL, projected from accepted graph claims                                     | Finds related facts through entity/relation traversal; runs only when graph retrieval is useful and available, with clamped 1-2 hop paths. |

The channels are intentionally different: keyword finds the same words, semantic finds similar meaning, and graph finds related facts connected through entities and relations.

**Weighted Reciprocal Rank Fusion** (`RRF_K = 60`) combines the ranked channel outputs without averaging incomparable raw scores. Structured and lexical channels receive small identifier-oriented weights, and the result is normalized against the best possible per-channel score so later utility signals cannot overwhelm relevance merely because reciprocal ranks are numerically small:

```text
rrf_score(memory) =
  sum(channel_weight / (60 + channel_rank))
  / sum(channel_weight / 61)
```

An optional Qwen reranker can reorder the top 30 fused candidates before final ranking. It is disabled by default because it adds model latency and cost. It never expands the candidate set or bypasses scope and lifecycle filters.

**Relevance-first ranking** then adds bounded memory-quality signals on top of the normalized retrieval score:

```text
final_score =
  rrf_score
  + usefulness_score * 0.04
  + confidence * 0.03
  + scope_specificity
  + task_match_boost
  - contested_penalty
```

`scope_specificity` gives user-scoped memories `+0.01` and project-scoped memories `+0.02`; `task_match_boost` is `+0.02`; `contested_penalty` is `−0.02`. Semantic candidates below `0.20` similarity are discarded as channel noise. Outcome feedback changes usefulness only, so helpful memories rise in future ranking without rewriting their factual content.

The labeled 120-query quality gate and filtered-HNSW benchmark are documented in [`docs/retrieval-evaluation.md`](docs/retrieval-evaluation.md). The database benchmark compares HNSW profiles to exact pgvector neighbors, records Recall@k and p50/p95 latency, captures `EXPLAIN ANALYZE`, and recommends a pgvectorscale trial only after the corpus and performance thresholds justify it.

**Critical reservation + packing** is the answer to "recall critical memories within a limited context window." Before normal results are packed, up to **3** `must_include` memories, ranked by query relevance, are packed within **20% of the token budget**. Further rules that match the query may extend this to **50%**, so normal memories always keep room. Ranked normal memories follow, then any remaining rules that still fit. A rule larger than the whole budget cannot be included; the trace records every rule that was considered and left out.

Every retrieval persists a **trace** with each candidate's lexical/semantic/graph scores, usefulness, final rank, token count, and whether it was selected, the basis for both debugging and outcome learning.

---

## Forgetting: keeping memory sharp over time

Timely forgetting runs as the idempotent **`EXPIRE_MEMORIES`** background job (`learning/lifecycle.py`). Every step is safe to repeat and never physically deletes normal history.

```mermaid
flowchart LR
  J([EXPIRE_MEMORIES job]) --> E[Expire memories<br/>past valid_until]
  J --> D[Decay usefulness<br/>half-life 30d → neutral 0.5]
  J --> R[Resolve contested<br/>leader margin ≥ 0.15]
  J --> CE[Expire due<br/>graph claims + edges]
  D -.->|harmful drives usefulness below 0.05| AR[Archive version]
```

- **Validity expiry**: memories with a `valid_until` in the past move to `expired` but remain queryable as history.
- **Usefulness decay**: usefulness relaxes toward the neutral `0.5` on a **30-day half-life**: `factor = 0.5 ^ (elapsed / half_life)`. A memory must keep earning its rank through use, or it quietly fades in the ranking. Rows touched within the last 24h are skipped so decay runs are cheap no-ops.
- **Contested resolution**: contested versions settle on one winner once it leads every rival by a combined usefulness+confidence margin of `0.15`.
- **Harmful archival**: feedback that drives usefulness to `≤ 0.05` expires the version outright.
- **Graph hygiene**: claims end with the memory version that supports them, and projected edges end with their claim.

The result: outdated facts stop winning retrieval **without** losing the audit trail of what the agent once believed and why it changed.

---

## Outcome learning

After using retrieved context, an agent reports an outcome via `feedback`: **helpful**, **unused**, or **harmful**. This adjusts the **usefulness score only** on the memories (and graph edges) involved. It **never** changes factual content, truth confidence, lifecycle status, or validity intervals. Over many sessions, memories that repeatedly help rise; those that mislead sink and can be archived, which is how decisions get "increasingly accurate" without corrupting stored truth.

---

## Deduplication and consolidation

The same fact often arrives phrased many ways across turns and sessions ("Atlas switched to pnpm", "Atlas migrated its package manager to pnpm"). Reconciliation catches restatements under the same `subject`/`key`; everything else is handled by a layered dedup system so recall stays clean without ever losing information.

1. **Write-time prevention** (synchronous): a scope-wide embedding nearest-neighbor at write time reinforces an existing memory instead of storing a near-identical restatement (see the write path). Similarity alone is not enough: if the numbers, names, negation, or a single swapped word differ (`learning/restatement.py`), the facts stay separate.
2. **Embedding merge** (periodic `DEDUPE_MEMORIES` job): clusters same-scope active memories by cosine similarity (single-linkage, so a chain of paraphrases collapses together) and supersedes the weaker members into the strongest survivor. The same wording check applies to every pair.
3. **LLM equivalence judge** (same job): text-embedding-v4 compresses paraphrases, so genuinely equivalent memories can score _lower_ than distinct same-topic facts and no threshold separates them. Pairs in an ambiguous similarity band are handed to an LLM judge (`duplicate_judge_v1`) that decides equivalence from the text itself; confirmed pairs merge. The judge is precision-first ("when unsure, keep both") and bounded to a capped number of pairs per scope per run to stay cheap. Pairs it calls distinct are remembered in `distinct_memory_pairs`, so each pair is paid for once.

Every merge **supersedes**, never deletes: the weaker memory becomes `superseded` history pointing at its survivor. Contradictions are never merged; they stay separate for the contested lifecycle. Session `consolidate` also replays extraction and asks the model for cross-episode synthesis; deeper compression of episode clusters into higher-order lessons is not yet wired.

---

## Memory lifecycle

```mermaid
stateDiagram-v2
  [*] --> candidate: extracted
  candidate --> active: promoted
  candidate --> [*]: rejected / NOOP
  active --> superseded: SUPERSEDE (newer value)
  active --> contested: CONTEST (conflict)
  active --> expired: valid_until passed / harmful
  contested --> active: resolved (margin ≥ 0.15)
  contested --> superseded: correction wins
  active --> deleted: explicit delete
  superseded --> [*]: retained as history
  expired --> [*]: retained as history
```

**Dates.** Each capture event accepts an optional `occurred_at`, which matters when importing history; without it the capture time is used. Extraction resolves relative times ("yesterday") against it, the memory's `valid_from` keeps it, and every context line starts with that day. `POST /v1/agent/respond` accepts `asked_at` for questions such as "how long ago". A fact older than the live value never replaces it.

Statuses: `candidate → active → {superseded | contested | expired | deleted}`. Superseded and expired versions are **kept**, retrieval filters them out of live results but they remain for explanation and audit.

---

## Data model

PostgreSQL holds every durable fact:

- **Episodes**: immutable raw experience (`user_message`, `agent_message`, `tool_call`, `tool_result`, `user_feedback`, `task_result`, `environment_observation`).
- **Canonical memories**: versioned, typed (`preference`, `fact`, `decision`, `constraint`, `goal`, `lesson`), with criticality (`normal`, `high_priority`, `must_include`), usefulness, confidence, and validity intervals. Each version stores its embedding + a search document.
- **Graph**: `graph_entities` and `graph_claims` in PostgreSQL, projected into an Apache AGE temporal graph of typed relations.
- **Retrieval traces**: per-query, per-candidate scoring records.
- **Feedback**: outcome signals (`helpful`/`unused`/`harmful`) from `user`/`developer`/`tool`/`evaluator`/`agent`.
- **Jobs**: `extract_episode`, `consolidate_session`, `expire_memories`, `dedupe_memories`, `project_graph`, `rebuild_graph`.

---

## API & SDK surface

Agents integrate over HTTP or the generated TypeScript SDK (`memrise-memory-sdk`, fetch-based, no runtime deps). The core loop is a handful of calls:

| Call                | Endpoint                            | Purpose                                                              |
| ------------------- | ----------------------------------- | -------------------------------------------------------------------- |
| `capture`           | `POST /v1/episodes`                 | Submit raw events; extraction happens asynchronously (202).          |
| `remember`          | `POST /v1/memories`                 | Record a durable fact directly (201).                                |
| `retrieve`          | `POST /v1/memories/retrieve`        | Recall context under a token budget; returns packed context + trace. |
| `respond`           | `POST /v1/agent/respond`            | Retrieve + generate a memory-grounded answer with Qwen.              |
| `feedback`          | `POST /v1/retrievals/{id}/feedback` | Report a retrieval outcome (updates usefulness only).                |
| `consolidate`       | `POST /v1/sessions/.../consolidate` | Replay a session to consolidate durable knowledge.                   |
| `graphNeighborhood` | `GET /v1/graph/neighborhood`        | Fetch a query's entity/relation neighborhood for inspection.         |

Supporting endpoints cover memory explanation/versions, retrieval history, job status, lifecycle runs, and health. The OpenAPI spec (`contracts/openapi.json`) and SDK types (`packages/sdk-typescript/src/generated/api-types.ts`) are generated, refresh with `make generate-sdk`.

### TypeScript example

```ts
import { MemriseClient } from "memrise-memory-sdk";

const memory = new MemriseClient({
  baseUrl: process.env.MEMRISE_API_URL!,
  apiKey: process.env.MEMRISE_API_KEY!,
});

// 1. Accumulate experience
await memory.capture({
  namespaceId: "local",
  agentId: "coding-agent",
  sessionId: "session-1",
  userId: "user-1",
  projectId: "atlas",
  events: [{ kind: "user_message", content: "Atlas uses pnpm.", metadata: {} }],
});

// 2. Recall under a context budget
const context = await memory.retrieve({
  namespaceId: "local",
  agentId: "coding-agent",
  projectId: "atlas",
  query: "How should I install dependencies for Atlas?",
  tokenBudget: 800,
  limit: 10,
});
```

### Python example

```python
from memrise import Memrise

memory = Memrise.from_env()
await memory.capture(
    namespace_id="local",
    agent_id="coding-agent",
    session_id="session-1",
    user_id="user-1",
    project_id="atlas",
    events=[{"kind": "user_message", "content": "Atlas uses pnpm.", "metadata": {}}],
)
```

---

## Quick start

```bash
make bootstrap
docker compose -f infra/compose.yaml up -d postgres
make migrate
make dev
```

Set `ALIBABA_CLOUD_API_KEY` (see `.env.example`) so the Qwen adapter can extract, embed, retrieve, and answer.

- **API**: `http://localhost:8000`
- **Inspector**: `http://localhost:3000` (a live console that runs capture → retrieve → learn and renders the knowledge graph as it grows)

---

## Repository map

- `packages/engine`: Python core: `core/` (dataclasses, enums), `ports/` (protocols), `write/`, `read/`, `learning/`, `graph/`, `consolidation/`, `integrations/` (PostgreSQL + Qwen), `runtime/` (composition root), Alembic migrations.
- `apps/api`: FastAPI HTTP layer (validation, auth, DI, error translation).
- `apps/worker`: PostgreSQL-backed background job runner.
- `packages/sdk-typescript` (`memrise-memory-sdk`): fetch-based SDK generated from OpenAPI.
- `apps/web`: Next.js inspector with a live memory console and force-directed knowledge graph.
- `docs`: architecture diagrams and design references.
- `infra`: Docker Compose stack, Dockerfiles, PostgreSQL extension bootstrap.
- `contracts`: generated OpenAPI spec.

---

## Development

`make bootstrap` installs dependencies and points Git at `.githooks/`. See [CONTRIBUTING.md](CONTRIBUTING.md) and [AGENTS.md](AGENTS.md) for boundaries and conventions.

- `make format`: Ruff + Prettier.
- `make check`: static checks and unit/contract tests.
- `make test-integration`: after PostgreSQL is up and migrated.
- `make generate-sdk`: refresh `contracts/openapi.json` and the SDK types.

Pre-commit hooks run staged-file-aware Ruff, Prettier, ESLint/typecheck, and Pyright, plus a legacy-name scan; the commit-msg hook enforces Conventional Commit subjects.

---

## Current limitations

- Deduplication (see [above](#deduplication-and-consolidation)) merges near-duplicate memories but does not yet compress clusters of related episodes into higher-order lessons; contradiction handling stays with reconciliation and the contested lifecycle.
- Capture, remember, retrieve, and respond require a configured Qwen API key, there is no in-app model fallback.
- The wording check is a heuristic. It prefers keeping an extra memory over losing a fact, so a synonym ("short" and "brief") may leave two memories until the LLM judge merges them.
- Secret detection is pattern-based and covers memories only. Raw episodes are stored as captured, so do not send credentials to `capture`.
- Deduplication compares every pair of memories in a scope inside PostgreSQL. A scope of 5,000 takes about 7 seconds, and the time grows with the square of the size. Raise `MEMRISE_JOB_LEASE_SECONDS` if a run can outlast the lease.
- Retrieval quality with real embeddings has not been benchmarked (see [`docs/retrieval-evaluation.md`](docs/retrieval-evaluation.md)).
- Qwen prompts are initial versions and need eval-driven refinement.
- Dates are kept in UTC, so "yesterday" can be off by a day for messages sent near midnight elsewhere.
- When history is imported out of order, an older value that conflicts with a newer one is not added to the memory's version history. Its episode and rejected candidate are kept.
- Authorization is a simple API key, intentionally not production-grade multi-tenant auth.
- The inspector is a data-inspection tool, not a polished product UI.

MIT License.
