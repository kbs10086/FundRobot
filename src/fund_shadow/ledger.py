from __future__ import annotations

import math
from datetime import date
from typing import Any

from fund_shadow.schemas import (
    LedgerEntry,
    PortfolioCandidate,
    PortfolioVersion,
    Snapshot,
)
from fund_shadow.storage import SQLiteStore


class VirtualPortfolioLedger:
    def __init__(self, store: SQLiteStore):
        self.store = store

    def freeze(
        self,
        run_id: str,
        snapshot: Snapshot,
        candidate: PortfolioCandidate,
        initial_capital: float,
    ) -> PortfolioVersion:
        if candidate.metrics is None:
            raise ValueError("候选组合缺少确定性工具计算的指标，不能冻结")
        if not math.isfinite(initial_capital) or initial_capital <= 0:
            raise ValueError("初始虚拟资金必须是大于 0 的有限数值")

        monitor_start = snapshot.as_of
        try:
            run = self.store.get_run(run_id)
        except KeyError:
            run = None
        if run is not None and run.request.monitor_start is not None:
            monitor_start = run.request.monitor_start

        version = PortfolioVersion(
            run_id=run_id,
            snapshot_id=snapshot.snapshot_id,
            candidate_id=candidate.candidate_id,
            as_of=snapshot.as_of,
            stock_weights=dict(candidate.stock_weights),
            proxy_weights=dict(candidate.proxy_weights),
            cash_weight=candidate.cash_weight,
            metrics=candidate.metrics.model_copy(deep=True),
            fit_window=snapshot.fit_window.model_copy(deep=True),
            monitor_start=monitor_start,
        )
        self.store.save_version(version)
        self.store.append_ledger(
            LedgerEntry(
                version_id=version.version_id,
                entry_type="freeze",
                payload={
                    "run_id": run_id,
                    "snapshot_id": snapshot.snapshot_id,
                    "candidate_id": candidate.candidate_id,
                    "stock_weights": dict(candidate.stock_weights),
                    "proxy_weights": dict(candidate.proxy_weights),
                    "cash_weight": candidate.cash_weight,
                },
            )
        )
        self.store.append_ledger(
            LedgerEntry(
                version_id=version.version_id,
                entry_type="initial_capital",
                amount=initial_capital,
                payload={"currency": "CNY", "purpose": "virtual_portfolio"},
            )
        )
        return version

    def record_valuation(
        self,
        version_id: str,
        amount: float,
        valuation_date: date,
        payload: dict[str, Any] | None = None,
    ) -> LedgerEntry:
        if not math.isfinite(amount):
            raise ValueError("估值金额必须是有限数值")
        self.store.get_version(version_id)
        entry = LedgerEntry(
            version_id=version_id,
            entry_type="valuation",
            amount=amount,
            payload={"valuation_date": valuation_date.isoformat(), **(payload or {})},
        )
        return self.store.append_ledger(entry)
