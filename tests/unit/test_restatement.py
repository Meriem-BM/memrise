import pytest

from memrise.learning.restatement import Statement, facts_may_differ, numbers_differ


def _s(content: str, subject: str = "Atlas") -> Statement:
    return Statement(subject=subject, content=content)


@pytest.mark.parametrize(
    ("left", "right"),
    [
        ("Atlas request timeout is 30 seconds", "Atlas request timeout is 60 seconds"),
        ("Atlas uses PostgreSQL", "Atlas uses PostgreSQL 18"),
        ("Atlas deploys on Friday", "Atlas deploys on Monday"),
        ("Atlas uses npm for installs", "Atlas uses pnpm for installs"),
        ("Atlas runs in eu-west-1", "Atlas runs in us-east-1"),
        ("Always edit the lockfile by hand", "Never edit the lockfile by hand"),
    ],
)
def test_different_facts_are_detected(left: str, right: str) -> None:
    assert facts_may_differ(_s(left), _s(right))
    assert facts_may_differ(_s(right), _s(left))


@pytest.mark.parametrize(
    ("left", "right"),
    [
        ("Atlas uses pnpm as the package manager.", "pnpm is the package manager for Atlas."),
        ("Never edit the lockfile manually.", "Manually editing the lockfile is prohibited."),
        ("Atlas deploys on Friday", "Atlas deploys on Friday."),
        ("Atlas timeout is 30s", "The timeout for Atlas is 30 seconds"),
    ],
)
def test_restatements_are_compatible(left: str, right: str) -> None:
    assert not facts_may_differ(_s(left), _s(right))


def test_facts_about_different_subjects_differ() -> None:
    billing = _s("Billing service timeout is 30 seconds", subject="Billing")
    search = _s("Search service has a timeout of 30 seconds", subject="Search")
    assert facts_may_differ(billing, search)


def test_numbers_ignore_units_and_order() -> None:
    assert not numbers_differ("retry 3 times in 10s", "in 10 seconds, retry 3 times")
    assert numbers_differ("version 1.2", "version 1.3")
