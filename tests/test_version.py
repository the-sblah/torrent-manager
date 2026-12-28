"""The version shown: a release's stamped one, or a checkout's from git."""

from __future__ import annotations

from collections.abc import Iterator

import pytest

import tm


@pytest.fixture(autouse=True)
def _fresh(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    # A release build stamps its version before running the tests: start
    # each one from the checkout's placeholder, whatever the tree holds.
    monkeypatch.setattr(tm, "__version__", tm._PLACEHOLDER)
    tm.version.cache_clear()
    yield
    # And leave no answer cached from a patched state for later tests.
    tm.version.cache_clear()


def test_a_release_says_its_stamped_version(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tm, "__version__", "1.2.3")
    monkeypatch.setattr(tm, "_git", lambda *a: pytest.fail("a release asks git nothing"))
    assert tm.version() == "1.2.3"


def test_a_checkout_says_where_it_stands_from_git(monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[tuple[str, ...]] = []

    def git(*args: str) -> str:
        asked.append(args)
        return "v0.7.0-3-g1a2b3c4-dirty"

    monkeypatch.setattr(tm, "_git", git)
    assert tm.version() == "0.7.0-3-g1a2b3c4-dirty"
    assert asked[0][0] == "describe" and "--tags" in asked[0]


def test_without_git_or_a_tag_it_says_the_placeholder(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tm, "_git", lambda *a: "")
    assert tm.version() == "0.0.0"
