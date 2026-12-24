from __future__ import annotations

import os
import re
import tempfile
import unicodedata
from pathlib import Path

from fund_shadow.schemas import ReportArtifact
from fund_shadow.storage import SQLiteStore


_INVALID_FILENAME = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_WINDOWS_RESERVED = {
    "CON",
    "PRN",
    "AUX",
    "NUL",
    *(f"COM{number}" for number in range(1, 10)),
    *(f"LPT{number}" for number in range(1, 10)),
}


def _safe_stem(value: str, fallback: str) -> str:
    normalized = unicodedata.normalize("NFKC", value)
    stem = _INVALID_FILENAME.sub("_", normalized)
    stem = re.sub(r"\s+", " ", stem).strip(" .")
    if not stem or stem.split(".", 1)[0].upper() in _WINDOWS_RESERVED:
        stem = fallback
    return stem[:80].rstrip(" .") or fallback


class MarkdownReportWriter:
    def __init__(self, store: SQLiteStore):
        self.store = store

    def write(
        self,
        run_id: str,
        report_type: str,
        title: str,
        markdown: str,
        output_dir: Path,
        attachments: list[str] | None = None,
    ) -> ReportArtifact:
        if report_type not in {
            "full_report",
            "short_report",
            "daily_brief",
            "advice_report",
        }:
            raise ValueError(f"不支持的报告类型: {report_type}")

        directory = Path(output_dir).expanduser().resolve()
        directory.mkdir(parents=True, exist_ok=True)
        report = ReportArtifact(
            run_id=run_id,
            report_type=report_type,
            title=title,
            markdown=markdown,
            path="",
            attachments=list(attachments or []),
        )
        stem = _safe_stem(title, report_type)
        path = directory / f"{stem}-{report.report_id}.md"
        report.path = str(path)

        temporary_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                newline="\n",
                prefix=f".{report.report_id}-",
                suffix=".tmp",
                dir=directory,
                delete=False,
            ) as temporary:
                temporary.write(markdown)
                temporary.flush()
                os.fsync(temporary.fileno())
                temporary_path = Path(temporary.name)
            os.replace(temporary_path, path)
            temporary_path = None
            return self.store.save_report(report)
        except Exception:
            if temporary_path is not None:
                temporary_path.unlink(missing_ok=True)
            raise
