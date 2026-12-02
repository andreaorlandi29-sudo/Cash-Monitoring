"""Server-side SVG charts for the web app (standard library only, no external
scripts, so nothing leaves the Mac mini).

Every chart is plain SVG plus a "Numeri" table underneath. Each month (or
category) has an invisible full-height hit area with a data-tip attribute; a
few lines of inline JS in the page show it as a tooltip on tap or hover.
Colours are CSS custom properties (--s1, --s2, ... defined in the page CSS for
light and dark), so the same SVG works in both modes.
"""
import html
import math
from typing import Callable, List, Optional, Sequence, Tuple

W = 400            # viewBox width; the SVG scales to the card width
FONT = 11
LEFT = 44          # room for y tick labels
RIGHT = 8
TOP = 10
BAR_MAX = 18       # never fill the band: leftover is air
RADIUS = 3

MESI_BREVI = ["gen", "feb", "mar", "apr", "mag", "giu", "lug", "ago", "set", "ott", "nov", "dic"]


def esc(v) -> str:
    return html.escape(str(v), quote=True)


def eur(value: float, decimals: int = 0) -> str:
    s = f"{abs(value):,.{decimals}f}".replace(",", "X").replace(".", ",").replace("X", ".")
    return ("−" if value < 0 else "") + s + " €"


def tick_label(value: float, axis_max: float = 0) -> str:
    """One format per axis: thousands as 'k' when the axis reaches 10.000."""
    if max(abs(axis_max), abs(value)) >= 10000:
        if value == 0:
            return "0"
        return f"{value / 1000:,.0f}k".replace(",", ".").replace("-", "−")
    return f"{value:,.0f}".replace(",", ".").replace("-", "−")


def nice_ticks(lo: float, hi: float, count: int = 4) -> List[float]:
    lo, hi = min(lo, 0.0), max(hi, 0.0)
    if hi == lo:
        hi = lo + 1
    raw = (hi - lo) / count
    mag = 10 ** math.floor(math.log10(raw))
    step = next(m * mag for m in (1, 2, 2.5, 5, 10) if m * mag >= raw)
    start = math.floor(lo / step) * step
    ticks, t = [], start
    while t <= hi + step * 0.001:
        ticks.append(round(t, 6))
        t += step
    if ticks[-1] < hi:
        ticks.append(ticks[-1] + step)
    return ticks


def month_axis(months: Sequence[str]) -> List[Tuple[str, Optional[str]]]:
    """('gen', '2026') under the first month of each year, otherwise (abbr, None)."""
    out, last_year = [], None
    for ym in months:
        y, m = ym[:4], int(ym[5:7])
        out.append((MESI_BREVI[m - 1], y if y != last_year else None))
        last_year = y
    return out


_counter = [0]


def _uid() -> str:
    _counter[0] += 1
    return f"h{_counter[0]}"


def _band(x: float, y: float, w: float, h: float, tip: str):
    """(underlay highlight drawn before the marks, invisible hit area drawn after)."""
    uid = _uid()
    return (f"<rect class='hl' id='{uid}' x='{x:.1f}' y='{y:.1f}' width='{w:.1f}' height='{h:.1f}'/>",
            f"<rect class='hit' x='{x:.1f}' y='{y:.1f}' width='{w:.1f}' height='{h:.1f}' data-hl='{uid}' data-tip='{esc(tip)}'/>")


def _bar(x: float, w: float, y_base: float, y_val: float) -> str:
    """Column with a rounded data end and a square baseline."""
    h = abs(y_val - y_base)
    if h < 0.5:
        return ""
    r = min(RADIUS, h, w / 2)
    if y_val < y_base:  # grows up
        return (f"M{x:.1f},{y_base:.1f}V{y_val + r:.1f}Q{x:.1f},{y_val:.1f} {x + r:.1f},{y_val:.1f}"
                f"H{x + w - r:.1f}Q{x + w:.1f},{y_val:.1f} {x + w:.1f},{y_val + r:.1f}V{y_base:.1f}Z")
    return (f"M{x:.1f},{y_base:.1f}V{y_val - r:.1f}Q{x:.1f},{y_val:.1f} {x + r:.1f},{y_val:.1f}"
            f"H{x + w - r:.1f}Q{x + w:.1f},{y_val:.1f} {x + w:.1f},{y_val - r:.1f}V{y_base:.1f}Z")


def _legend(series: Sequence[Tuple[str, str]]) -> str:
    if len(series) < 2:
        return ""
    items = "".join(f"<span><i style='background:var({color})'></i>{esc(name)}</span>" for name, color in series)
    return f"<div class='legend'>{items}</div>"


def _fc_note(faded, what: str) -> str:
    if faded and any(faded):
        return f"<div class='muted fcnote'>{what} = previsione</div>"
    return ""


def _table(header: Sequence[str], rows: Sequence[Sequence[str]]) -> str:
    head = "".join(f"<th{' class=num' if i else ''}>{esc(h)}</th>" for i, h in enumerate(header))
    body = "".join("<tr>" + "".join(f"<td{' class=num' if i else ''}>{esc(c)}</td>" for i, c in enumerate(r)) + "</tr>"
                   for r in rows)
    return f"<details><summary>Numeri</summary><table><tr>{head}</tr>{body}</table></details>"


def _frame(title: str, subtitle: str, legend: str, svg: str, table: str) -> str:
    sub = f"<div class='muted'>{esc(subtitle)}</div>" if subtitle else ""
    return f"<section class='card chart'><h2>{esc(title)}</h2>{sub}{legend}{svg}{table}</section>"


def _month_head(ym: str, labels, i, faded) -> str:
    return f"{labels[i][0]} {ym[:4]}" + (" · previsione" if faded and faded[i] else "")


def columns(title: str, months: Sequence[str], series: Sequence[Tuple[str, Sequence[float], str]],
            subtitle: str = "", color_for: Optional[Callable[[float], str]] = None, extra_tip=None,
            faded: Optional[Sequence[bool]] = None) -> str:
    """Grouped columns per month. series = [(name, values, css var)]. With
    color_for, a single series is coloured by value (e.g. sign)."""
    h_plot = 170
    bottom = TOP + h_plot
    height = bottom + 30
    all_vals = [v for _, vals, _ in series for v in vals] or [0]
    ticks = nice_ticks(min(all_vals), max(all_vals))
    lo, hi = ticks[0], ticks[-1]

    def y(v):
        return TOP + (hi - v) / (hi - lo) * h_plot

    plot_w = W - LEFT - RIGHT
    n = max(len(months), 1)
    band = plot_w / n
    k = len(series)
    gap = 2
    bw = min(BAR_MAX, (band * 0.7 - gap * (k - 1)) / k)
    parts = [f"<svg viewBox='0 0 {W} {height}' role='img' aria-label='{esc(title)}'>"]
    for t in ticks:
        cls = "base" if t == 0 else "grid"
        parts.append(f"<line class='{cls}' x1='{LEFT}' x2='{W - RIGHT}' y1='{y(t):.1f}' y2='{y(t):.1f}'/>")
        parts.append(f"<text class='tick' x='{LEFT - 6}' y='{y(t) + 4:.1f}' text-anchor='end'>{tick_label(t, max(abs(lo), abs(hi)))}</text>")
    labels = month_axis(months)
    step = max(1, math.ceil(n / 12))
    under, hits, grid = [], [], parts
    parts = []
    for i, ym in enumerate(months):
        x0 = LEFT + i * band
        group_w = k * bw + (k - 1) * gap
        xs = x0 + (band - group_w) / 2
        for j, (name, vals, color) in enumerate(series):
            v = vals[i]
            fill = color_for(v) if color_for else color
            d = _bar(xs + j * (bw + gap), bw, y(0), y(v))
            if d:
                cls = " class='fc'" if faded and faded[i] else ""
                parts.append(f"<path{cls} d='{d}' style='fill:var({fill})'/>")
        abbr, year = labels[i]
        if i % step == 0 or year:
            parts.append(f"<text class='tick' x='{x0 + band / 2:.1f}' y='{bottom + 14}' text-anchor='middle'>{abbr}</text>")
        if year:
            parts.append(f"<text class='tick' x='{x0 + band / 2:.1f}' y='{bottom + 27}' text-anchor='middle'>{year}</text>")
        tip = _month_head(ym, labels, i, faded) + "".join(f"|{name}: {eur(vals[i])}" for name, vals, _ in series)
        if extra_tip:
            tip += "|" + extra_tip(i)
        u, h = _band(x0, TOP, band, h_plot, tip)
        under.append(u)
        hits.append(h)
    parts = grid + under + parts + hits + ["</svg>"]
    legend = _legend([(name, color) for name, _, color in series]) + _fc_note(faded, "barre chiare")
    rows = [[_month_head(ym, labels, i, faded)] + [eur(vals[i], 2) for _, vals, _ in series] for i, ym in enumerate(months)]
    return _frame(title, subtitle, legend, "".join(parts), _table(["Mese"] + [s[0] for s in series], rows))


def lines(title: str, months: Sequence[str], series: Sequence[Tuple[str, Sequence[Optional[float]], str]],
          subtitle: str = "", faded: Optional[Sequence[bool]] = None) -> str:
    """Line per series; None = no value that month. Forecast months (faded)
    continue the line dashed from the last actual point."""
    h_plot = 170
    bottom = TOP + h_plot
    height = bottom + 30
    all_vals = [v for _, vals, _ in series for v in vals if v is not None] or [0]
    ticks = nice_ticks(min(all_vals), max(all_vals))
    lo, hi = ticks[0], ticks[-1]
    fc = list(faded) if faded else [False] * len(months)

    def y(v):
        return TOP + (hi - v) / (hi - lo) * h_plot

    plot_w = W - LEFT - RIGHT
    n = max(len(months), 1)
    band = plot_w / n

    def x(i):
        return LEFT + band * (i + 0.5)

    grid = [f"<svg viewBox='0 0 {W} {height}' role='img' aria-label='{esc(title)}'>"]
    for t in ticks:
        cls = "base" if t == 0 else "grid"
        grid.append(f"<line class='{cls}' x1='{LEFT}' x2='{W - RIGHT}' y1='{y(t):.1f}' y2='{y(t):.1f}'/>")
        grid.append(f"<text class='tick' x='{LEFT - 6}' y='{y(t) + 4:.1f}' text-anchor='end'>{tick_label(t, max(abs(lo), abs(hi)))}</text>")
    parts, under, hits = [], [], []
    for name, vals, color in series:
        actual = [i for i, v in enumerate(vals) if v is not None and not fc[i]]
        future = [i for i, v in enumerate(vals) if v is not None and fc[i]]
        if future and actual and actual[-1] < future[0]:
            future = [actual[-1]] + future
        for idx, cls in ((actual, "line"), (future, "line fc")):
            if len(idx) > 1:
                pts = " ".join(f"{x(i):.1f},{y(vals[i]):.1f}" for i in idx)
                parts.append(f"<polyline class='{cls}' points='{pts}' style='stroke:var({color})'/>")
        known = [i for i, v in enumerate(vals) if v is not None]
        if known:
            i = known[-1]
            parts.append(f"<circle class='dot' cx='{x(i):.1f}' cy='{y(vals[i]):.1f}' r='4' style='fill:var({color})'/>")
    labels = month_axis(months)
    step = max(1, math.ceil(n / 12))
    for i, ym in enumerate(months):
        abbr, year = labels[i]
        if i % step == 0 or year:
            parts.append(f"<text class='tick' x='{x(i):.1f}' y='{bottom + 14}' text-anchor='middle'>{abbr}</text>")
        if year:
            parts.append(f"<text class='tick' x='{x(i):.1f}' y='{bottom + 27}' text-anchor='middle'>{year}</text>")
        tip = _month_head(ym, labels, i, fc) + "".join(
            f"|{name}: {eur(vals[i])}" for name, vals, _ in series if vals[i] is not None)
        u, h = _band(LEFT + i * band, TOP, band, h_plot, tip)
        under.append(u)
        hits.append(h)
    svg = "".join(grid + under + parts + hits + ["</svg>"])
    rows = [[_month_head(ym, labels, i, fc)] + [eur(vals[i], 2) if vals[i] is not None else "—" for _, vals, _ in series]
            for i, ym in enumerate(months)]
    legend = _legend([(n_, c) for n_, _, c in series]) + _fc_note(fc, "linea tratteggiata")
    return _frame(title, subtitle, legend, svg, _table(["Mese"] + [s[0] for s in series], rows))


def hbars(title: str, items: Sequence[Tuple[str, float]], color: str = "--s1", subtitle: str = "",
          tips: Optional[Sequence[str]] = None) -> str:
    """Horizontal bars, largest first, value at the tip."""
    row_h, bar_h = 26, 14
    label_w = 150
    value_w = 64
    height = TOP + row_h * len(items) + 4
    top_v = max((v for _, v in items), default=1) or 1
    plot_w = W - label_w - value_w - RIGHT
    head = [f"<svg viewBox='0 0 {W} {height}' role='img' aria-label='{esc(title)}'>"]
    parts, under, hits = [], [], []
    for i, (name, v) in enumerate(items):
        yy = TOP + i * row_h
        w = max(0.0, v / top_v * plot_w)
        label = name if len(name) <= 24 else name[:23] + "…"
        parts.append(f"<text class='lab' x='{label_w - 8}' y='{yy + bar_h - 3}' text-anchor='end'>{esc(label)}</text>")
        if w >= 1:
            r = min(RADIUS, w / 2)
            x0 = label_w
            d = (f"M{x0},{yy}H{x0 + w - r:.1f}Q{x0 + w:.1f},{yy} {x0 + w:.1f},{yy + r}V{yy + bar_h - r}"
                 f"Q{x0 + w:.1f},{yy + bar_h} {x0 + w - r:.1f},{yy + bar_h}H{x0}Z")
            parts.append(f"<path d='{d}' style='fill:var({color})'/>")
        parts.append(f"<text class='val' x='{label_w + w + 6:.1f}' y='{yy + bar_h - 3}'>{eur(v)}</text>")
        tip = tips[i] if tips else f"{name}|{eur(v, 2)}"
        u, h = _band(0, yy - 6, W, row_h, tip)
        under.append(u)
        hits.append(h)
    parts.append(f"<line class='base' x1='{label_w}' x2='{label_w}' y1='{TOP - 4}' y2='{height - 4}'/>")
    parts = head + under + parts + hits + ["</svg>"]
    return _frame(title, subtitle, "", "".join(parts),
                  _table(["Categoria", "Importo"], [[n, eur(v, 2)] for n, v in items]))


CHART_CSS = """
.chart{margin-top:12px}.chart h2{margin:0 0 2px;font-size:16px}
.chart svg{display:block;width:100%;height:auto;margin-top:8px;overflow:visible}
.chart .grid{stroke:var(--grid);stroke-width:1}.chart .base{stroke:var(--axis);stroke-width:1}
.chart .tick{font-size:11px;fill:var(--muted)}.chart .lab{font-size:11px;fill:var(--fg)}
.chart .val{font-size:11px;fill:var(--fg);font-variant-numeric:tabular-nums}
.chart .line{fill:none;stroke-width:2;stroke-linejoin:round;stroke-linecap:round}.chart .line.fc{stroke-dasharray:5 4}
.chart path.fc{fill-opacity:.4}.fcnote{font-size:12px;margin-top:2px}
.chart .dot{stroke:var(--card);stroke-width:2}
.chart .hit{fill:transparent;cursor:pointer}.chart .hl{fill:transparent}.chart .hl.on{fill:var(--grid)}
.chart details{margin-top:6px}.chart summary{color:var(--muted);font-size:13px;cursor:pointer}
.legend{display:flex;flex-wrap:wrap;gap:4px 14px;margin-top:6px;font-size:13px;color:var(--muted)}
.legend i{display:inline-block;width:10px;height:10px;border-radius:3px;margin-right:6px;vertical-align:-1px}
#tip{position:fixed;z-index:9;pointer-events:none;background:var(--card);color:var(--fg);border:1px solid var(--line);
border-radius:10px;padding:8px 10px;font-size:13px;line-height:1.4;box-shadow:0 4px 16px rgba(0,0,0,.15);display:none;max-width:240px}
#tip b{display:block;margin-bottom:2px}
.filters{display:grid;grid-template-columns:1fr 1fr;gap:8px}.filters label{margin:0 0 2px}
.presets{display:flex;gap:6px;flex-wrap:wrap;margin-top:10px}
.presets a{padding:6px 12px;border:1px solid var(--line);border-radius:999px;color:var(--fg);text-decoration:none;font-size:14px;background:var(--card)}
.presets.years{margin-top:6px}.presets a.on{background:var(--accent);color:#fff;border-color:var(--accent)}
"""

# Tap/hover tooltip. Plain text only (textContent), so values can never inject markup.
CHART_JS = """
(function(){var tip=document.getElementById('tip'),cur=null;
function hl(el,on){var u=el&&document.getElementById(el.getAttribute('data-hl'));if(u)u.classList.toggle('on',on)}
function hide(){tip.style.display='none';if(cur){hl(cur,false);cur=null}}
function show(el,x,y){if(cur&&cur!==el)hl(cur,false);cur=el;hl(el,true);
var p=el.getAttribute('data-tip').split('|');tip.textContent='';var b=document.createElement('b');b.textContent=p[0];tip.appendChild(b);
for(var i=1;i<p.length;i++){var d=document.createElement('div');d.textContent=p[i];tip.appendChild(d)}
tip.style.display='block';var w=tip.offsetWidth,h=tip.offsetHeight;
tip.style.left=Math.max(8,Math.min(x-w/2,innerWidth-w-8))+'px';tip.style.top=Math.max(8,y-h-14)+'px'}
document.addEventListener('pointermove',function(e){if(e.pointerType!=='mouse')return;var el=e.target.closest&&e.target.closest('[data-tip]');el?show(el,e.clientX,e.clientY):hide()});
document.addEventListener('click',function(e){var el=e.target.closest&&e.target.closest('[data-tip]');el?show(el,e.clientX,e.clientY):hide()});
addEventListener('scroll',hide,{passive:true})})();
"""
