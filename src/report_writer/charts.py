"""Charts in reports: a small spec the agent fills (save_chart), rendered here to SVG for both the page and the PDF.

The agent never draws: it picks a form and supplies the numbers, and one renderer makes every chart look the same.
Forms: column ("bar", optionally stacked), horizontal bar ("hbar", for rankings and long labels) and "line" (change
over time). No pie: a part-to-whole reads better as bars. Styling follows the house data-viz method: a validated
categorical palette in fixed order, thin marks with 4px rounded data-ends, hairline grid, a legend from two series,
direct value labels (the light hues are below 3:1 on white, so values are always printed), text in text inks only,
and a native tooltip (<title>) on every mark.
"""

import math
import re
from dataclasses import dataclass
from html import escape
from typing import Literal

from pydantic import BaseModel, Field, ValidationError, model_validator

# reference palette, light mode, validated (scripts/validate_palette.js): fixed order, never cycled
SERIES = ["#257de0", "#f47230", "#00b894", "#f2a600", "#ee7fac", "#008a17"]
INK, INK_2, GRID, AXIS, SURFACE = "#191919", "#666666", "#e7e7e7", "#c2c2c2", "#ffffff"
FONT = "Inter, 'Helvetica Neue', Arial, 'DejaVu Sans', sans-serif"
NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")
REF = re.compile(r"!\[([^\]]*)\]\(chart:([a-z0-9-]+)\)")


class Series(BaseModel):
    name: str = Field(description="Legend name, e.g. 'Q3 2026'")
    values: list[float | None] = Field(description="One value per category, in order; null when unknown")


class ChartSpec(BaseModel):
    type: Literal["bar", "hbar", "line"] = Field(
        description="bar: columns, to compare a few categories. hbar: horizontal bars, for rankings or long "
        "category names. line: change over time (categories are periods, in order)."
    )
    categories: list[str] = Field(description="The x-axis (bar, line) or row (hbar) labels, 2 to 24")
    series: list[Series] = Field(description="1 to 6 series; one value per category each")
    unit: str = Field(default="", description="Unit of the values, e.g. 'EUR k', '%', 'chargers'")
    stacked: bool = Field(default=False, description="bar or hbar: stack the series (parts of a total)")

    @model_validator(mode="after")
    def _check(self) -> ChartSpec:
        if not 2 <= len(self.categories) <= 24:
            raise ValueError("use 2 to 24 categories (one value is a sentence, not a chart)")
        if not 1 <= len(self.series) <= 6:
            raise ValueError("use 1 to 6 series; fold the rest into 'Other' or make a second chart")
        for s in self.series:
            if len(s.values) != len(self.categories):
                raise ValueError(f"series {s.name!r} has {len(s.values)} values for {len(self.categories)} categories")
        if all(v is None for s in self.series for v in s.values):
            raise ValueError("there are no values")
        negative = any(v is not None and v < 0 for s in self.series for v in s.values)
        if self.stacked and (self.type == "line" or negative):
            raise ValueError("stacked works for 'bar' and 'hbar' with values of 0 or more")
        return self


def validate(name: str, spec: dict) -> ChartSpec:
    """The spec, or a ValueError whose message tells the agent what to fix."""
    if not NAME.match(name):
        raise ValueError("name: lowercase letters, digits and hyphens, e.g. 'revenue-by-quarter'")
    try:
        return ChartSpec.model_validate(spec)
    except ValidationError as e:
        problems = (f"{'.'.join(map(str, err['loc'])) or 'chart'}: {err['msg']}" for err in e.errors())
        raise ValueError("; ".join(problems)) from None


def references(markdown: str) -> list[str]:
    """Chart names a text places with ![caption](chart:name)."""
    return [m.group(2) for m in REF.finditer(markdown)]


# ---- rendering ------------------------------------------------------------------------------------------------------


def _ticks(lo: float, hi: float, count: int = 5) -> list[float]:
    """Clean tick values covering lo..hi (both include 0 for bars)."""
    if hi == lo:
        hi = lo + 1
    raw = (hi - lo) / count
    step = 10 ** math.floor(math.log10(raw))
    step *= next(m for m in (1, 2, 2.5, 5, 10) if m * step >= raw)
    start = math.floor(lo / step) * step
    ticks = [start]
    while ticks[-1] < hi - 1e-9:
        ticks.append(round(ticks[-1] + step, 10))
    return ticks


def fmt(value: float, compact: bool = False) -> str:
    if compact and abs(value) >= 10_000:
        for size, suffix in ((1e9, "B"), (1e6, "M"), (1e3, "K")):
            if abs(value) >= size:
                return f"{value / size:.1f}".rstrip("0").rstrip(".") + suffix
    if float(value).is_integer():
        return f"{int(value):,}"
    return f"{value:,.2f}".rstrip("0").rstrip(".") if abs(value) < 10 else f"{value:,.1f}".rstrip("0").rstrip(".")


def _width(text: str, size: float = 11) -> float:
    return len(text) * size * 0.56  # average glyph width of a UI sans; good enough to avoid collisions


def _fit(text: str, room: float, size: float = 11) -> str:
    if _width(text, size) <= room:
        return text
    keep = max(1, int(room / (size * 0.56)) - 1)
    return text[:keep] + "…"


def _text(
    x: float, y: float, text: str, *, anchor: str = "middle", fill: str = INK_2, size: int = 11, weight: int = 400
):
    return (
        f'<text x="{x:.1f}" y="{y:.1f}" text-anchor="{anchor}" fill="{fill}" font-size="{size}" '
        f'font-weight="{weight}">{escape(text)}</text>'
    )


def _column(x: float, w: float, base: float, end: float, radius: float = 4) -> str:
    """A vertical bar from the baseline (square) to its data end (rounded)."""
    r = min(radius, w / 2, abs(end - base))
    s = -1 if end <= base else 1  # -1: grows up
    return (
        f"M{x:.1f},{base:.1f}V{end - s * r:.1f}Q{x:.1f},{end:.1f} {x + r:.1f},{end:.1f}"
        f"H{x + w - r:.1f}Q{x + w:.1f},{end:.1f} {x + w:.1f},{end - s * r:.1f}V{base:.1f}Z"
    )


def _row_bar(y: float, h: float, base: float, end: float, radius: float = 4) -> str:
    """A horizontal bar from the baseline (square) to its data end (rounded)."""
    r = min(radius, h / 2, abs(end - base))
    s = 1 if end >= base else -1
    return (
        f"M{base:.1f},{y:.1f}H{end - s * r:.1f}Q{end:.1f},{y:.1f} {end:.1f},{y + r:.1f}"
        f"V{y + h - r:.1f}Q{end:.1f},{y + h:.1f} {end - s * r:.1f},{y + h:.1f}H{base:.1f}Z"
    )


def _mark(path: str, color: str, tip: str) -> str:
    return f'<path d="{path}" fill="{color}"><title>{escape(tip)}</title></path>'


def _legend(spec: ChartSpec, width: float) -> tuple[list[str], float]:
    """Swatches + names in a row (wrapping), for two or more series. Returns the elements and the height used."""
    if len(spec.series) < 2:
        return [], 0
    out, x, y = [], 0.0, 14.0
    for i, s in enumerate(spec.series):
        w = 14 + _width(s.name) + 18
        if x and x + w > width:
            x, y = 0, y + 18
        out.append(f'<rect x="{x:.1f}" y="{y - 9:.1f}" width="10" height="10" rx="2" fill="{SERIES[i]}"/>')
        out.append(_text(x + 15, y, s.name, anchor="start"))
        x += w
    return out, y + 12


@dataclass
class _Frame:
    """What every form shares: the spec, the value scale and the space above the plot."""

    spec: ChartSpec
    width: int
    body: list[str]
    plot_top: float
    lo: float
    hi: float
    ticks: list[float]
    compact: bool

    def tip(self, series: Series, category: str, value: float) -> str:
        unit = f" ({self.spec.unit})" if self.spec.unit else ""
        who = f"{series.name} · " if len(self.spec.series) > 1 else ""
        return f"{who}{category}: {fmt(value)}{unit}"


def render(spec: ChartSpec, width: int = 640) -> str:
    legend, top = _legend(spec, width)
    values = [v for s in spec.series for v in s.values if v is not None]
    if spec.stacked:
        lo, hi = 0.0, max(sum(s.values[i] or 0 for s in spec.series) for i in range(len(spec.categories)))
    elif spec.type == "line":  # a line needn't start at zero
        lo, hi = min(values), max(values)
        lo, hi = (lo - 1, hi + 1) if lo == hi else (lo, hi)
    else:  # bars always grow from zero
        lo, hi = min([*values, 0.0]), max([*values, 0.0])
    ticks = _ticks(lo, hi)
    frame = _Frame(
        spec=spec,
        width=width,
        body=list(legend),
        plot_top=top + (34 if spec.unit else 14),
        lo=ticks[0],
        hi=ticks[-1],
        ticks=ticks,
        compact=max(abs(ticks[0]), abs(ticks[-1])) >= 10_000,
    )
    if spec.type == "hbar":
        return _render_rows(frame)
    return _render_columns_or_line(frame)


def _render_columns_or_line(f: _Frame) -> str:
    spec, body, height = f.spec, f.body, 300
    left = max(_width(fmt(t, f.compact)) for t in f.ticks) + 10
    right = 56 if spec.type == "line" else 12
    plot_h, plot_w = height - f.plot_top - 28, f.width - left - right

    def y(v: float) -> float:
        return f.plot_top + plot_h * (f.hi - v) / (f.hi - f.lo)

    if spec.unit:
        body.append(_text(0, f.plot_top - 18, spec.unit, anchor="start"))
    for t in f.ticks:  # hairline grid + tick labels
        body.append(
            f'<line x1="{left:.1f}" x2="{f.width - right:.1f}" y1="{y(t):.1f}" y2="{y(t):.1f}" stroke="{GRID}"/>'
        )
        body.append(_text(left - 8, y(t) + 4, fmt(t, f.compact), anchor="end"))
    base = y(0) if f.lo <= 0 <= f.hi else y(f.lo)
    body.append(f'<line x1="{left:.1f}" x2="{f.width - right:.1f}" y1="{base:.1f}" y2="{base:.1f}" stroke="{AXIS}"/>')
    band = plot_w / len(spec.categories)
    for i, cat in enumerate(spec.categories):  # labels fitted to their band; the full name is in the tooltips
        body.append(_text(left + band * (i + 0.5), height - 8, _fit(cat, band - 4)))
    if spec.type == "line":
        _lines(f, left, band, y)
    else:
        _columns(f, left, band, base, y)
    return _svg(f.width, height, body)


def _lines(f: _Frame, left: float, band: float, y) -> None:
    for si, s in enumerate(f.spec.series):
        pts = [(left + band * (i + 0.5), y(v), v, i) for i, v in enumerate(s.values) if v is not None]
        d = " ".join(f"{'M' if k == 0 else 'L'}{px:.1f},{py:.1f}" for k, (px, py, _, _) in enumerate(pts))
        f.body.append(
            f'<path d="{d}" fill="none" stroke="{SERIES[si]}" stroke-width="2" '
            'stroke-linejoin="round" stroke-linecap="round"/>'
        )
        for px, py, v, i in pts:  # invisible hit targets, larger than the line, carry the tooltips
            tip = escape(f.tip(s, f.spec.categories[i], v))
            f.body.append(f'<circle cx="{px:.1f}" cy="{py:.1f}" r="9" fill="transparent"><title>{tip}</title></circle>')
        px, py, v, _ = pts[-1]  # end dot with a surface ring, and the end value
        f.body.append(
            f'<circle cx="{px:.1f}" cy="{py:.1f}" r="4" fill="{SERIES[si]}" stroke="{SURFACE}" stroke-width="2"/>'
        )
        f.body.append(_text(px + 8, py + 4, fmt(v), anchor="start", fill=INK))


def _columns(f: _Frame, left: float, band: float, base: float, y) -> None:
    spec, n = f.spec, len(f.spec.categories)
    k = 1 if spec.stacked else len(spec.series)
    bar_w = min(24.0, (band * 0.72 - 2 * (k - 1)) / k)
    group = bar_w * k + 2 * (k - 1)
    label = n * k <= 16  # values at the tips while that stays readable; the tooltips always have them
    for i in range(n):
        x0 = left + band * i + (band - group) / 2
        stack = 0.0
        for si, s in enumerate(spec.series):
            v = s.values[i]
            if v is None:
                continue
            tip = f.tip(s, spec.categories[i], v)
            if spec.stacked:
                last = all((t.values[i] or 0) == 0 for t in spec.series[si + 1 :])
                gap = 0 if stack == 0 else 2  # the surface gap between segments
                if y(stack) - gap - y(stack + v) > 0.5:
                    path = _column(x0, bar_w, y(stack) - gap, y(stack + v), radius=4 if last else 0)
                    f.body.append(_mark(path, SERIES[si], tip))
                stack += v
                continue
            bx = x0 + si * (bar_w + 2)
            f.body.append(_mark(_column(bx, bar_w, base, y(v)), SERIES[si], tip))
            if label:
                f.body.append(
                    _text(bx + bar_w / 2, y(v) - 5 if v >= 0 else y(v) + 13, fmt(v, f.compact), fill=INK, size=10)
                )
        if spec.stacked and label:
            f.body.append(_text(x0 + bar_w / 2, y(stack) - 5, fmt(stack, f.compact), fill=INK, size=10))


def _render_rows(f: _Frame) -> str:
    spec, body = f.spec, f.body
    k = 1 if spec.stacked else len(spec.series)
    row = max(22.0, k * 14 + 10)
    left = min(200.0, max(_width(c) for c in spec.categories) + 16)  # room for the longest label (it is cut past 200)
    bottom = f.plot_top + row * len(spec.categories)
    height = int(bottom + 24)
    plot_w = f.width - left - 48

    def x(v: float) -> float:
        return left + plot_w * (v - f.lo) / (f.hi - f.lo)

    if spec.unit:
        body.append(_text(left, f.plot_top - 18, spec.unit, anchor="start"))
    for t in f.ticks:
        body.append(f'<line x1="{x(t):.1f}" x2="{x(t):.1f}" y1="{f.plot_top:.1f}" y2="{bottom:.1f}" stroke="{GRID}"/>')
        body.append(_text(x(t), bottom + 16, fmt(t, f.compact)))
    base = x(0) if f.lo <= 0 <= f.hi else x(f.lo)
    body.append(f'<line x1="{base:.1f}" x2="{base:.1f}" y1="{f.plot_top:.1f}" y2="{bottom:.1f}" stroke="{AXIS}"/>')
    bar_h = min(14.0, (row - 8 - 2 * (k - 1)) / k)
    for i, cat in enumerate(spec.categories):
        y0 = f.plot_top + row * i + (row - (bar_h * k + 2 * (k - 1))) / 2
        body.append(_text(left - 8, f.plot_top + row * (i + 0.5) + 4, _fit(cat, left - 12), anchor="end", fill=INK))
        if spec.stacked:
            _stacked_row(f, i, y0, bar_h, x)
            continue
        for si, s in enumerate(spec.series):
            v = s.values[i]
            if v is None:
                continue
            top = y0 + si * (bar_h + 2)
            body.append(_mark(_row_bar(top, bar_h, base, x(v)), SERIES[si], f.tip(s, cat, v)))
            lx, anchor = (x(v) + 5, "start") if v >= 0 else (x(v) - 5, "end")
            body.append(_text(lx, top + bar_h / 2 + 3.5, fmt(v, f.compact), anchor=anchor, fill=INK, size=10))
    return _svg(f.width, height, body)


def _stacked_row(f: _Frame, i: int, top: float, h: float, x) -> None:
    """One horizontal bar of segments, a 2px surface gap between them, the total at the end."""
    stack, cat = 0.0, f.spec.categories[i]
    for si, s in enumerate(f.spec.series):
        v = s.values[i]
        if not v:
            continue
        last = all(not t.values[i] for t in f.spec.series[si + 1 :])
        gap = 0 if stack == 0 else 2
        if x(stack + v) - x(stack) - gap > 0.5:
            path = _row_bar(top, h, x(stack) + gap, x(stack + v), radius=4 if last else 0)
            f.body.append(_mark(path, SERIES[si], f.tip(s, cat, v)))
        stack += v
    f.body.append(_text(x(stack) + 5, top + h / 2 + 3.5, fmt(stack, f.compact), anchor="start", fill=INK, size=10))


def _svg(width: int, height: int, body: list[str]) -> str:
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" width="{width}" height="{height}" '
        f'font-family="{FONT}" role="img"><rect width="{width}" height="{height}" fill="{SURFACE}"/>'
        + "".join(body)
        + "</svg>"
    )
