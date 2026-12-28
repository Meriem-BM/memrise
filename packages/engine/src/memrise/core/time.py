from datetime import UTC, datetime


def utc_now() -> datetime:
    return datetime.now(UTC)


def describe_moment(value: datetime) -> str:
    """A UTC time as a model should read it, with the weekday so "last Friday" resolves."""
    return value.astimezone(UTC).strftime("%A %Y-%m-%d %H:%M UTC")


def require_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        msg = "timestamp must be timezone-aware"
        raise ValueError(msg)
    return value.astimezone(UTC)


def parse_utc_timestamp(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        msg = "timestamp must include a timezone"
        raise ValueError(msg)
    return parsed.astimezone(UTC)
