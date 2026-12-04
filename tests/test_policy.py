"""The risk evaluator.

This is the half of the problem no single-instance UI can see, and the
consequence of getting it wrong is a hit-and-run — so the tests care most
about the boundaries: what counts as satisfied, and what counts as breached.
"""

from __future__ import annotations

import time

import pytest

from tm.models import RISK_AT_RISK, RISK_BREACHED, RISK_NONE, RISK_WATCH, Policy, Torrent
from tm.policy import Inputs, evaluate, human_duration, obligation

NOW = 1_700_000_000
DAY = 86400


def torrent(**kwargs: object) -> Torrent:
    base: dict[str, object] = {
        "instance": 1,
        "hash": "abc",
        "name": "X",
        "state": "uploading",
        "size": 1_000_000_000,
        "downloaded": 1_000_000_000,
        "added_on": NOW - DAY,
    }
    base.update(kwargs)
    return Torrent(**base)  # type: ignore[arg-type]


def at(now: int = NOW, rate: float = 0.0) -> Inputs:
    return Inputs(now=now, upload_rate=rate)


# ── Nothing tracked ──────────────────────────────────────────────────────


def test_no_policy_is_no_risk() -> None:
    assert evaluate(torrent(), None, at()).risk == RISK_NONE


def test_an_untracked_policy_is_no_risk() -> None:
    """A target ratio is an aspiration, not an obligation."""
    assert evaluate(torrent(), Policy(target_ratio=2.0), at()).risk == RISK_NONE


# ── Satisfied ────────────────────────────────────────────────────────────


def test_ratio_met_satisfies() -> None:
    verdict = evaluate(torrent(ratio=1.5), Policy(min_ratio=1.0), at())
    assert verdict.risk == RISK_NONE
    assert "ratio target 1.00 met" in verdict.reason


def test_seed_time_met_satisfies() -> None:
    verdict = evaluate(torrent(seeding_time=4 * DAY), Policy(min_seed_time=3 * DAY), at())
    assert verdict.risk == RISK_NONE
    assert "seed time" in verdict.reason


def test_either_half_satisfies_by_default() -> None:
    """Most trackers mean "seed to 1.0 OR for 72 hours, whichever first"."""
    policy = Policy(min_ratio=1.0, min_seed_time=3 * DAY)
    assert evaluate(torrent(ratio=1.2, seeding_time=0), policy, at()).risk == RISK_NONE
    assert evaluate(torrent(ratio=0.0, seeding_time=4 * DAY), policy, at()).risk == RISK_NONE


def test_require_both_needs_both() -> None:
    """The rare tracker that really means both, rather than this silently
    assuming one reading."""
    policy = Policy(min_ratio=1.0, min_seed_time=3 * DAY, require_both=True)
    assert evaluate(torrent(ratio=1.2, seeding_time=0), policy, at()).risk != RISK_NONE
    assert evaluate(torrent(ratio=0.0, seeding_time=4 * DAY), policy, at()).risk != RISK_NONE
    assert evaluate(torrent(ratio=1.2, seeding_time=4 * DAY), policy, at()).risk == RISK_NONE


def test_require_both_ignores_an_unset_half() -> None:
    """An unset half cannot hold the obligation open."""
    policy = Policy(min_ratio=1.0, require_both=True)
    assert evaluate(torrent(ratio=1.2), policy, at()).risk == RISK_NONE


def test_exactly_meeting_the_threshold_counts() -> None:
    assert evaluate(torrent(ratio=1.0), Policy(min_ratio=1.0), at()).risk == RISK_NONE
    assert (
        evaluate(torrent(seeding_time=3 * DAY), Policy(min_seed_time=3 * DAY), at()).risk
        == RISK_NONE
    )


def test_zero_min_ratio_is_an_obligation_that_is_always_met() -> None:
    """`min_ratio: 0` means "zero is enough" — different from unset."""
    assert evaluate(torrent(ratio=0.0), Policy(min_ratio=0.0), at()).risk == RISK_NONE


# ── Breached ─────────────────────────────────────────────────────────────


def test_expired_window_with_an_open_obligation_is_breached() -> None:
    verdict = evaluate(
        torrent(ratio=0.1, added_on=NOW - 5 * DAY),
        Policy(min_ratio=1.0, hnr_window=3 * DAY),
        at(),
    )
    assert verdict.risk == RISK_BREACHED
    assert "hit-and-run window expired" in verdict.reason
    assert "ratio 0.10/1.00" in verdict.reason


def test_a_met_obligation_is_never_breached_however_late() -> None:
    verdict = evaluate(
        torrent(ratio=2.0, added_on=NOW - 400 * DAY),
        Policy(min_ratio=1.0, hnr_window=3 * DAY),
        at(),
    )
    assert verdict.risk == RISK_NONE


def test_a_torrent_that_never_downloaded_owes_nothing() -> None:
    verdict = evaluate(
        torrent(state="stalledDL", downloaded=0, progress=0.0, added_on=NOW - 30 * DAY),
        Policy(min_ratio=1.0, min_seed_time=3 * DAY, hnr_window=7 * DAY),
        at(),
    )
    assert verdict.risk == RISK_NONE


def test_a_cross_seed_with_no_download_owes_nothing() -> None:
    verdict = evaluate(
        torrent(downloaded=0, progress=1.0, ratio=0.0, added_on=NOW - 30 * DAY),
        Policy(min_ratio=1.0, hnr_window=7 * DAY),
        at(),
    )
    assert verdict.risk == RISK_NONE


def test_a_partial_cross_seed_that_fetched_a_few_files_owes_nothing() -> None:
    verdict = evaluate(
        torrent(size=10_000, downloaded=50, progress=1.0, ratio=0.0, added_on=NOW - 30 * DAY),
        Policy(min_ratio=1.0, hnr_window=7 * DAY),
        at(),
    )
    assert verdict.risk == RISK_NONE


def test_a_real_download_still_owes_its_seed() -> None:
    verdict = evaluate(
        torrent(size=10_000, downloaded=10_000, progress=1.0, ratio=0.0, added_on=NOW - 30 * DAY),
        Policy(min_ratio=1.0, hnr_window=7 * DAY),
        at(),
    )
    assert verdict.risk == RISK_BREACHED


# ── At risk ──────────────────────────────────────────────────────────────


@pytest.mark.parametrize("state", ["pausedUP", "stoppedUP", "error", "missingFiles"])
def test_not_seeding_with_an_open_obligation_is_at_risk(state: str) -> None:
    """The clock runs but nothing progresses — the clearest risk there is."""
    verdict = evaluate(
        torrent(ratio=0.1, state=state), Policy(min_ratio=1.0, hnr_window=30 * DAY), at()
    )
    assert verdict.risk == RISK_AT_RISK
    assert state in verdict.reason


def test_running_out_of_window_with_no_path_to_the_ratio_is_at_risk() -> None:
    verdict = evaluate(
        torrent(ratio=0.1, uploaded=100, added_on=NOW - int(2.9 * DAY)),
        Policy(min_ratio=1.0, hnr_window=3 * DAY),
        at(),
    )
    assert verdict.risk == RISK_AT_RISK
    assert "of window left" in verdict.reason


def test_a_fast_enough_upload_rate_avoids_at_risk() -> None:
    """The projection is what stops a torrent that is clearly going to make
    it from being flagged in its last few hours."""
    size = 1_000_000_000
    # added_on is 2.9 days into a 3-day window, so 0.1 of a *day* remains.
    remaining = int(0.1 * DAY)
    verdict = evaluate(
        torrent(ratio=0.1, uploaded=size // 10, downloaded=size, added_on=NOW - int(2.9 * DAY)),
        Policy(min_ratio=1.0, hnr_window=3 * DAY),
        at(rate=size / remaining),
    )
    assert verdict.risk == RISK_WATCH


def test_no_history_never_projects_optimistically() -> None:
    """Assuming a torrent will make it is the optimistic error, and this is
    a warning system."""
    verdict = evaluate(
        torrent(ratio=0.1, added_on=NOW - int(2.9 * DAY)),
        Policy(min_ratio=1.0, hnr_window=3 * DAY),
        at(rate=0.0),
    )
    assert verdict.risk == RISK_AT_RISK


# ── Watch ────────────────────────────────────────────────────────────────


def test_seeding_within_the_window_is_watch() -> None:
    verdict = evaluate(
        torrent(ratio=0.1, added_on=NOW - DAY), Policy(min_ratio=1.0, hnr_window=30 * DAY), at()
    )
    assert verdict.risk == RISK_WATCH


def test_seed_time_remaining_is_reported() -> None:
    verdict = evaluate(
        torrent(seeding_time=DAY), Policy(min_seed_time=3 * DAY, hnr_window=30 * DAY), at()
    )
    assert verdict.risk == RISK_WATCH
    assert "of seed time to go" in verdict.reason


def test_no_window_means_no_breach_only_watch() -> None:
    """A tracker with no declared hit-and-run window can still have an
    obligation; it just cannot be failed on time."""
    verdict = evaluate(torrent(ratio=0.1, added_on=NOW - 400 * DAY), Policy(min_ratio=1.0), at())
    assert verdict.risk == RISK_WATCH


# ── Obligation guard ─────────────────────────────────────────────────────


def test_obligation_is_open_while_watched_or_at_risk() -> None:
    """What the delete guard asks before erasing data."""
    now = int(time.time())
    open_now, detail = obligation(
        torrent(ratio=0.1, added_on=now - DAY), Policy(min_ratio=1.0, hnr_window=30 * DAY)
    )
    assert open_now is True
    assert detail


def test_obligation_is_closed_when_satisfied() -> None:
    open_now, _ = obligation(torrent(ratio=2.0), Policy(min_ratio=1.0))
    assert open_now is False


def test_a_breach_is_not_an_open_obligation() -> None:
    """It is already failed; keeping the data costs nothing further, so the
    delete guard has nothing left to protect."""
    now = int(time.time())
    open_now, _ = obligation(
        torrent(ratio=0.1, added_on=now - 5 * DAY), Policy(min_ratio=1.0, hnr_window=3 * DAY)
    )
    assert open_now is False


# ── Formatting ───────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("seconds", "text"),
    [(0, "0s"), (45, "45s"), (90, "1m"), (3600, "1h0m"), (5400, "1h30m"), (90000, "1d1h")],
)
def test_human_duration(seconds: int, text: str) -> None:
    assert human_duration(seconds) == text


def test_human_duration_is_sign_agnostic() -> None:
    """It renders "3d ago" as well as "3d to go"."""
    assert human_duration(-5400) == human_duration(5400)


def test_seeding_that_reaches_the_seed_time_before_the_deadline_is_watch() -> None:
    """Seed time grows by itself while seeding: 9d18h of 10d with 21h of
    window left gets there, whatever the upload rate."""
    verdict = evaluate(
        torrent(
            ratio=0.25,
            seeding_time=9 * DAY + 18 * 3600,
            added_on=NOW - (14 * DAY - 21 * 3600),
        ),
        Policy(min_ratio=1.0, min_seed_time=10 * DAY, hnr_window=14 * DAY),
        at(rate=0.0),
    )
    assert verdict.risk == RISK_WATCH


def test_seed_time_that_cannot_be_reached_in_time_is_at_risk() -> None:
    verdict = evaluate(
        torrent(ratio=0.25, seeding_time=5 * DAY, added_on=NOW - (14 * DAY - 21 * 3600)),
        Policy(min_ratio=1.0, min_seed_time=10 * DAY, hnr_window=14 * DAY),
        at(rate=0.0),
    )
    assert verdict.risk == RISK_AT_RISK


def test_require_both_needs_both_halves_on_track() -> None:
    """With require_both, reaching the seed time in time is not enough while
    the ratio has no path."""
    verdict = evaluate(
        torrent(
            ratio=0.25, seeding_time=9 * DAY + 18 * 3600, added_on=NOW - (14 * DAY - 21 * 3600)
        ),
        Policy(min_ratio=1.0, min_seed_time=10 * DAY, hnr_window=14 * DAY, require_both=True),
        at(rate=0.0),
    )
    assert verdict.risk == RISK_AT_RISK
