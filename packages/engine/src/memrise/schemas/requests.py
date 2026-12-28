from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Self

from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)

from memrise.core.enums import Criticality, EpisodeKind, FeedbackOutcome, FeedbackSource, MemoryType
from memrise.core.time import parse_utc_timestamp, utc_now

CLOCK_SKEW = timedelta(minutes=5)


def _to_utc(value: datetime) -> datetime:
    return value.astimezone(UTC)


def _not_in_the_future(value: datetime) -> datetime:
    if value > utc_now() + CLOCK_SKEW:
        raise ValueError("must not be in the future")
    return value


UtcMoment = Annotated[AwareDatetime, AfterValidator(_to_utc)]
PastMoment = Annotated[UtcMoment, AfterValidator(_not_in_the_future)]


class CaptureEvent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: EpisodeKind
    content: str = Field(min_length=1, max_length=50_000)
    metadata: dict[str, Any] = Field(default_factory=dict)
    occurred_at: PastMoment | None = Field(
        default=None,
        description=(
            "When this happened, with a timezone. Set it when importing history; it "
            "defaults to the time of capture."
        ),
    )


class CaptureRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    namespace_id: str = Field(min_length=1, max_length=128)
    agent_id: str = Field(min_length=1, max_length=128)
    session_id: str = Field(min_length=1, max_length=256)
    user_id: str | None = Field(default=None, max_length=256)
    project_id: str | None = Field(default=None, max_length=256)
    idempotency_key: str | None = Field(
        default=None,
        min_length=1,
        max_length=512,
        description=(
            "Optional replay key scoped to namespace_id. Reusing the key returns the "
            "original episode and extract job when the capture payload matches. A "
            "different payload with the same key is rejected with HTTP 409."
        ),
    )
    events: list[CaptureEvent] = Field(min_length=1, max_length=100)

    @model_validator(mode="after")
    def validate_idempotency_key(self) -> Self:
        if self.idempotency_key is not None and len(self.events) != 1:
            msg = "idempotency_key requires exactly one capture event"
            raise ValueError(msg)
        return self


class RetrieveRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    namespace_id: str = Field(min_length=1, max_length=128)
    agent_id: str = Field(min_length=1, max_length=128)
    query: str = Field(min_length=1, max_length=20_000)
    user_id: str | None = Field(default=None, max_length=256)
    project_id: str | None = Field(default=None, max_length=256)
    task_type: str | None = Field(default=None, max_length=128)
    token_budget: int = Field(default=800, ge=64, le=32_000)
    limit: int = Field(default=10, ge=1, le=100)
    graph_hops: int = Field(default=1, ge=0, le=2)


class AgentRespondRequest(RetrieveRequest):
    use_memory: bool = True
    asked_at: UtcMoment | None = Field(
        default=None,
        description="When the question is asked, with a timezone; defaults to now.",
    )


class GraphRelationInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source: str = Field(min_length=1, max_length=256)
    relation: str = Field(min_length=1, max_length=64)
    target: str = Field(min_length=1, max_length=256)
    source_type: str | None = Field(default=None, max_length=64)
    target_type: str | None = Field(default=None, max_length=64)


class RememberRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    namespace_id: str = Field(min_length=1, max_length=128)
    agent_id: str = Field(min_length=1, max_length=128)
    subject: str = Field(min_length=1, max_length=512)
    key: str = Field(min_length=1, max_length=512)
    content: str = Field(min_length=1, max_length=10_000)
    type: MemoryType
    user_id: str | None = Field(default=None, max_length=256)
    project_id: str | None = Field(default=None, max_length=256)
    structured_value: dict[str, Any] = Field(default_factory=dict)
    confidence: float = Field(default=0.9, ge=0, le=1)
    importance: float = Field(default=0.7, ge=0, le=1)
    criticality: Criticality = Criticality.NORMAL
    applicability: dict[str, Any] = Field(default_factory=dict)
    source_episode_content: str | None = Field(default=None, max_length=50_000)
    source_episode_metadata: dict[str, Any] = Field(default_factory=dict)
    graph_relations: list[GraphRelationInput] = Field(default_factory=list, max_length=20)
    valid_until: str | None = Field(default=None, max_length=64)
    occurred_at: PastMoment | None = Field(
        default=None, description="When the fact became true, with a timezone; defaults to now."
    )

    @field_validator("valid_until")
    @classmethod
    def validate_valid_until(cls, value: str | None) -> str | None:
        return None if value is None else parse_utc_timestamp(value).isoformat()

    @model_validator(mode="before")
    @classmethod
    def normalize_graph_relations(cls, value: object) -> object:
        if not isinstance(value, dict):
            return value
        relations = value.get("graph_relations")
        if not isinstance(relations, list):
            return value
        normalized: list[object] = []
        for relation in relations:
            if isinstance(relation, (list, tuple)) and len(relation) == 3:
                normalized.append(
                    {
                        "source": relation[0],
                        "relation": relation[1],
                        "target": relation[2],
                    }
                )
            else:
                normalized.append(relation)
        return {**value, "graph_relations": normalized}


class FeedbackRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    outcome: FeedbackOutcome
    source: FeedbackSource
    memory_version_id: str | None = None
    graph_edge_id: str | None = None
    confidence: float | None = Field(default=None, ge=0, le=1)
    task_type: str | None = None


class ConsolidateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    namespace_id: str = Field(min_length=1, max_length=128)
    agent_id: str = Field(min_length=1, max_length=128)
    session_id: str = Field(min_length=1, max_length=256)
    user_id: str | None = Field(default=None, max_length=256)
    project_id: str | None = Field(default=None, max_length=256)
