from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from fund_shadow.schemas import (
    DailyMonitorMetrics,
    LedgerEntry,
    PortfolioCandidate,
    PortfolioVersion,
    ReportArtifact,
    ResearchRun,
    RiskReview,
    RunAuditLog,
    Snapshot,
    WorkflowEvent,
    utc_now,
)


class SQLiteStore:
    """统一持久化入口；所有写入均序列化为可审计的 JSON 契约。"""

    def __init__(self, database_path: str | Path):
        self.database_path = Path(database_path).resolve()
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._connection = sqlite3.connect(
            self.database_path,
            check_same_thread=False,
            timeout=30,
        )
        self._connection.row_factory = sqlite3.Row
        self._connection.execute("PRAGMA journal_mode=WAL")
        self._connection.execute("PRAGMA foreign_keys=ON")
        self._create_tables()

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            try:
                yield self._connection
                self._connection.commit()
            except Exception:
                self._connection.rollback()
                raise

    @staticmethod
    def _dump(model: Any) -> str:
        return json.dumps(model.model_dump(mode="json"), ensure_ascii=False, separators=(",", ":"))

    def _create_tables(self) -> None:
        schema = """
        CREATE TABLE IF NOT EXISTS runs (
            run_id TEXT PRIMARY KEY,
            status TEXT NOT NULL,
            current_stage TEXT NOT NULL,
            data TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS snapshots (
            snapshot_id TEXT PRIMARY KEY,
            run_id TEXT NOT NULL,
            data TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_snapshots_run ON snapshots(run_id);
        CREATE TABLE IF NOT EXISTS candidates (
            run_id TEXT NOT NULL,
            candidate_id TEXT NOT NULL,
            owner TEXT NOT NULL,
            data TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            PRIMARY KEY (run_id, candidate_id)
        );
        CREATE TABLE IF NOT EXISTS audit_logs (
            audit_id TEXT PRIMARY KEY,
            run_id TEXT NOT NULL,
            agent TEXT NOT NULL,
            stage TEXT NOT NULL,
            attempt INTEGER NOT NULL,
            data TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_audit_run ON audit_logs(run_id, agent, stage, attempt);
        CREATE TABLE IF NOT EXISTS workflow_events (
            event_id TEXT PRIMARY KEY,
            run_id TEXT NOT NULL,
            stage TEXT NOT NULL,
            status TEXT NOT NULL,
            data TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_events_run ON workflow_events(run_id);
        CREATE TABLE IF NOT EXISTS risk_reviews (
            review_id TEXT PRIMARY KEY,
            run_id TEXT NOT NULL,
            stage TEXT NOT NULL,
            data TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS portfolio_versions (
            version_id TEXT PRIMARY KEY,
            run_id TEXT NOT NULL,
            candidate_id TEXT NOT NULL,
            status TEXT NOT NULL,
            data TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS ledger_entries (
            entry_id TEXT PRIMARY KEY,
            version_id TEXT NOT NULL,
            entry_type TEXT NOT NULL,
            data TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_ledger_version ON ledger_entries(version_id);
        CREATE TABLE IF NOT EXISTS monitor_runs (
            monitor_id TEXT PRIMARY KEY,
            version_id TEXT NOT NULL,
            monitor_date TEXT NOT NULL,
            data TEXT NOT NULL,
            UNIQUE(version_id, monitor_date)
        );
        CREATE TABLE IF NOT EXISTS reports (
            report_id TEXT PRIMARY KEY,
            run_id TEXT NOT NULL,
            report_type TEXT NOT NULL,
            path TEXT NOT NULL,
            data TEXT NOT NULL
        );
        """
        with self._transaction() as connection:
            connection.executescript(schema)

    def create_run(self, run: ResearchRun) -> ResearchRun:
        with self._transaction() as connection:
            connection.execute(
                "INSERT INTO runs(run_id,status,current_stage,data) VALUES(?,?,?,?)",
                (run.run_id, run.status, run.current_stage, self._dump(run)),
            )
        return run

    def save_run(self, run: ResearchRun) -> ResearchRun:
        run.updated_at = utc_now()
        with self._transaction() as connection:
            cursor = connection.execute(
                "UPDATE runs SET status=?,current_stage=?,data=? WHERE run_id=?",
                (run.status, run.current_stage, self._dump(run), run.run_id),
            )
            if cursor.rowcount != 1:
                raise KeyError(f"研究运行不存在: {run.run_id}")
        return run

    def get_run(self, run_id: str) -> ResearchRun:
        row = self._connection.execute("SELECT data FROM runs WHERE run_id=?", (run_id,)).fetchone()
        if row is None:
            raise KeyError(f"研究运行不存在: {run_id}")
        return ResearchRun.model_validate_json(row["data"])

    def list_runs(self) -> list[ResearchRun]:
        rows = self._connection.execute("SELECT data FROM runs").fetchall()
        runs = [ResearchRun.model_validate_json(row["data"]) for row in rows]
        return sorted(runs, key=lambda item: item.created_at, reverse=True)

    def save_snapshot(self, run_id: str, snapshot: Snapshot) -> Snapshot:
        with self._transaction() as connection:
            connection.execute(
                "INSERT OR REPLACE INTO snapshots(snapshot_id,run_id,data) VALUES(?,?,?)",
                (snapshot.snapshot_id, run_id, self._dump(snapshot)),
            )
        return snapshot

    def get_snapshot(self, snapshot_id: str) -> Snapshot:
        row = self._connection.execute(
            "SELECT data FROM snapshots WHERE snapshot_id=?", (snapshot_id,)
        ).fetchone()
        if row is None:
            raise KeyError(f"数据快照不存在: {snapshot_id}")
        return Snapshot.model_validate_json(row["data"])

    def save_candidate(self, run_id: str, candidate: PortfolioCandidate) -> PortfolioCandidate:
        candidate.run_id = run_id
        with self._transaction() as connection:
            connection.execute(
                "INSERT OR REPLACE INTO candidates(run_id,candidate_id,owner,data,updated_at) VALUES(?,?,?,?,?)",
                (run_id, candidate.candidate_id, candidate.owner, self._dump(candidate), utc_now().isoformat()),
            )
        return candidate

    def get_candidate(self, run_id: str, candidate_id: str) -> PortfolioCandidate:
        row = self._connection.execute(
            "SELECT data FROM candidates WHERE run_id=? AND candidate_id=?",
            (run_id, candidate_id),
        ).fetchone()
        if row is None:
            raise KeyError(f"候选组合不存在: {candidate_id}")
        return PortfolioCandidate.model_validate_json(row["data"])

    def list_candidates(self, run_id: str) -> list[PortfolioCandidate]:
        rows = self._connection.execute(
            "SELECT data FROM candidates WHERE run_id=? ORDER BY candidate_id", (run_id,)
        ).fetchall()
        return [PortfolioCandidate.model_validate_json(row["data"]) for row in rows]

    def save_audit(self, audit: RunAuditLog) -> RunAuditLog:
        with self._transaction() as connection:
            connection.execute(
                "INSERT OR REPLACE INTO audit_logs(audit_id,run_id,agent,stage,attempt,data) VALUES(?,?,?,?,?,?)",
                (audit.audit_id, audit.run_id, audit.agent, audit.stage, audit.attempt, self._dump(audit)),
            )
        return audit

    def list_audits(self, run_id: str | None = None) -> list[RunAuditLog]:
        if run_id:
            rows = self._connection.execute(
                "SELECT data FROM audit_logs WHERE run_id=?", (run_id,)
            ).fetchall()
        else:
            rows = self._connection.execute("SELECT data FROM audit_logs").fetchall()
        audits = [RunAuditLog.model_validate_json(row["data"]) for row in rows]
        return sorted(audits, key=lambda item: (item.started_at, item.attempt))

    def append_event(self, event: WorkflowEvent) -> WorkflowEvent:
        with self._transaction() as connection:
            connection.execute(
                "INSERT INTO workflow_events(event_id,run_id,stage,status,data) VALUES(?,?,?,?,?)",
                (event.event_id, event.run_id, event.stage, event.status, self._dump(event)),
            )
        return event

    def list_events(self, run_id: str) -> list[WorkflowEvent]:
        rows = self._connection.execute(
            "SELECT data FROM workflow_events WHERE run_id=?", (run_id,)
        ).fetchall()
        return [WorkflowEvent.model_validate_json(row["data"]) for row in rows]

    def save_risk_review(self, review: RiskReview) -> RiskReview:
        with self._transaction() as connection:
            connection.execute(
                "INSERT OR REPLACE INTO risk_reviews(review_id,run_id,stage,data) VALUES(?,?,?,?)",
                (review.review_id, review.run_id, review.stage, self._dump(review)),
            )
        return review

    def list_risk_reviews(self, run_id: str) -> list[RiskReview]:
        rows = self._connection.execute(
            "SELECT data FROM risk_reviews WHERE run_id=?", (run_id,)
        ).fetchall()
        return [RiskReview.model_validate_json(row["data"]) for row in rows]

    def save_version(self, version: PortfolioVersion) -> PortfolioVersion:
        with self._transaction() as connection:
            connection.execute(
                "INSERT OR REPLACE INTO portfolio_versions(version_id,run_id,candidate_id,status,data) VALUES(?,?,?,?,?)",
                (version.version_id, version.run_id, version.candidate_id, version.status, self._dump(version)),
            )
        return version

    def get_version(self, version_id: str) -> PortfolioVersion:
        row = self._connection.execute(
            "SELECT data FROM portfolio_versions WHERE version_id=?", (version_id,)
        ).fetchone()
        if row is None:
            raise KeyError(f"冻结版本不存在: {version_id}")
        return PortfolioVersion.model_validate_json(row["data"])

    def list_versions(self, run_id: str | None = None) -> list[PortfolioVersion]:
        if run_id:
            rows = self._connection.execute(
                "SELECT data FROM portfolio_versions WHERE run_id=?", (run_id,)
            ).fetchall()
        else:
            rows = self._connection.execute("SELECT data FROM portfolio_versions").fetchall()
        return [PortfolioVersion.model_validate_json(row["data"]) for row in rows]

    def append_ledger(self, entry: LedgerEntry) -> LedgerEntry:
        with self._transaction() as connection:
            connection.execute(
                "INSERT INTO ledger_entries(entry_id,version_id,entry_type,data) VALUES(?,?,?,?)",
                (entry.entry_id, entry.version_id, entry.entry_type, self._dump(entry)),
            )
        return entry

    def list_ledger(self, version_id: str) -> list[LedgerEntry]:
        rows = self._connection.execute(
            "SELECT data FROM ledger_entries WHERE version_id=?", (version_id,)
        ).fetchall()
        return [LedgerEntry.model_validate_json(row["data"]) for row in rows]

    def save_monitor(self, metrics: DailyMonitorMetrics) -> DailyMonitorMetrics:
        with self._transaction() as connection:
            connection.execute(
                "INSERT OR REPLACE INTO monitor_runs(monitor_id,version_id,monitor_date,data) VALUES(?,?,?,?)",
                (metrics.monitor_id, metrics.version_id, metrics.monitor_date.isoformat(), self._dump(metrics)),
            )
        return metrics

    def list_monitor_runs(self, version_id: str) -> list[DailyMonitorMetrics]:
        rows = self._connection.execute(
            "SELECT data FROM monitor_runs WHERE version_id=? ORDER BY monitor_date", (version_id,)
        ).fetchall()
        return [DailyMonitorMetrics.model_validate_json(row["data"]) for row in rows]

    def save_report(self, report: ReportArtifact) -> ReportArtifact:
        with self._transaction() as connection:
            connection.execute(
                "INSERT OR REPLACE INTO reports(report_id,run_id,report_type,path,data) VALUES(?,?,?,?,?)",
                (report.report_id, report.run_id, report.report_type, report.path, self._dump(report)),
            )
        return report

    def get_report(self, report_id: str) -> ReportArtifact:
        row = self._connection.execute(
            "SELECT data FROM reports WHERE report_id=?", (report_id,)
        ).fetchone()
        if row is None:
            raise KeyError(f"报告不存在: {report_id}")
        return ReportArtifact.model_validate_json(row["data"])

    def list_reports(self, run_id: str) -> list[ReportArtifact]:
        rows = self._connection.execute(
            "SELECT data FROM reports WHERE run_id=?", (run_id,)
        ).fetchall()
        return [ReportArtifact.model_validate_json(row["data"]) for row in rows]

    def delete_report(self, report_id: str) -> ReportArtifact:
        report = self.get_report(report_id)
        with self._transaction() as connection:
            connection.execute("DELETE FROM reports WHERE report_id=?", (report_id,))
        return report

    def delete_version(self, version_id: str) -> dict[str, Any]:
        version = self.get_version(version_id)
        with self._transaction() as connection:
            monitor_deleted = connection.execute(
                "DELETE FROM monitor_runs WHERE version_id=?", (version_id,)
            ).rowcount
            ledger_deleted = connection.execute(
                "DELETE FROM ledger_entries WHERE version_id=?", (version_id,)
            ).rowcount
            connection.execute(
                "DELETE FROM portfolio_versions WHERE version_id=?", (version_id,)
            )
            run_row = connection.execute(
                "SELECT data FROM runs WHERE run_id=?", (version.run_id,)
            ).fetchone()
            if run_row is not None:
                run = ResearchRun.model_validate_json(run_row["data"])
                if run.version_id == version_id:
                    run.version_id = None
                    run.updated_at = utc_now()
                    connection.execute(
                        "UPDATE runs SET status=?,current_stage=?,data=? WHERE run_id=?",
                        (run.status, run.current_stage, self._dump(run), run.run_id),
                    )
        return {
            "version_id": version_id,
            "run_id": version.run_id,
            "deleted_monitors": int(monitor_deleted or 0),
            "deleted_ledger_entries": int(ledger_deleted or 0),
        }

    def delete_run(self, run_id: str) -> dict[str, Any]:
        self.get_run(run_id)
        reports = self.list_reports(run_id)
        versions = self.list_versions(run_id)
        version_ids = [item.version_id for item in versions]
        with self._transaction() as connection:
            deleted_monitors = 0
            deleted_ledger = 0
            for version_id in version_ids:
                deleted_monitors += int(
                    connection.execute(
                        "DELETE FROM monitor_runs WHERE version_id=?", (version_id,)
                    ).rowcount
                    or 0
                )
                deleted_ledger += int(
                    connection.execute(
                        "DELETE FROM ledger_entries WHERE version_id=?", (version_id,)
                    ).rowcount
                    or 0
                )
            connection.execute("DELETE FROM portfolio_versions WHERE run_id=?", (run_id,))
            connection.execute("DELETE FROM reports WHERE run_id=?", (run_id,))
            connection.execute("DELETE FROM risk_reviews WHERE run_id=?", (run_id,))
            connection.execute("DELETE FROM workflow_events WHERE run_id=?", (run_id,))
            connection.execute("DELETE FROM audit_logs WHERE run_id=?", (run_id,))
            connection.execute("DELETE FROM candidates WHERE run_id=?", (run_id,))
            connection.execute("DELETE FROM snapshots WHERE run_id=?", (run_id,))
            connection.execute("DELETE FROM runs WHERE run_id=?", (run_id,))
        return {
            "run_id": run_id,
            "reports": reports,
            "deleted_reports": len(reports),
            "deleted_versions": len(version_ids),
            "deleted_monitors": deleted_monitors,
            "deleted_ledger_entries": deleted_ledger,
        }

    def close(self) -> None:
        with self._lock:
            self._connection.close()
