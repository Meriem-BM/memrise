from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from memrise.ports.schema_registry import GraphSchemaRegistry


@dataclass(frozen=True, slots=True)
class RelationshipPattern:
    source: str
    type: str
    target: str


@dataclass(frozen=True, slots=True)
class GraphSchemaPack:
    id: str
    domain: str
    version: str
    status: str
    namespace_id: str | None
    project_id: str | None
    node_types: tuple[str, ...]
    relationship_patterns: tuple[RelationshipPattern, ...]
    type_aliases: dict[str, str]
    relation_aliases: dict[str, str]
    weak_relations: frozenset[str]
    # Single-valued predicates: at most one active object per (subject, predicate).
    functional_relations: frozenset[str]

    @property
    def version_label(self) -> str:
        return f"{self.domain}@{self.version}"

    def allows_node_type(self, node_type: str) -> bool:
        return node_type in self.node_types

    def allows_weak_relation(self, relation: str) -> bool:
        return relation in self.weak_relations

    def allows_pattern(self, *, source: str, relation: str, target: str) -> bool:
        return any(
            pattern.source == source and pattern.type == relation and pattern.target == target
            for pattern in self.relationship_patterns
        )


def pack_from_definition(
    *,
    pack_id: str,
    namespace_id: str | None,
    project_id: str | None,
    status: str,
    definition: dict[str, Any],
) -> GraphSchemaPack:
    patterns = tuple(
        RelationshipPattern(
            source=str(item["source"]),
            type=str(item["type"]),
            target=str(item["target"]),
        )
        for item in definition.get("relationship_patterns", [])
    )
    return GraphSchemaPack(
        id=pack_id,
        domain=str(definition.get("domain", "core")),
        version=str(definition.get("version", "1.0")),
        status=status,
        namespace_id=namespace_id,
        project_id=project_id,
        node_types=tuple(str(item) for item in definition.get("node_types", ())),
        relationship_patterns=patterns,
        type_aliases={
            str(key): str(value) for key, value in definition.get("type_aliases", {}).items()
        },
        relation_aliases={
            str(key): str(value) for key, value in definition.get("relation_aliases", {}).items()
        },
        weak_relations=frozenset(
            str(item) for item in definition.get("weak_relations", ("POSSIBLY_RELATED",))
        ),
        functional_relations=frozenset(
            str(item) for item in definition.get("functional_relations", ())
        ),
    )


CORE_PACK_DEFINITION: dict[str, Any] = {
    "domain": "core",
    "version": "1.0",
    "node_types": [
        "Person",
        "Organization",
        "Location",
        "Event",
        "Document",
        "Project",
        "Product",
        "System",
        "Concept",
        "Process",
        "Asset",
        "Decision",
        "Preference",
        "Technology",
        "Component",
        "Task",
        "UnknownEntity",
    ],
    "relationship_patterns": [
        {"source": "Person", "type": "WORKS_ON", "target": "Project"},
        {"source": "Person", "type": "WORKS_ON", "target": "Task"},
        {"source": "Person", "type": "WORKS_ON", "target": "Component"},
        {"source": "Person", "type": "PREFERS", "target": "Technology"},
        {"source": "Person", "type": "PREFERS", "target": "Concept"},
        {"source": "Project", "type": "USES", "target": "Technology"},
        {"source": "Project", "type": "USES", "target": "Component"},
        {"source": "Component", "type": "DEPENDS_ON", "target": "Component"},
        {"source": "Component", "type": "DEPENDS_ON", "target": "Technology"},
        {"source": "Component", "type": "DEPLOYS_ON", "target": "System"},
        {"source": "Task", "type": "BLOCKED_BY", "target": "Task"},
        {"source": "Decision", "type": "REPLACED", "target": "Technology"},
        {"source": "Event", "type": "CAUSED", "target": "Event"},
        {"source": "Organization", "type": "BELONGS_TO", "target": "Project"},
    ],
    "type_aliases": {
        "Business": "Organization",
        "Company": "Organization",
        "Corporation": "Organization",
        "Vendor": "Organization",
        "Service": "Component",
        "Database": "Technology",
        "Repository": "Component",
    },
    "relation_aliases": {},
    "weak_relations": ["CO_OCCURS_WITH", "MENTIONED_WITH", "POSSIBLY_RELATED"],
    "functional_relations": ["BELONGS_TO", "DEPLOYS_ON"],
}

SOFTWARE_PACK_DEFINITION: dict[str, Any] = {
    "domain": "software_engineering",
    "version": "1.0",
    "node_types": [
        "Service",
        "Repository",
        "Database",
        "Incident",
        "Team",
        "Engineer",
        "Component",
        "Technology",
        "Project",
    ],
    "relationship_patterns": [
        {"source": "Team", "type": "OWNS", "target": "Service"},
        {"source": "Engineer", "type": "WORKS_ON", "target": "Service"},
        {"source": "Service", "type": "DEPENDS_ON", "target": "Database"},
        {"source": "Service", "type": "DEPENDS_ON", "target": "Service"},
        {"source": "Incident", "type": "AFFECTS", "target": "Service"},
        {"source": "Repository", "type": "BELONGS_TO", "target": "Project"},
    ],
    "type_aliases": {
        "Microservice": "Service",
        "API": "Service",
        "DB": "Database",
        "Repo": "Repository",
    },
    "relation_aliases": {"AFFECTED": "AFFECTS"},
    "weak_relations": ["CO_OCCURS_WITH", "MENTIONED_WITH", "POSSIBLY_RELATED"],
    "functional_relations": ["BELONGS_TO", "DEPLOYS_ON"],
}


class InMemoryGraphSchemaRegistry:
    def __init__(self) -> None:
        self._packs = [
            pack_from_definition(
                pack_id="schema-core-1.0",
                namespace_id=None,
                project_id=None,
                status="active",
                definition=CORE_PACK_DEFINITION,
            ),
            pack_from_definition(
                pack_id="schema-software-1.0",
                namespace_id=None,
                project_id=None,
                status="active",
                definition=SOFTWARE_PACK_DEFINITION,
            ),
        ]
        self._candidates: list[dict[str, object]] = []

    async def ensure_seeded(self) -> None:
        return None

    async def list_active_packs(
        self,
        *,
        namespace_id: str,
        project_id: str | None = None,
    ) -> list[GraphSchemaPack]:
        del namespace_id, project_id
        return [pack for pack in self._packs if pack.status == "active"]

    async def get_pack(self, pack_id: str) -> GraphSchemaPack | None:
        for pack in self._packs:
            if pack.id == pack_id:
                return pack
        return None

    async def record_schema_candidate(
        self,
        *,
        namespace_id: str,
        domain: str,
        candidate_type: str,
        candidate_kind: str,
        fallback_type: str,
        example: dict[str, object],
    ) -> None:
        self._candidates.append(
            {
                "namespace_id": namespace_id,
                "domain": domain,
                "candidate_type": candidate_type,
                "candidate_kind": candidate_kind,
                "fallback_type": fallback_type,
                "example": example,
            }
        )


def default_schema_registry() -> GraphSchemaRegistry:
    return InMemoryGraphSchemaRegistry()


def schema_pack_context(packs: list[GraphSchemaPack]) -> list[dict[str, object]]:
    """The parts of each pack an extraction model needs to name types and relations."""
    return [
        {
            "domain": pack.domain,
            "version": pack.version,
            "node_types": list(pack.node_types),
            "relationship_patterns": [
                {"source": pattern.source, "type": pattern.type, "target": pattern.target}
                for pattern in pack.relationship_patterns
            ],
            "type_aliases": pack.type_aliases,
        }
        for pack in packs
    ]
