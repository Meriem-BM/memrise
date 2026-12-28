class IdempotencyConflictError(Exception):
    """Raised when an idempotency key is reused with a different request payload."""


class CandidateStageNotFoundError(Exception):
    def __init__(self, candidate_stage_id: str) -> None:
        self.candidate_stage_id = candidate_stage_id
        super().__init__(f"candidate stage not found: {candidate_stage_id}")


class UnimplementedJobError(Exception):
    def __init__(self, job_type: object) -> None:
        self.job_type = job_type
        super().__init__(f"job type is not implemented yet: {job_type!r}")


class RetrievalNotFoundError(Exception):
    def __init__(self, retrieval_id: str) -> None:
        self.retrieval_id = retrieval_id
        super().__init__(f"retrieval not found: {retrieval_id}")


class MemoryVersionNotFoundError(Exception):
    def __init__(self, memory_version_id: str) -> None:
        self.memory_version_id = memory_version_id
        super().__init__(f"memory version not found: {memory_version_id}")


class MemoryRejectedError(Exception):
    """Raised when an explicit write cannot be stored as asked."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(f"memory was not stored: {reason}")
