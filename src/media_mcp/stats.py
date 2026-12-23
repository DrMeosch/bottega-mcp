"""Spend statistics for the admin pages, from the stored rows (never from the process's counters).

Two figures come from the jobs (one per tool call that makes a result): the calls, and of them the failed
ones. One comes from the results: how many were made. The spend is what the gateway reported the calls cost,
in its currency: those of the results, and those that gave no result to keep (`unkept_spend`: a failed or
cancelled video, an answer that was no image). A job a user deleted is no longer counted; a result and a cost
are counted for good (their rows stay, also after a file is gone), so the spend always adds up. Each figure is
counted by the time its row was made, in UTC: today, this week (ISO, from Monday), this month and all time,
and per day, week or month for recent periods; each can be broken down by user, tool or model. The model of a
call is that of its result, else the video model the gateway ran it on, else `unknown`.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Literal

from .db import Database

Dimension = Literal["user", "tool", "model"]
Unit = Literal["day", "week", "month"]
DIMENSIONS: tuple[Dimension, ...] = ("user", "tool", "model")
UNITS: tuple[Unit, ...] = ("day", "week", "month")
# How many days, weeks or months the series shows, the current one included.
SERIES_LENGTH: dict[Unit, int] = {"day": 31, "week": 12, "month": 12}
PERIODS = ("today", "week", "month", "all")
UNKNOWN = "unknown"

# What a row counts under, per dimension (None: everything under one line).
_JOB_KEYS: dict[Dimension | None, str] = {
    None: "''",
    "user": "j.user_id",
    "tool": "j.tool",
    "model": f"coalesce(r.model, j.gateway_model, '{UNKNOWN}')",
}
_RESULT_KEYS: dict[Dimension | None, str] = {
    None: "''",
    "user": "r.user_id",
    "tool": f"coalesce(r.tool, '{UNKNOWN}')",
    "model": "r.model",
}
_UNKEPT_KEYS: dict[Dimension | None, str] = {
    None: "''",
    "user": "u.user_id",
    "tool": "u.tool",
    "model": "u.model",
}


@dataclass
class Figures:
    calls: int = 0
    failed: int = 0
    results: int = 0
    spend: Decimal = field(default_factory=Decimal)

    def add(self, other: Figures) -> None:
        self.calls += other.calls
        self.failed += other.failed
        self.results += other.results
        self.spend += other.spend


@dataclass
class Breakdown:
    """The figures of one period: all together, and per key of the dimension (none without one), the
    largest spend first."""

    total: Figures = field(default_factory=Figures)
    lines: dict[str, Figures] = field(default_factory=dict)

    def line(self, key: str) -> Figures:
        return self.lines.setdefault(key, Figures())

    def ordered(self) -> list[tuple[str, Figures]]:
        return sorted(self.lines.items(), key=lambda item: (-item[1].spend, -item[1].calls, item[0]))


def _begun(now: datetime) -> dict[Unit, datetime]:
    """When this day, week (Monday) and month began, in UTC."""
    day = now.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    return {"day": day, "week": day - timedelta(days=day.weekday()), "month": day.replace(day=1)}


def starts(now: datetime) -> dict[str, datetime | None]:
    """When today, this week (Monday) and this month began, in UTC (`all`: no start)."""
    begun = _begun(now)
    return {"today": begun["day"], "week": begun["week"], "month": begun["month"], "all": None}


def series_start(now: datetime, unit: Unit) -> datetime:
    """The start of the first day, week or month the series of `unit` shows."""
    begun = _begun(now)[unit]
    count = SERIES_LENGTH[unit] - 1
    if unit == "day":
        return begun - timedelta(days=count)
    if unit == "week":
        return begun - timedelta(weeks=count)
    index = begun.year * 12 + begun.month - 1 - count
    return begun.replace(year=index // 12, month=index % 12 + 1)


def buckets(now: datetime, unit: Unit) -> list[date]:
    """The days, weeks (their Mondays) or months (their first days) of the series, newest first."""
    first = series_start(now, unit).date()
    found: list[date] = []
    current = first
    for _ in range(SERIES_LENGTH[unit]):
        found.append(current)
        if unit == "day":
            current += timedelta(days=1)
        elif unit == "week":
            current += timedelta(weeks=1)
        else:
            index = current.year * 12 + current.month
            current = current.replace(year=index // 12, month=index % 12 + 1)
    return found[::-1]


class Statistics:
    def __init__(self, db: Database) -> None:
        self._db = db

    async def totals(self, now: datetime, by: Dimension | None) -> dict[str, Breakdown]:
        """Today, this week, this month and all time. DatabaseUnavailable when the database is away."""
        begin = starts(now)
        periods = {name: start for name, start in begin.items() if start is not None}
        counted = ", ".join(
            f"count(*) FILTER (WHERE j.created_at >= %({name})s), "
            f"count(*) FILTER (WHERE j.created_at >= %({name})s AND j.state = 'failed')"
            for name in periods
        )
        made = ", ".join(
            f"count(*) FILTER (WHERE r.created_at >= %({name})s), "
            f"coalesce(sum(r.cost) FILTER (WHERE r.created_at >= %({name})s), 0)"
            for name in periods
        )
        result: dict[str, Breakdown] = {name: Breakdown() for name in PERIODS}
        async with self._db.connection() as connection:
            cursor = await connection.execute(
                f"SELECT {_JOB_KEYS[by]}, {counted}, count(*), count(*) FILTER (WHERE j.state = 'failed') "  # noqa: S608
                f"FROM job j {_join(by)} GROUP BY 1",
                periods,
            )
            for key, *numbers in await cursor.fetchall():
                for index, name in enumerate(PERIODS):
                    _add(
                        result[name],
                        by,
                        key,
                        Figures(calls=numbers[2 * index], failed=numbers[2 * index + 1]),
                    )
            cursor = await connection.execute(
                f"SELECT {_RESULT_KEYS[by]}, {made}, count(*), coalesce(sum(r.cost), 0) "  # noqa: S608
                "FROM result r GROUP BY 1",
                periods,
            )
            for key, *numbers in await cursor.fetchall():
                for index, name in enumerate(PERIODS):
                    figures = Figures(results=numbers[2 * index], spend=numbers[2 * index + 1])
                    _add(result[name], by, key, figures)
            unkept = ", ".join(
                f"coalesce(sum(u.cost) FILTER (WHERE u.created_at >= %({name})s), 0)" for name in periods
            )
            cursor = await connection.execute(
                f"SELECT {_UNKEPT_KEYS[by]}, {unkept}, sum(u.cost) FROM unkept_spend u GROUP BY 1",  # noqa: S608
                periods,
            )
            for key, *spends in await cursor.fetchall():
                for name, spend in zip(PERIODS, spends, strict=True):
                    _add(result[name], by, key, Figures(spend=spend))
        return result

    async def series(self, now: datetime, unit: Unit, by: Dimension | None) -> list[tuple[date, Breakdown]]:
        """Each of the recent days, weeks or months, newest first. DatabaseUnavailable when the database is
        away."""
        since = series_start(now, unit)
        found: dict[date, Breakdown] = {bucket: Breakdown() for bucket in buckets(now, unit)}
        values = {"unit": unit, "since": since}
        async with self._db.connection() as connection:
            cursor = await connection.execute(
                f"SELECT date_trunc(%(unit)s, j.created_at AT TIME ZONE 'UTC')::date, {_JOB_KEYS[by]}, "  # noqa: S608
                "count(*), count(*) FILTER (WHERE j.state = 'failed') "
                f"FROM job j {_join(by)} WHERE j.created_at >= %(since)s GROUP BY 1, 2",
                values,
            )
            for bucket, key, calls, failed in await cursor.fetchall():
                if bucket in found:
                    _add(found[bucket], by, key, Figures(calls=calls, failed=failed))
            cursor = await connection.execute(
                f"SELECT date_trunc(%(unit)s, r.created_at AT TIME ZONE 'UTC')::date, {_RESULT_KEYS[by]}, "  # noqa: S608
                "count(*), coalesce(sum(r.cost), 0) "
                "FROM result r WHERE r.created_at >= %(since)s GROUP BY 1, 2",
                values,
            )
            for bucket, key, results, spend in await cursor.fetchall():
                if bucket in found:
                    _add(found[bucket], by, key, Figures(results=results, spend=spend))
            cursor = await connection.execute(
                f"SELECT date_trunc(%(unit)s, u.created_at AT TIME ZONE 'UTC')::date, {_UNKEPT_KEYS[by]}, "  # noqa: S608
                "sum(u.cost) FROM unkept_spend u WHERE u.created_at >= %(since)s GROUP BY 1, 2",
                values,
            )
            for bucket, key, spend in await cursor.fetchall():
                if bucket in found:
                    _add(found[bucket], by, key, Figures(spend=spend))
        return list(found.items())


def _join(by: Dimension | None) -> str:
    """The model of a call is its result's: only that breakdown reads the results."""
    return "LEFT JOIN result r ON r.handle = j.result_handle" if by == "model" else ""


def _add(breakdown: Breakdown, by: Dimension | None, key: str, figures: Figures) -> None:
    breakdown.total.add(figures)
    if by is not None:
        breakdown.line(key).add(figures)


def total(lines: Iterable[Figures]) -> Figures:
    summed = Figures()
    for figures in lines:
        summed.add(figures)
    return summed
