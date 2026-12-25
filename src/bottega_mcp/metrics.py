"""Prometheus metrics, served at /metrics.

The tool calls are counted in this process (counters start at zero after a restart, which Prometheus
handles). The jobs by state and the spend come from the database at every scrape, so they survive a
restart. No label holds a user, a token name, a prompt or a handle: only tool, surface (mcp, rest or
studio), outcome (ok or an error kind), state and model names. The sign-ins of the admin pages are counted by
outcome only (there is one admin account).
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from decimal import Decimal

import anyio
from prometheus_client import CollectorRegistry, Counter, Histogram, generate_latest
from prometheus_client.core import CounterMetricFamily, GaugeMetricFamily, Metric
from prometheus_client.registry import Collector

from .db import DatabaseUnavailable

CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"
# Tool calls take from milliseconds (a list) to many minutes (a video).
DURATION_BUCKETS = (0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60, 120, 300, 600, 1200, 1800)
# How long a scrape waits for the database.
DATABASE_SECONDS = 3.0


@dataclass
class _Snapshot:
    """What the database said at a scrape, or None for what it did not say."""

    jobs: dict[str, int] | None = None
    spend: list[tuple[str, str, Decimal]] | None = None
    database_up: bool = False


class _DatabaseCollector(Collector):
    def __init__(self) -> None:
        self.snapshot = _Snapshot()

    def collect(self) -> Iterable[Metric]:
        up = GaugeMetricFamily(
            "bottega_mcp_database_up", "Whether the database answered the metrics queries of this scrape."
        )
        up.add_metric([], 1 if self.snapshot.database_up else 0)
        yield up
        if self.snapshot.jobs is not None:
            jobs = GaugeMetricFamily("bottega_mcp_jobs", "Jobs in the database, by state.", labels=["state"])
            for state in ("running", "succeeded", "failed", "cancelled"):
                jobs.add_metric([state], self.snapshot.jobs.get(state, 0))
            yield jobs
        if self.snapshot.spend is not None:
            spend = CounterMetricFamily(
                "bottega_mcp_spend",
                "What the gateway reported the calls cost, of the results in the database and of the "
                "failed and cancelled calls, by tool and model, in the gateway's currency (LiteLLM: "
                "US dollars).",
                labels=["tool", "model"],
            )
            for tool, model, total in self.snapshot.spend:
                spend.add_metric([tool, model], float(total))
            yield spend

    def describe(self) -> Iterable[Metric]:
        return []


class Metrics:
    """The metrics of one server."""

    def __init__(self) -> None:
        self.registry = CollectorRegistry(auto_describe=True)
        self._calls = Counter(
            "bottega_mcp_tool_calls",
            "Tool calls since the start, by tool, surface (mcp, rest or studio) and outcome "
            "(ok or the error kind).",
            ["tool", "surface", "outcome"],
            registry=self.registry,
        )
        self._duration = Histogram(
            "bottega_mcp_tool_call_duration_seconds",
            "How long tool calls took, by tool.",
            ["tool"],
            buckets=DURATION_BUCKETS,
            registry=self.registry,
        )
        self._sign_ins = Counter(
            "bottega_mcp_admin_sign_ins",
            "Sign-ins of the admin pages since the start, by outcome: ok, failed (wrong username or "
            "password), limited (too many failures of the client), busy (too many checks waiting), refused "
            "(no valid form token, or a cross-site post).",
            ["outcome"],
            registry=self.registry,
        )
        self._database = _DatabaseCollector()
        self.registry.register(self._database)

    def call(self, tool: str, surface: str, outcome: str, seconds: float) -> None:
        self._calls.labels(tool, surface, outcome).inc()
        self._duration.labels(tool).observe(seconds)

    def sign_in(self, outcome: str) -> None:
        self._sign_ins.labels(outcome).inc()

    async def render(
        self,
        jobs: Callable[[], Awaitable[dict[str, int]]],
        spend: Callable[[], Awaitable[list[tuple[str, str, Decimal]]]],
    ) -> bytes:
        """The metrics in the Prometheus text format, with the database's figures read now."""
        snapshot = _Snapshot()
        with anyio.move_on_after(DATABASE_SECONDS):
            try:
                snapshot.jobs = await jobs()
                snapshot.spend = await spend()
                snapshot.database_up = True
            except DatabaseUnavailable:
                pass
        self._database.snapshot = snapshot
        return generate_latest(self.registry)
