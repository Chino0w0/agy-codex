"""Typed launch failures shared by stdio, Sidecar and lifecycle code."""

from __future__ import annotations


class CapacityExhaustedError(RuntimeError):
    def __init__(self, active_runs: int, max_concurrent_runs: int, *, pool_reason: str | None = None,
                 model: str | None = None, model_limit: int | None = None, active_run_ids=()) -> None:
        self.active_runs = int(active_runs)
        self.max_concurrent_runs = int(max_concurrent_runs)
        self.model = model
        self.model_limit = model_limit
        self.active_run_ids = list(active_run_ids)
        self.active_for_model = len(self.active_run_ids)
        if model and model_limit:
            self.reason_code = "model_capacity_exhausted"
            super().__init__(f"模型 {model} 已达并发上限（{self.active_for_model}/{model_limit}），"
                             f"占用任务：{', '.join(self.active_run_ids)}。请等待任务完成或改派其他模型。")
            return
        self.reason_code = "capacity_exhausted"
        super().__init__(
            f"{pool_reason}: Broker cannot allocate another client." if pool_reason else
            f"Active runs ({self.active_runs}) reached max_concurrent_runs ({self.max_concurrent_runs})."
        )

    def payload(self) -> dict:
        result = {"ok": False, "reason_code": self.reason_code, "error": str(self),
                  "active_runs": self.active_runs, "max_concurrent_runs": self.max_concurrent_runs}
        if self.model_limit is not None:
            result.update(model=self.model, model_limit=self.model_limit,
                          active_for_model=self.active_for_model, active_run_ids=list(self.active_run_ids))
        return result
