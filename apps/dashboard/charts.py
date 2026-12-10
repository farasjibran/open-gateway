"""Server-rendered SVG charts.

Charts are drawn on the server for three reasons: no third-party script in the browser,
every chart is a real element with a title for assistive technology, and each chart
ships with the numbers behind it in a disclosure table. Colours come from the CSS
custom properties, so a theme switch needs no chart code.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Sequence

from django.utils.safestring import mark_safe

PADDING = {"top": 14, "right": 12, "bottom": 26, "left": 44}
DEFAULT_WIDTH = 720
DEFAULT_HEIGHT = 220
#: Left gutter for the lane chart: account names are longer than any numeric axis.
LANE_LABEL_WIDTH = 132
LANE_LABEL_CHARS = 20

TOKEN_COLORS = {
    "accent": "var(--color-accent)",
    "ink": "var(--color-ink)",
    "muted": "var(--color-muted)",
    "ok": "var(--color-ok)",
    "warn": "var(--color-warn)",
    "fail": "var(--color-fail)",
    "line": "var(--color-line)",
}


def _format_number(value: float | int) -> str:
    value = float(value)
    if value >= 1_000_000:
        return f"{value / 1_000_000:.1f}M"
    if value >= 1000:
        return f"{value / 1000:.0f}k"
    return f"{value:.0f}"


def _nice_max(value: float) -> float:
    """Round a maximum up to a friendly axis bound."""
    if value <= 0:
        return 1.0
    exponent = math.floor(math.log10(value))
    magnitude = 10**exponent
    for step in (1, 2, 2.5, 5, 10):
        candidate = step * magnitude
        if value <= candidate:
            return candidate
    return 10 * magnitude


def _color(name: str) -> str:
    return TOKEN_COLORS.get(name, TOKEN_COLORS["ink"])


@dataclass
class Chart:
    """An SVG plus what a caller needs to render the empty state and the data table."""

    svg: Any = None
    empty: bool = True
    title: str = ""
    series: list[dict[str, Any]] = field(default_factory=list)
    rows: list[dict[str, Any]] = field(default_factory=list)
    columns: list[tuple[str, str]] = field(default_factory=list)


def line_chart(
    points: Sequence[dict[str, Any]],
    *,
    x_key: str,
    series: Sequence[dict[str, str]],
    title: str,
    x_label: str = "",
    width: int = DEFAULT_WIDTH,
    height: int = DEFAULT_HEIGHT,
) -> Chart:
    """Multi-series line chart. ``series`` items are ``{"key", "label", "color"}``."""
    rows = [point for point in points if point]
    if not rows:
        return Chart(title=title)

    plot_width = width - PADDING["left"] - PADDING["right"]
    plot_height = height - PADDING["top"] - PADDING["bottom"]
    top_value = max(
        (float(point.get(item["key"]) or 0) for point in rows for item in series), default=0.0
    )
    axis_max = _nice_max(top_value)

    def x_at(index: int) -> float:
        if len(rows) == 1:
            return PADDING["left"] + plot_width / 2
        return PADDING["left"] + plot_width * index / (len(rows) - 1)

    def y_at(value: float) -> float:
        return PADDING["top"] + plot_height * (1 - (float(value) / axis_max))

    parts: list[str] = [
        f'<svg viewBox="0 0 {width} {height}" role="img" aria-labelledby="{_slug(title)}-title" '
        'class="chart-svg">',
        f'<title id="{_slug(title)}-title">{title}</title>',
    ]

    for step in range(4):
        value = axis_max * step / 3
        y = y_at(value)
        parts.append(
            f'<line x1="{PADDING["left"]:.1f}" y1="{y:.1f}" x2="{width - PADDING["right"]:.1f}" '
            f'y2="{y:.1f}" stroke="{_color("line")}" stroke-width="1" />'
        )
        parts.append(
            f'<text x="{PADDING["left"] - 8:.1f}" y="{y + 3.5:.1f}" text-anchor="end" '
            f'class="chart-axis">{_format_number(value)}</text>'
        )

    tick_indexes = _tick_indexes(len(rows))
    multi_day = _spans_multiple_days(rows, x_key)
    rendered_x = -1e9
    for index in tick_indexes:
        x = x_at(index)
        # Drop labels that would collide with the previous one.
        if x - rendered_x < 44:
            continue
        rendered_x = x
        anchor = "start" if index == 0 else ("end" if index == len(rows) - 1 else "middle")
        parts.append(
            f'<text x="{x:.1f}" y="{height - 8}" text-anchor="{anchor}" '
            f'class="chart-axis">{_tick_label(str(rows[index].get(x_key, "")), multi_day)}</text>'
        )

    for item in series:
        coordinates = [
            (x_at(index), y_at(float(point.get(item["key"]) or 0)))
            for index, point in enumerate(rows)
        ]
        path = " ".join(f"{x:.1f},{y:.1f}" for x, y in coordinates)
        parts.append(
            f'<polyline points="{path}" fill="none" stroke="{_color(item.get("color", "ink"))}" '
            'stroke-width="2" stroke-linejoin="round" stroke-linecap="round" />'
        )
        if len(coordinates) == 1:
            x, y = coordinates[0]
            parts.append(
                f'<circle cx="{x:.1f}" cy="{y:.1f}" r="3" fill="{_color(item.get("color", "ink"))}" />'
            )

    if x_label:
        parts.append(
            f'<text x="{width - PADDING["right"]}" y="{height - 8}" text-anchor="end" '
            f'class="chart-axis">{x_label}</text>'
        )
    parts.append("</svg>")

    return Chart(
        svg=mark_safe("".join(parts)),
        empty=False,
        title=title,
        series=[dict(item) for item in series],
        rows=list(rows),
        columns=[(x_key, "Bucket")] + [(item["key"], item["label"]) for item in series],
    )


def lane_chart(
    lanes: Sequence[dict[str, Any]],
    points: Sequence[dict[str, Any]],
    *,
    title: str,
    x_key: str = "at",
    width: int = DEFAULT_WIDTH,
    height: int | None = None,
) -> Chart:
    """Timeline of which account served each call: one lane per account."""
    rows = [point for point in points if point]
    if not rows or not lanes:
        return Chart(title=title)

    height = height or max(150, 34 + 26 * len(lanes))
    # Account labels live in the left gutter, which therefore needs more room.
    left = LANE_LABEL_WIDTH
    plot_width = width - left - PADDING["right"]
    plot_height = height - PADDING["top"] - PADDING["bottom"]
    lane_count = max(1, len(lanes))

    def x_at(index: int) -> float:
        if len(rows) == 1:
            return left + plot_width / 2
        return left + plot_width * index / (len(rows) - 1)

    def y_at(lane: int) -> float:
        return PADDING["top"] + plot_height * (lane + 0.5) / lane_count

    parts: list[str] = [
        f'<svg viewBox="0 0 {width} {height}" role="img" aria-labelledby="{_slug(title)}-title" '
        'class="chart-svg">',
        f'<title id="{_slug(title)}-title">{title}</title>',
    ]

    for lane in lanes:
        y = y_at(int(lane["index"]))
        parts.append(
            f'<line x1="{left:.1f}" y1="{y:.1f}" x2="{width - PADDING["right"]:.1f}" '
            f'y2="{y:.1f}" stroke="{_color("line")}" stroke-width="1" />'
        )
        parts.append(
            f'<text x="{left - 8:.1f}" y="{y + 3.5:.1f}" text-anchor="end" '
            f'class="chart-axis">{_escape(_truncate(lane["label"], LANE_LABEL_CHARS))}</text>'
        )

    lane_index = {lane["fingerprint"]: lane["index"] for lane in lanes}
    hue_by_fingerprint = {lane["fingerprint"]: lane["hue"] for lane in lanes}
    lane_labels = {lane["fingerprint"]: lane["label"] for lane in lanes}
    for index, point in enumerate(rows):
        lane = lane_index.get(point["fingerprint"], 0)
        x, y = x_at(index), y_at(int(lane))
        hue = hue_by_fingerprint.get(point["fingerprint"], 0)
        if point.get("ok"):
            parts.append(
                f'<circle cx="{x:.1f}" cy="{y:.1f}" r="3.2" fill="hsl({hue} 55% 42%)" '
                'stroke="var(--color-panel)" stroke-width="1" />'
            )
        else:
            parts.append(
                f'<circle cx="{x:.1f}" cy="{y:.1f}" r="3.6" fill="none" '
                f'stroke="{_color("fail")}" stroke-width="1.6" />'
            )

    first = rows[0].get(x_key, "")
    last = rows[-1].get(x_key, "")
    parts.append(
        f'<text x="{left:.1f}" y="{height - 8}" class="chart-axis">{_short_label(str(first))}</text>'
    )
    parts.append(
        f'<text x="{width - PADDING["right"]}" y="{height - 8}" text-anchor="end" '
        f'class="chart-axis">{_short_label(str(last))}</text>'
    )
    parts.append("</svg>")

    return Chart(
        svg=mark_safe("".join(parts)),
        empty=False,
        title=title,
        series=[{"label": lane["label"], "color": f"hsl({lane['hue']} 55% 42%)"} for lane in lanes],
        rows=[
            {**point, "label": lane_labels.get(point["fingerprint"], point["fingerprint"])}
            for point in rows
        ],
        columns=[(x_key, "Waktu"), ("label", "Akun"), ("model", "Model"), ("ok", "Sukses")],
    )


def stacked_series_chart(
    series: Sequence[dict[str, Any]],
    *,
    title: str,
    value_key: str,
    x_key: str = "at",
    width: int = DEFAULT_WIDTH,
    height: int = DEFAULT_HEIGHT,
) -> Chart:
    """One line per account, sharing an x axis (`limit_trend`)."""
    series = [item for item in series if item.get("points")]
    if not series:
        return Chart(title=title)

    bucket_count = max(len(item["points"]) for item in series)
    plot_width = width - PADDING["left"] - PADDING["right"]
    plot_height = height - PADDING["top"] - PADDING["bottom"]
    top_value = max(
        float(point.get(value_key) or 0) for item in series for point in item["points"]
    )
    axis_max = max(1.0, min(100.0, _nice_max(top_value)))

    def x_at(index: int) -> float:
        if bucket_count == 1:
            return PADDING["left"] + plot_width / 2
        return PADDING["left"] + plot_width * index / (bucket_count - 1)

    def y_at(value: float) -> float:
        return PADDING["top"] + plot_height * (1 - (float(value) / axis_max))

    parts: list[str] = [
        f'<svg viewBox="0 0 {width} {height}" role="img" aria-labelledby="{_slug(title)}-title" '
        'class="chart-svg">',
        f'<title id="{_slug(title)}-title">{title}</title>',
    ]
    for step in range(4):
        value = axis_max * step / 3
        y = y_at(value)
        parts.append(
            f'<line x1="{PADDING["left"]:.1f}" y1="{y:.1f}" x2="{width - PADDING["right"]:.1f}" '
            f'y2="{y:.1f}" stroke="{_color("line")}" stroke-width="1" />'
        )
        parts.append(
            f'<text x="{PADDING["left"] - 8:.1f}" y="{y + 3.5:.1f}" text-anchor="end" '
            f'class="chart-axis">{value:.0f}%</text>'
        )

    legend: list[dict[str, Any]] = []
    for index, item in enumerate(series):
        hue = (index * 47) % 360
        color = f"hsl({hue} 52% 42%)"
        coordinates = [
            (x_at(point_index), y_at(float(point.get(value_key) or 0)))
            for point_index, point in enumerate(item["points"])
        ]
        path = " ".join(f"{x:.1f},{y:.1f}" for x, y in coordinates)
        parts.append(
            f'<polyline points="{path}" fill="none" stroke="{color}" stroke-width="2" '
            'stroke-linejoin="round" />'
        )
        legend.append({"label": item["label"], "color": color})

    first = series[0]["points"][0].get(x_key, "")
    last = series[0]["points"][-1].get(x_key, "")
    parts.append(
        f'<text x="{PADDING["left"]}" y="{height - 8}" class="chart-axis">{_short_label(str(first))}</text>'
    )
    parts.append(
        f'<text x="{width - PADDING["right"]}" y="{height - 8}" text-anchor="end" '
        f'class="chart-axis">{_short_label(str(last))}</text>'
    )
    parts.append("</svg>")

    return Chart(
        svg=mark_safe("".join(parts)),
        empty=False,
        title=title,
        series=legend,
        rows=[{**point, "label": item["label"]} for item in series for point in item["points"]],
        columns=[("label", "Akun"), (x_key, "Waktu"), (value_key, "Puncak")],
    )


def _tick_indexes(count: int, target: int = 6) -> list[int]:
    if count <= 1:
        return [0]
    step = max(1, count // target)
    indexes = list(range(0, count, step))
    if indexes[-1] != count - 1:
        indexes.append(count - 1)
    return indexes


def _spans_multiple_days(rows: Sequence[dict[str, Any]], x_key: str) -> bool:
    """True when an hourly bucket axis crosses a day boundary."""
    stamps = [str(row.get(x_key, "")) for row in rows if row.get(x_key)]
    if len(stamps) < 2 or "T" not in stamps[0]:
        return False
    return stamps[0][:10] != stamps[-1][:10]


def _tick_label(value: str, multi_day: bool) -> str:
    """``2026-12-09T14:00`` -> ``14:00``, or ``9 Dec 14:00`` on a multi-day axis."""
    if multi_day and "T" in value and len(value) >= 16:
        return f"{_short_label(value[:10])} {value[11:16]}"
    return _short_label(value)


def _short_label(value: str) -> str:
    """``2026-02-14`` -> ``14 Feb``; ``2026-02-14T13:00`` -> ``13:00``; else as-is."""
    if not value:
        return ""
    if "T" in value:
        return value.split("T")[-1][:5]
    if len(value) >= 10 and value[4] == "-" and value[7] == "-":
        months = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()
        try:
            month = months[int(value[5:7]) - 1]
        except (ValueError, IndexError):
            return value[:10]
        return f"{int(value[8:10])} {month}"
    return value[:12]


def _slug(value: str) -> str:
    """Element id for a chart: lowercase, single hyphens, no runs or edges."""
    collapsed = "".join(char.lower() if char.isalnum() else "-" for char in value)
    while "--" in collapsed:
        collapsed = collapsed.replace("--", "-")
    return collapsed.strip("-")


def _truncate(value: str, limit: int) -> str:
    text = str(value)
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _escape(value: str) -> str:
    return (
        str(value)
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )