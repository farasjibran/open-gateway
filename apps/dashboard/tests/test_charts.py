"""Server-rendered SVG charts: geometry, escaping and the disclosure tables."""

from __future__ import annotations

import pytest

from apps.dashboard import charts


def test_empty_points_render_an_empty_chart():
    chart = charts.line_chart([], x_key="date", series=[{"key": "calls", "label": "Calls", "color": "accent"}], title="T")
    assert chart.empty is True
    assert chart.svg is None


def test_line_chart_does_not_stretch_its_own_text():
    """``preserveAspectRatio="none"`` would squeeze every axis label."""
    chart = charts.line_chart(
        [{"date": "2026-12-01", "calls": 1}, {"date": "2026-12-02", "calls": 5}],
        x_key="date",
        series=[{"key": "calls", "label": "Calls", "color": "accent"}],
        title="Calls",
    )
    assert "preserveAspectRatio" not in chart.svg
    assert chart.svg.startswith("<svg viewBox=")
    assert chart.empty is False


def test_a_single_point_is_drawn_as_a_dot():
    chart = charts.line_chart(
        [{"date": "2026-12-01", "calls": 3}],
        x_key="date",
        series=[{"key": "calls", "label": "Calls", "color": "accent"}],
        title="Calls",
    )
    assert "<circle" in chart.svg
    assert "<polyline" in chart.svg


def test_hourly_axis_labels_carry_the_day_when_the_range_spans_more_than_one():
    points = [
        {"hour": "2026-12-04T02:00:00+00:00", "calls": 1},
        {"hour": "2026-12-10T12:00:00+00:00", "calls": 2},
    ]
    chart = charts.line_chart(
        points,
        x_key="hour",
        series=[{"key": "calls", "label": "Calls", "color": "accent"}],
        title="Hourly",
    )
    assert "4 Dec 02:00" in chart.svg
    assert "10 Dec 12:00" in chart.svg


def test_same_day_hourly_axis_stays_short():
    points = [
        {"hour": "2026-12-04T02:00:00+00:00", "calls": 1},
        {"hour": "2026-12-04T06:00:00+00:00", "calls": 2},
    ]
    chart = charts.line_chart(
        points,
        x_key="hour",
        series=[{"key": "calls", "label": "Calls", "color": "accent"}],
        title="Hourly",
    )
    assert ">02:00<" in chart.svg


def lane_inputs():
    lanes = [
        {"fingerprint": "aaaa", "label": "claude-pro", "hue": 10, "index": 0},
        {"fingerprint": "bbbb", "label": "claude-backup", "hue": 147, "index": 1},
    ]
    points = [
        {"at": "2026-12-04T02:00:00+00:00", "lane": 0, "fingerprint": "aaaa", "ok": True, "model": "m"},
        {"at": "2026-12-04T03:00:00+00:00", "lane": 1, "fingerprint": "bbbb", "ok": False, "model": "m"},
    ]
    return lanes, points


def test_lane_chart_disclosure_names_the_account_not_the_fingerprint():
    lanes, points = lane_inputs()
    chart = charts.lane_chart(lanes, points, title="Lanes")
    assert [key for key, _ in chart.columns] == ["at", "label", "model", "ok"]
    assert [row["label"] for row in chart.rows] == ["claude-pro", "claude-backup"]


def test_lane_chart_escapes_a_hostile_account_label():
    lanes, points = lane_inputs()
    lanes[0]["label"] = '<script>alert("x")</script>'
    chart = charts.lane_chart(lanes, points, title="Lanes")
    assert "<script>" not in chart.svg
    assert "&lt;script&gt;" in chart.svg


def test_lane_chart_marks_failed_calls_with_an_open_circle():
    lanes, points = lane_inputs()
    chart = charts.lane_chart(lanes, points, title="Lanes")
    assert chart.svg.count("<circle") == 2
    assert 'fill="none"' in chart.svg


def test_stacked_series_clamps_the_axis_to_a_percentage():
    series = [
        {
            "fingerprint": "aaaa",
            "label": "claude-pro",
            "provider": "anthropic",
            "points": [
                {"at": "2026-12-04T02:00:00+00:00", "peak_5h": 61.0},
                {"at": "2026-12-04T03:00:00+00:00", "peak_5h": 100.0},
            ],
        }
    ]
    chart = charts.stacked_series_chart(series, title="Quota", value_key="peak_5h")
    assert ">100%<" in chart.svg
    assert ">133%<" not in chart.svg


def test_stacked_series_disclosure_rows_carry_the_account_label():
    series = [
        {
            "fingerprint": "aaaa",
            "label": "claude-pro",
            "provider": "anthropic",
            "points": [{"at": "2026-12-04T02:00:00+00:00", "peak_5h": 61.0}],
        }
    ]
    chart = charts.stacked_series_chart(series, title="Quota", value_key="peak_5h")
    assert chart.rows[0]["label"] == "claude-pro"


def test_stacked_series_without_points_is_empty():
    chart = charts.stacked_series_chart([], title="Quota", value_key="peak_5h")
    assert chart.empty is True


@pytest.mark.parametrize(
    "value,expected",
    [(0, 1.0), (0.4, 0.5), (7, 10.0), (42, 50.0), (1200, 2000.0)],
)
def test_nice_max_rounds_up(value, expected):
    assert charts._nice_max(value) == expected


@pytest.mark.parametrize(
    "value,expected",
    [(0, "0"), (12, "12"), (1500, "2k"), (2_400_000, "2.4M")],
)
def test_number_formatting(value, expected):
    assert charts._format_number(value) == expected


def test_slug_is_a_usable_element_id():
    assert charts._slug("Calls and output tokens per day (calls)") == (
        "calls-and-output-tokens-per-day-calls"
    )


def test_lane_labels_are_truncated_to_the_gutter():
    lanes, points = lane_inputs()
    lanes[0]["label"] = "claude-pro-1@a-very-long-company-domain.example.test"
    chart = charts.lane_chart(lanes, points, title="Lanes")
    assert "a-very-long-company-domain" not in chart.svg
    assert "…" in chart.svg


def test_lane_labels_start_inside_the_wider_gutter():
    lanes, points = lane_inputs()
    chart = charts.lane_chart(lanes, points, title="Lanes")
    assert ':nth-child(0' not in chart.svg
    # The label anchor is pinned just left of the plot area, which begins at the gutter.
    assert f'x="{charts.LANE_LABEL_WIDTH - 8:.1f}"' in chart.svg
