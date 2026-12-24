"""Query-parameter parsing.

Repeated and comma-separated values are both accepted, because both are
natural to type and to generate: ``?tag=a&tag=b`` and ``?tag=a,b`` mean the
same thing.
"""

from __future__ import annotations

from starlette.datastructures import QueryParams

from tm.api.errors import ValidationError
from tm.models import RISK_AT_RISK, RISK_BREACHED, RISK_NONE, RISK_WATCH
from tm.store import Filter

__all__ = ["parse_filter"]

_RISKS = {RISK_NONE, RISK_WATCH, RISK_AT_RISK, RISK_BREACHED}


def _multi(query: QueryParams, key: str) -> list[str]:
    out: list[str] = []
    for raw in query.getlist(key):
        out.extend(part.strip() for part in raw.split(",") if part.strip())
    return out


def _opt_bool(query: QueryParams, key: str) -> bool | None:
    raw = query.get(key)
    if raw is None or raw == "":
        return None
    lowered = raw.strip().lower()
    if lowered in ("1", "true", "yes", "on"):
        return True
    if lowered in ("0", "false", "no", "off"):
        return False
    raise ValidationError(f"{key} must be true or false")


def _opt_float(query: QueryParams, key: str) -> float | None:
    raw = query.get(key)
    if raw is None or raw == "":
        return None
    try:
        return float(raw)
    except ValueError as err:
        raise ValidationError(f"{key} must be a number") from err


def _opt_int(query: QueryParams, key: str) -> int | None:
    raw = query.get(key)
    if raw is None or raw == "":
        return None
    try:
        return int(raw)
    except ValueError as err:
        raise ValidationError(f"{key} must be a whole number") from err


def parse_filter(query: QueryParams) -> Filter:
    """Build a store filter from query parameters."""
    instances: list[int] = []
    for raw in _multi(query, "instance"):
        try:
            instances.append(int(raw))
        except ValueError as err:
            raise ValidationError(f"instance {raw!r} is not a number") from err

    risks = _multi(query, "risk")
    for risk in risks:
        if risk not in _RISKS:
            raise ValidationError(f"unknown risk {risk!r}")

    limit = 0
    raw_limit = query.get("limit")
    if raw_limit:
        try:
            limit = int(raw_limit)
        except ValueError as err:
            raise ValidationError("limit must be a positive number") from err
        if limit < 1:
            raise ValidationError("limit must be a positive number")

    return Filter(
        query=(query.get("q") or "").strip(),
        instances=instances,
        trackers=_multi(query, "tracker"),
        states=_multi(query, "state"),
        groups=_multi(query, "group"),
        categories=_multi(query, "category"),
        tags=_multi(query, "tag"),
        risks=risks,
        unregistered=_opt_bool(query, "unregistered"),
        cross_seed=_opt_bool(query, "cross_seed"),
        stale=_opt_bool(query, "stale"),
        public_trackers=_opt_bool(query, "public_trackers"),
        not_announced=_opt_bool(query, "not_announced"),
        single_tracker=_opt_bool(query, "single_tracker"),
        ratio_lt=_opt_float(query, "ratio_lt"),
        ratio_gt=_opt_float(query, "ratio_gt"),
        added_before=_opt_int(query, "added_before"),
        added_after=_opt_int(query, "added_after"),
        content_key=(query.get("content_key") or "").strip(),
        sort=query.get("sort") or "",
        cursor=query.get("cursor") or "",
        limit=limit,
    )
