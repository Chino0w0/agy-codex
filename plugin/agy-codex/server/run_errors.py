"""Typed launch failures shared by stdio, Sidecar and lifecycle code."""

from __future__ import annotations


class CapacityExhaustedError(RuntimeError):
    def __init__(self, active_runs: int, max_concurrent_runs: int, *, pool_reason: str | None = None) -> None:
        self.active_runs = int(active_runs)
        self.max_concurrent_runs = int(max_concurrent_runs)
        self.reason_code = "capacity_exhausted"
        super().__init__(
            f"{pool_reason}: Broker cannot allocate another client." if pool_reason else
            f"Active runs ({self.active_runs}) reached max_concurrent_runs ({self.max_concurrent_runs})."
        )
