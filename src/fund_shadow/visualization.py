from __future__ import annotations

import csv
import html
import math
import os
import tempfile
from datetime import date
from pathlib import Path
from typing import Any

from fund_shadow.schemas import PortfolioCandidate, Snapshot


_COLORS = ("#2563eb", "#dc2626", "#059669", "#d97706", "#7c3aed")


def build_advice_visualization(
    snapshot: Snapshot,
    candidate: PortfolioCandidate,
    output_dir: Path,
) -> dict[str, Any]:
    """为最终自主策略组合生成 90 个交易日走势图（SVG）和底层 CSV。

    - 有目标/参考基金：上图展示组合、基金与基准指数累计收益率；
      下图展示组合相对目标基金的累计偏离。
    - 没有目标基金：展示组合与基准指数（优先基金跟踪指数，否则中证500）的累计收益率。
    """

    directory = Path(output_dir).expanduser().resolve()
    directory.mkdir(parents=True, exist_ok=True)
    series_data = _build_series(snapshot, candidate)
    dates: list[date] = series_data["dates"]
    if len(dates) < 2:
        return {
            "ok": False,
            "error": "共同交易日不足两日，无法生成组合走势图。",
            "attachments": [],
            "markdown": "",
            "summary": {},
        }

    panels: list[dict[str, Any]] = []
    cumulative_series: list[dict[str, Any]] = [
        {
            "name": "最终组合",
            "values": series_data["portfolio"],
            "color": _COLORS[0],
        }
    ]
    target_name = snapshot.target_fund_name or snapshot.reference_fund_name
    if series_data["target"] is not None:
        cumulative_series.append(
            {
                "name": f"目标基金 {target_name or snapshot.target_fund_code or snapshot.reference_fund_code or ''}".strip(),
                "values": series_data["target"],
                "color": _COLORS[1],
            }
        )
    if series_data["benchmark"] is not None:
        cumulative_series.append(
            {
                "name": f"基准 {snapshot.benchmark_index_name or snapshot.benchmark_index_code or '中证500'}",
                "values": series_data["benchmark"],
                "color": _COLORS[2],
            }
        )
    panels.append(
        {
            "title": "累计收益率走势",
            "series": cumulative_series,
        }
    )
    deviation = _deviation(series_data["portfolio"], series_data["target"])
    if any(value is not None for value in deviation):
        panels.append(
            {
                "title": "相对目标基金累计偏离（组合收益 − 基金收益）",
                "series": [
                    {
                        "name": "累计偏离",
                        "values": deviation,
                        "color": _COLORS[3],
                    }
                ],
            }
        )

    benchmark_available = series_data["benchmark"] is not None
    title = (
        f"最终组合最近 {max(0, len(dates) - 1)} 个交易日收益率与基准对比"
        if benchmark_available
        else f"最终组合最近 {max(0, len(dates) - 1)} 个交易日收益率走势"
        "（基准数据未取得）"
    )
    width = 1040
    panel_height = 240
    height = 150 + panel_height * len(panels)
    svg = _render_svg(
        title=title,
        dates=dates,
        panels=panels,
        width=width,
        height=height,
        panel_height=panel_height,
        footer=_footer(snapshot, benchmark_available=benchmark_available),
    )
    svg_path = directory / "portfolio-vs-benchmark.svg"
    csv_path = directory / "portfolio-vs-benchmark.csv"
    _atomic_write_text(svg_path, svg)
    _write_csv(csv_path, dates, series_data, deviation)
    summary = _summary(snapshot, candidate, series_data, deviation, len(dates))
    markdown = _markdown(summary, svg_path.name)
    return {
        "ok": True,
        "chart_path": str(svg_path),
        "data_path": str(csv_path),
        "attachments": [str(svg_path), str(csv_path)],
        "markdown": markdown,
        "summary": summary,
        "series": series_data,
    }


def _build_series(
    snapshot: Snapshot,
    candidate: PortfolioCandidate,
) -> dict[str, Any]:
    if snapshot.lookback_window is not None:
        start = snapshot.lookback_window.start
        end = snapshot.lookback_window.end
    else:
        start = snapshot.fit_window.start
        end = snapshot.as_of
    weights = dict(candidate.stock_weights)
    weights.update(candidate.proxy_weights)
    weights = {symbol: float(weight) for symbol, weight in weights.items() if weight > 0}
    bars_by_symbol: dict[str, dict[date, float]] = {}
    for bar in snapshot.stock_prices:
        if bar.symbol in weights and start <= bar.trade_date <= end:
            bars_by_symbol.setdefault(bar.symbol, {})[bar.trade_date] = float(bar.close)
    if bars_by_symbol:
        common_dates = set.intersection(
            *(set(series) for series in bars_by_symbol.values())
        )
        dates = sorted(day for day in common_dates if day <= snapshot.as_of)
    else:
        dates = []
    if len(dates) < 2:
        # 全现金组合没有行情时，用基金净值/指数日期形成平线。
        auxiliary: set[date] = set()
        for nav in snapshot.fund_nav:
            if start <= nav.nav_date <= end:
                auxiliary.add(nav.nav_date)
        for bar in snapshot.benchmark_index_prices:
            if start <= bar.trade_date <= end:
                auxiliary.add(bar.trade_date)
        dates = sorted(auxiliary)
    target_code = snapshot.target_fund_code or snapshot.reference_fund_code
    nav_map = {
        nav.nav_date: float(nav.unit_nav)
        for nav in snapshot.fund_nav
        if start <= nav.nav_date <= end and nav.unit_nav > 0
    } if target_code else {}
    index_map = {
        bar.trade_date: float(bar.close)
        for bar in snapshot.benchmark_index_prices
        if start <= bar.trade_date <= end and bar.close > 0
    } if snapshot.benchmark_index_code else {}
    # 只保留所有可用比较序列都有数据的共同日期，确保组合、基金和基准
    # 使用同一起始净值/点位计算累计收益率，避免把不同基期的收益放在一起比较。
    for value_map in (nav_map, index_map):
        if not value_map:
            continue
        common_with_series = [day for day in dates if day in value_map]
        if len(common_with_series) >= 2:
            dates = common_with_series
    cash = float(candidate.cash_weight)
    portfolio: list[float | None] = []
    if bars_by_symbol and dates:
        for day in dates:
            value = cash
            for symbol, weight in weights.items():
                series = bars_by_symbol.get(symbol, {})
                base = series.get(dates[0])
                current = series.get(day)
                if base and current and base > 0:
                    value += weight * current / base
            portfolio.append(value - 1.0)
    else:
        portfolio = [0.0 for _ in dates]

    target: list[float | None] | None = None
    if target_code and sum(1 for day in dates if day in nav_map) >= 2:
        target = _cumulative_from_map(dates, nav_map)
        if not any(value is not None for value in target):
            target = None
    benchmark: list[float | None] | None = None
    if snapshot.benchmark_index_code and sum(
        1 for day in dates if day in index_map
    ) >= 2:
        benchmark = _cumulative_from_map(dates, index_map)
        if not any(value is not None for value in benchmark):
            benchmark = None
    return {
        "dates": dates,
        "portfolio": portfolio,
        "target": target,
        "benchmark": benchmark,
    }


def _cumulative_from_map(
    dates: list[date],
    value_map: dict[date, float],
) -> list[float | None]:
    if not value_map:
        return [None for _ in dates]
    base_date = dates[0] if dates else min(value_map)
    base_value = value_map.get(base_date)
    if base_value is None or base_value <= 0:
        return [None for _ in dates]
    result: list[float | None] = []
    for day in dates:
        value = value_map.get(day)
        if value is None or base_value <= 0:
            result.append(None)
        else:
            result.append(value / base_value - 1.0)
    return result


def _deviation(
    portfolio: list[float | None],
    target: list[float | None] | None,
) -> list[float | None]:
    if target is None:
        return []
    result: list[float | None] = []
    for left, right in zip(portfolio, target):
        if left is None or right is None:
            result.append(None)
        else:
            result.append(left - right)
    return result


def _render_svg(
    *,
    title: str,
    dates: list[date],
    panels: list[dict[str, Any]],
    width: int,
    height: int,
    panel_height: int,
    footer: str,
) -> str:
    margin_left = 78
    margin_right = 32
    margin_top = 58
    plot_width = width - margin_left - margin_right
    chart_bottom_padding = 46
    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
        f'viewBox="0 0 {width} {height}" role="img" aria-label="{_svg_escape(title)}">',
        "<style>",
        "text{font-family:'Microsoft YaHei','SimHei','Noto Sans CJK SC',Arial,sans-serif;fill:#1f2937}",
        ".title{font-size:20px;font-weight:700}",
        ".panel-title{font-size:14px;font-weight:600}",
        ".tick{font-size:11px;fill:#4b5563}",
        ".legend{font-size:12px}",
        ".grid{stroke:#e5e7eb;stroke-width:1}",
        ".axis{stroke:#9ca3af;stroke-width:1}",
        ".zero{stroke:#9ca3af;stroke-width:1;stroke-dasharray:4 4}",
        "</style>",
        f'<rect x="0" y="0" width="{width}" height="{height}" fill="#ffffff"/>',
        f'<text class="title" x="{margin_left}" y="32">{_svg_escape(title)}</text>',
    ]
    for panel_index, panel in enumerate(panels):
        top = margin_top + panel_index * panel_height
        plot_top = top + 28
        plot_bottom = top + panel_height - chart_bottom_padding
        plot_height = plot_bottom - plot_top
        values = [
            value
            for series in panel["series"]
            for value in series["values"]
            if value is not None and math.isfinite(value)
        ]
        if not values:
            continue
        low = min(values)
        high = max(values)
        if not (low <= 0 <= high):
            pad = max((high - low) * 0.12, 0.005)
            low -= pad
            high += pad
        else:
            pad = max((high - low) * 0.08, 0.003)
            low -= pad
            high += pad
        if high - low < 1e-9:
            high = low + 0.01

        def x_coord(index: int) -> float:
            if len(dates) <= 1:
                return margin_left
            return margin_left + plot_width * index / (len(dates) - 1)

        def y_coord(value: float) -> float:
            return plot_top + plot_height * (high - value) / (high - low)

        parts.append(
            f'<text class="panel-title" x="{margin_left}" y="{top + 14}">'
            f'{_svg_escape(str(panel["title"]))}</text>'
        )
        for tick_index in range(6):
            value = low + (high - low) * tick_index / 5.0
            y = y_coord(value)
            parts.append(
                f'<line class="grid" x1="{margin_left}" y1="{y:.2f}" '
                f'x2="{margin_left + plot_width}" y2="{y:.2f}"/>'
            )
            parts.append(
                f'<text class="tick" x="{margin_left - 8}" y="{y + 4:.2f}" '
                f'text-anchor="end">{value * 100:.1f}%</text>'
            )
        if low <= 0 <= high:
            y0 = y_coord(0.0)
            parts.append(
                f'<line class="zero" x1="{margin_left}" y1="{y0:.2f}" '
                f'x2="{margin_left + plot_width}" y2="{y0:.2f}"/>'
            )
        parts.append(
            f'<line class="axis" x1="{margin_left}" y1="{plot_top}" '
            f'x2="{margin_left}" y2="{plot_bottom}"/>'
        )
        parts.append(
            f'<line class="axis" x1="{margin_left}" y1="{plot_bottom}" '
            f'x2="{margin_left + plot_width}" y2="{plot_bottom}"/>'
        )
        tick_positions = sorted(
            {0, len(dates) - 1, len(dates) // 4, len(dates) // 2, (3 * len(dates)) // 4}
        )
        for position in tick_positions:
            x = x_coord(position)
            parts.append(
                f'<line class="axis" x1="{x:.2f}" y1="{plot_bottom}" '
                f'x2="{x:.2f}" y2="{plot_bottom + 4}"/>'
            )
            parts.append(
                f'<text class="tick" x="{x:.2f}" y="{plot_bottom + 18}" '
                f'text-anchor="middle">{dates[position].strftime("%m-%d")}</text>'
            )
        legend_x = margin_left
        legend_y = plot_bottom + 36
        for series in panel["series"]:
            points: list[tuple[float, float]] = []
            values_series = series["values"]
            for index, value in enumerate(values_series):
                if value is None or not math.isfinite(value):
                    if len(points) >= 2:
                        parts.append(
                            _polyline(points, str(series["color"]), plot_top, plot_bottom, margin_left, margin_left + plot_width)
                        )
                    points = []
                    continue
                points.append((x_coord(index), y_coord(value)))
            if len(points) >= 2:
                parts.append(
                    _polyline(points, str(series["color"]), plot_top, plot_bottom, margin_left, margin_left + plot_width)
                )
            elif len(points) == 1:
                parts.append(
                    f'<circle cx="{points[0][0]:.2f}" cy="{points[0][1]:.2f}" r="2.5" '
                    f'fill="{series["color"]}"/>'
                )
            legend_text = str(series["name"])
            text_width = _legend_text_width(legend_text)
            item_width = 16 + 6 + text_width + 24
            if legend_x + item_width > margin_left + plot_width:
                # 极多序列时换到下一行；当前组合最多展示三条收益曲线。
                legend_x = margin_left
                legend_y += 16
            parts.append(
                f'<line x1="{legend_x}" y1="{legend_y - 4}" x2="{legend_x + 16}" '
                f'y2="{legend_y - 4}" stroke="{series["color"]}" stroke-width="3"/>'
            )
            parts.append(
                f'<text class="legend" x="{legend_x + 21}" y="{legend_y}" '
                f'text-anchor="start">{_svg_escape(legend_text)}</text>'
            )
            legend_x += item_width
    parts.append(
        f'<text class="tick" x="{margin_left}" y="{height - 18}">{_svg_escape(footer)}</text>'
    )
    parts.append("</svg>")
    return "\n".join(parts)


def _polyline(
    points: list[tuple[float, float]],
    color: str,
    plot_top: float,
    plot_bottom: float,
    left: float,
    right: float,
) -> str:
    coords = " ".join(f"{x:.2f},{y:.2f}" for x, y in points)
    return (
        f'<polyline points="{coords}" fill="none" stroke="{color}" '
        f'stroke-width="2.2" stroke-linejoin="round" stroke-linecap="round"/>'
    )


def _footer(snapshot: Snapshot, *, benchmark_available: bool = True) -> str:
    if not benchmark_available:
        return (
            f"窗口截至 {snapshot.as_of.isoformat()}；基准指数行情未取得，"
            "未展示基准比较；收益率按共同交易日计算，数据仅用于教学研究，"
            "不构成投资建议。"
        )
    benchmark = (
        f"{snapshot.benchmark_index_name or ''} {snapshot.benchmark_index_code or ''}".strip()
    )
    if not benchmark:
        benchmark = "未取得基准指数"
    else:
        benchmark += "（默认中证500）" if snapshot.benchmark_index_is_default else ""
    return (
        f"窗口截至 {snapshot.as_of.isoformat()}；基准：{benchmark}；"
        "收益率按共同交易日计算，数据仅用于教学研究，不构成投资建议。"
    )


def _legend_text_width(text: str) -> float:
    return sum(12.0 if ord(character) > 127 else 7.0 for character in text)


def _summary(
    snapshot: Snapshot,
    candidate: PortfolioCandidate,
    series_data: dict[str, Any],
    deviation: list[float | None],
    point_count: int,
) -> dict[str, Any]:
    target_code = snapshot.target_fund_code or snapshot.reference_fund_code
    target_name = snapshot.target_fund_name or snapshot.reference_fund_name

    def last_valid(values: list[float | None]) -> float | None:
        for value in reversed(values):
            if value is not None:
                return value
        return None

    portfolio_return = last_valid(series_data["portfolio"])
    target_return = last_valid(series_data["target"]) if series_data["target"] else None
    benchmark_return = (
        last_valid(series_data["benchmark"]) if series_data["benchmark"] else None
    )
    deviation_return = last_valid(deviation) if deviation else None
    dates = series_data["dates"]
    return {
        "candidate_id": candidate.candidate_id,
        "window": {
            "start": dates[0].isoformat() if dates else None,
            "end": dates[-1].isoformat() if dates else None,
        },
        "trading_days": max(0, point_count - 1),
        "portfolio_total_return": portfolio_return,
        "target_fund": (
            {
                "code": target_code,
                "name": target_name,
                "total_return": target_return,
                "cumulative_deviation": deviation_return,
                "mode": "target_fund",
            }
            if target_code
            else None
        ),
        "benchmark_index": {
            "code": snapshot.benchmark_index_code,
            "name": snapshot.benchmark_index_name,
            "is_default": snapshot.benchmark_index_is_default,
            "source": snapshot.benchmark_index_source,
            "total_return": benchmark_return,
            "available": benchmark_return is not None,
        },
        "benchmark_available": benchmark_return is not None,
        "benchmark_relative_return": (
            portfolio_return - benchmark_return
            if portfolio_return is not None and benchmark_return is not None
            else None
        ),
        "series_points": point_count,
    }


def _markdown(summary: dict[str, Any], chart_file: str) -> str:
    benchmark = summary["benchmark_index"]
    target = summary.get("target_fund")
    parts = ["## 组合可视化", "", f"![最终组合收益率与基准对比]({chart_file})", ""]
    window = summary["window"]
    parts.append(
        f"图表覆盖 {window['start']} 至 {window['end']}，共 {summary['trading_days']} 个收益日。"
    )
    portfolio = _pct(summary.get("portfolio_total_return"))
    bench = _pct(benchmark.get("total_return"))
    if benchmark.get("available"):
        index_label = benchmark.get("name") or benchmark.get("code") or "基准指数"
        if target:
            target_label = target.get("name") or target.get("code")
            parts.append(
                f"最终组合累计收益率 {portfolio}，目标基金「{target_label}」累计收益率 "
                f"{_pct(target.get('total_return'))}，相对目标基金累计偏离 "
                f"{_pct(target.get('cumulative_deviation'))}；"
                f"同期基准 {index_label}（{benchmark.get('code')}）累计收益率 {bench}"
                + ("，为默认中证500。" if benchmark.get("is_default") else "。")
            )
        else:
            parts.append(
                f"最终组合累计收益率 {portfolio}，同期基准 {index_label}"
                f"（{benchmark.get('code')}）累计收益率 {bench}，相对基准 "
                f"{_pct(summary.get('benchmark_relative_return'))}"
                + ("；基准为默认中证500。" if benchmark.get("is_default") else "。")
            )
    else:
        parts.append(
            f"最终组合累计收益率 {portfolio}；基准指数数据未取得，"
            "未展示基准比较，避免用不完整数据替代。"
        )
    parts.append(
        "图中曲线用于展示历史窗口内的相对表现，不代表未来收益，也不构成投资建议。"
    )
    return "\n\n".join(parts)


def _pct(value: Any) -> str:
    if value is None:
        return "—"
    try:
        return f"{float(value) * 100:.2f}%"
    except (TypeError, ValueError):
        return "—"


def _write_csv(
    path: Path,
    dates: list[date],
    series_data: dict[str, Any],
    deviation: list[float | None],
) -> None:
    lines = []
    header = ["date", "portfolio_return", "target_fund_return", "deviation", "benchmark_return"]
    lines.append(",".join(header))
    target = series_data["target"]
    benchmark = series_data["benchmark"]
    for index, day in enumerate(dates):
        values = [
            day.isoformat(),
            _csv_value(series_data["portfolio"][index]),
            _csv_value(target[index] if target else None),
            _csv_value(deviation[index] if deviation else None),
            _csv_value(benchmark[index] if benchmark else None),
        ]
        lines.append(",".join(values))
    _atomic_write_text(path, "\n".join(lines) + "\n")


def _csv_value(value: float | None) -> str:
    return "" if value is None else f"{value:.10f}"


def _atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="\n",
            prefix=f".{path.name}-",
            suffix=".tmp",
            dir=path.parent,
            delete=False,
        ) as temporary:
            temporary.write(content)
            temporary.flush()
            os.fsync(temporary.fileno())
            temporary_path = Path(temporary.name)
        os.replace(temporary_path, path)
        temporary_path = None
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)


def _svg_escape(value: str) -> str:
    return html.escape(str(value), quote=True)
