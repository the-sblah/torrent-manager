"""Tracker obligations turned into per-torrent risk states.

Torrents belong to instances; obligations belong to trackers, and
qBittorrent knows nothing about the latter. This is the half of the problem
no single-instance UI can see.
"""

from __future__ import annotations

import time
from dataclasses import dataclass

from tm.models import (
    RISK_AT_RISK,
    RISK_BREACHED,
    RISK_NONE,
    RISK_WATCH,
    Policy,
    Torrent,
    active,
)

__all__ = ["Inputs", "Verdict", "evaluate", "human_duration", "obligation"]

#: How little of the obligation window may remain before an unsatisfied
#: torrent is called at risk.
AT_RISK_FRACTION = 0.25


@dataclass(frozen=True, slots=True)
class Verdict:
    """The computed state of one torrent against one policy."""

    risk: str
    reason: str = ""


@dataclass(frozen=True, slots=True)
class Inputs:
    """The facts an evaluation needs beyond the torrent itself."""

    #: The evaluation time, injected so tests do not sleep.
    now: float = 0.0
    #: The recently observed upload rate in bytes/second, from the
    #: torrent's samples. Zero means "no usable history", in which case no
    #: projection is attempted.
    upload_rate: float = 0.0


#: Below this share of its size downloaded, a complete torrent owes nothing.
NO_SNATCH_SHARE = 0.01


def evaluate(t: Torrent, p: Policy | None, inputs: Inputs | None = None) -> Verdict:
    """Compute a torrent's risk under a tracker policy.

    Most trackers phrase the obligation as "seed to 1.0 or for 72 hours,
    whichever comes first", so ``min_ratio`` and ``min_seed_time`` are
    alternatives by default. ``require_both`` exists for the rare tracker
    that really means both, rather than silently assuming one reading.
    """
    if p is None or not p.tracked:
        return Verdict(risk=RISK_NONE)

    # Trackers only record a snatch once data has been downloaded, so a
    # torrent that never got a byte owes nothing yet.
    if t.downloaded <= 0 and t.progress <= 0:
        return Verdict(risk=RISK_NONE, reason="nothing downloaded yet")
    # A complete torrent that took next to nothing from the tracker is a
    # cross-seed of data you already had (a partial match fetches at most a
    # few small files): the tracker records no snatch, so no hit-and-run.
    if t.progress >= 1 and t.size > 0 and t.downloaded < NO_SNATCH_SHARE * t.size:
        return Verdict(risk=RISK_NONE, reason="cross-seeded: almost nothing downloaded here")

    inputs = inputs or Inputs()
    now = int(inputs.now or time.time())

    ratio_ok = p.min_ratio is not None and t.ratio >= p.min_ratio
    time_ok = p.min_seed_time is not None and t.seeding_time >= p.min_seed_time

    if p.require_both:
        # With require_both, an unset half cannot hold the obligation open.
        satisfied = (p.min_ratio is None or ratio_ok) and (p.min_seed_time is None or time_ok)
    else:
        satisfied = ratio_ok or time_ok

    if satisfied:
        return Verdict(risk=RISK_NONE, reason=_satisfied_reason(ratio_ok, time_ok, p))

    # Breached: the hit-and-run window expired with the obligation open.
    if p.hnr_window is not None and t.added_on > 0:
        deadline = t.added_on + p.hnr_window
        if now > deadline:
            return Verdict(
                risk=RISK_BREACHED,
                reason=(
                    f"hit-and-run window expired {human_duration(now - deadline)} ago, "
                    f"{_shortfall(t, p)}"
                ),
            )

    # Not seeding at all, with an obligation open, is the clearest risk
    # there is: the clock runs but nothing progresses.
    if not active(t.state):
        return Verdict(
            risk=RISK_AT_RISK,
            reason=f"obligation open but torrent is {t.state} ({_shortfall(t, p)})",
        )

    # Running out of window with no realistic path to the obligation.
    if p.hnr_window is not None and t.added_on > 0:
        window = float(p.hnr_window)
        remaining = float(t.added_on + p.hnr_window - now)
        if (
            window > 0
            and remaining / window < AT_RISK_FRACTION
            and not _on_track(t, p, inputs, int(remaining))
        ):
            return Verdict(
                risk=RISK_AT_RISK,
                reason=(
                    f"{human_duration(int(remaining))} of window left, "
                    f"{_shortfall(t, p)} at current upload rate"
                ),
            )

    if p.min_seed_time is not None and p.min_seed_time > 0:
        remaining_seed = p.min_seed_time - t.seeding_time
        if remaining_seed > 0:
            return Verdict(
                risk=RISK_WATCH, reason=f"{human_duration(remaining_seed)} of seed time to go"
            )
    return Verdict(risk=RISK_WATCH, reason=_shortfall(t, p))


def _on_track(t: Torrent, p: Policy, inputs: Inputs, remaining: int) -> bool:
    """Whether a seeding torrent will close its obligation before the window
    ends: the ratio from the observed upload rate, the seed time from the
    clock, which a seeding torrent gains one second per second."""
    ratio_ok = p.min_ratio is not None and (
        t.ratio >= p.min_ratio or _projected_to_meet(t, p, inputs, remaining)
    )
    time_ok = p.min_seed_time is not None and t.seeding_time + remaining >= p.min_seed_time
    if p.require_both:
        return (p.min_ratio is None or ratio_ok) and (p.min_seed_time is None or time_ok)
    return ratio_ok or time_ok


def _projected_to_meet(t: Torrent, p: Policy, inputs: Inputs, remaining: int) -> bool:
    """Extrapolate the observed upload rate over the remaining window.

    With no history this returns False: assuming a torrent will make it is
    the optimistic error, and this is a warning system.
    """
    if p.min_ratio is None:
        return False
    if inputs.upload_rate <= 0 or remaining <= 0 or t.size <= 0:
        return False
    base = t.downloaded
    if base <= 0:
        # A cross-seeded torrent may show no download at all.
        base = t.size
    projected = (t.uploaded + inputs.upload_rate * remaining) / base
    return projected >= p.min_ratio


def _satisfied_reason(ratio_ok: bool, time_ok: bool, p: Policy) -> str:
    if ratio_ok and p.min_ratio is not None:
        return f"ratio target {p.min_ratio:.2f} met"
    if time_ok and p.min_seed_time is not None:
        return f"seed time {human_duration(p.min_seed_time)} met"
    return ""


def _shortfall(t: Torrent, p: Policy) -> str:
    """Describe, in the tracker's own terms, what is still missing."""
    if p.min_ratio is not None and p.min_seed_time is not None:
        return (
            f"ratio {t.ratio:.2f}/{p.min_ratio:.2f}, "
            f"seeded {human_duration(t.seeding_time)}/{human_duration(p.min_seed_time)}"
        )
    if p.min_ratio is not None:
        return f"ratio {t.ratio:.2f}/{p.min_ratio:.2f}"
    if p.min_seed_time is not None:
        return f"seeded {human_duration(t.seeding_time)}/{human_duration(p.min_seed_time)}"
    return ""


def human_duration(seconds: int) -> str:
    """Render a second count the way an operator reads it."""
    seconds = abs(int(seconds))
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m"
    if seconds < 86400:
        return f"{seconds // 3600}h{(seconds % 3600) // 60}m"
    return f"{seconds // 86400}d{(seconds % 86400) // 3600}h"


def obligation(t: Torrent, p: Policy | None) -> tuple[bool, str]:
    """Whether a torrent still owes its tracker anything.

    This is what the delete guard asks before erasing data.
    """
    if p is None or not p.tracked:
        return False, ""
    verdict = evaluate(t, p, Inputs(now=time.time()))
    return verdict.risk in (RISK_WATCH, RISK_AT_RISK), verdict.reason
