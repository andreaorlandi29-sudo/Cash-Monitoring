"""Private web app for Cash Monitoring (iPhone home-screen app).

Runs on the Mac mini next to the Telegram bot and shares its SQLite database.
It listens on 127.0.0.1 only and is published to Andrea's devices with
`tailscale serve`, which adds the Tailscale-User-Login header: every request
without the expected login is refused, so nothing is reachable from the
internet or from other people on the local network.

Standard library only (Python 3.9+), so it needs nothing beyond the bot's venv.

Pages:
  /            monthly report + forecast, read from data/report/*.csv
               (written each month by the scheduled report task)
  /nuova       add a spending/income entry or a future projection
  /voci        recent manual entries and pending projections, with delete
  /grafici     monthly P&L and cash charts for a chosen period (dal/al),
               spending by category, one category month by month
"""
import csv
import html
import os
import re
import sqlite3
import urllib.parse
from datetime import date
from pathlib import Path
from wsgiref.simple_server import WSGIRequestHandler, make_server

from cashmon import db
from cashmon.web import charts
from cashmon.categorizer import CATEGORIES, TRANSFER_CATEGORIES, categorize
from cashmon.config import BASE_DIR, DB_PATH
from cashmon.ledger import (
    add_projection,
    add_transaction,
    delete_projection,
    delete_transaction,
    get_account_id,
    list_projections,
)
from cashmon.seed import DEFAULT_ACCOUNT_NAME

HOST = os.environ.get("WEBAPP_HOST", "127.0.0.1")
PORT = int(os.environ.get("WEBAPP_PORT", "8787"))
ALLOWED_LOGIN = os.environ.get("WEBAPP_ALLOWED_LOGIN", "").strip().lower()
# Only for testing on the Mac itself (http://127.0.0.1:8787): skips the Tailscale check.
ALLOW_LOCAL = os.environ.get("WEBAPP_ALLOW_LOCAL") == "1"
REPORT_DIR = Path(os.environ.get("WEBAPP_REPORT_DIR", str(BASE_DIR / "data" / "report")))
STATIC_DIR = Path(__file__).resolve().parent / "static"

MESI = ["gennaio", "febbraio", "marzo", "aprile", "maggio", "giugno", "luglio",
        "agosto", "settembre", "ottobre", "novembre", "dicembre"]
ENTRY_CATEGORIES = [c for c in CATEGORIES if c not in TRANSFER_CATEGORIES]


# ---------------------------------------------------------------- formatting
def esc(value) -> str:
    return html.escape(str(value), quote=True)


def eur(value, decimals: int = 0) -> str:
    v = float(value)
    s = f"{abs(v):,.{decimals}f}".replace(",", "X").replace(".", ",").replace("X", ".")
    return ("−" if v < 0 else "") + s + " €"


def signed(value, decimals: int = 0) -> str:
    v = float(value)
    return ("+" if v > 0 else "") + eur(v, decimals)


def month_label(ym: str) -> str:
    y, m = ym.split("-")
    return f"{MESI[int(m) - 1]} {y}"


def parse_amount(text: str) -> int:
    """'12,50' / '12.50' / '1.234,56' -> cents (positive)."""
    t = text.strip().replace("€", "").replace(" ", "")
    if "," in t:
        t = t.replace(".", "").replace(",", ".")
    elif re.fullmatch(r"\d{1,3}(\.\d{3})+", t):  # "1.000" is one thousand in Italian
        t = t.replace(".", "")
    cents = round(float(t) * 100)
    if cents <= 0:
        raise ValueError("importo non valido")
    return cents


def read_csv(name: str):
    path = REPORT_DIR / f"{name}.csv"
    if not path.exists():
        return []
    with path.open(newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


# ---------------------------------------------------------------- layout
CSS = """
:root{--bg:#f6f5f2;--fg:#1d1d1b;--muted:#6b6a66;--card:#fff;--line:#e6e3dc;--ok:#2e7d4f;--bad:#b3392f;--accent:#2f5d8a;
--s1:#257de0;--s2:#f47230;--s3:#00b894;--neg:#ec4647;--grid:#e7e7e7;--axis:#c2c2c2}
@media (prefers-color-scheme:dark){:root{--bg:#161615;--fg:#eceae4;--muted:#a3a19a;--card:#21211f;--line:#34332f;--ok:#6cc08b;--bad:#e2766c;--accent:#7fb0e0;
--s1:#338ced;--s2:#e76624;--s3:#00a888;--neg:#eb6263;--grid:#303030;--axis:#474747}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);font:16px/1.45 -apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;
padding:env(safe-area-inset-top) 0 calc(72px + env(safe-area-inset-bottom))}
main{max-width:720px;margin:0 auto;padding:16px}
h1{font-size:22px;margin:8px 0 4px}h2{font-size:17px;margin:24px 0 8px}
.muted{color:var(--muted);font-size:14px}.ok{color:var(--ok)}.bad{color:var(--bad)}
.grid{display:grid;grid-template-columns:1fr 1fr;gap:10px}
.card{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:12px 14px}
.big{font-size:22px;font-variant-numeric:tabular-nums;font-weight:600}
table{width:100%;border-collapse:collapse;font-variant-numeric:tabular-nums;font-size:15px}
td,th{padding:7px 4px;border-bottom:1px solid var(--line);text-align:left;vertical-align:top}th{color:var(--muted);font-weight:500;font-size:13px}
.num{text-align:right;white-space:nowrap}
select,input,button{font:inherit;width:100%;padding:11px 12px;border-radius:10px;border:1px solid var(--line);background:var(--card);color:var(--fg)}
label{display:block;margin:12px 0 4px;font-size:14px;color:var(--muted)}
button{background:var(--accent);color:#fff;border:0;font-weight:600;margin-top:16px}
button.small{width:auto;padding:4px 10px;margin:0;font-size:13px;background:transparent;color:var(--bad);border:1px solid var(--line)}
.seg{display:flex;gap:8px}.seg label{flex:1;margin:0}.seg input{display:none}
.seg span{display:block;text-align:center;padding:10px;border:1px solid var(--line);border-radius:10px;background:var(--card);color:var(--fg)}
.seg input:checked+span{background:var(--accent);color:#fff;border-color:var(--accent)}
.check{display:flex;gap:8px;align-items:center;margin-top:12px;color:var(--fg)}.check input{width:auto}
.flash{background:var(--card);border-left:4px solid var(--ok);padding:10px 12px;border-radius:8px;margin:8px 0}
nav{position:fixed;left:0;right:0;bottom:0;display:flex;background:var(--card);border-top:1px solid var(--line);padding-bottom:env(safe-area-inset-bottom)}
nav a{flex:1;text-align:center;padding:12px 0;color:var(--muted);text-decoration:none;font-size:14px}nav a.on{color:var(--accent);font-weight:600}
"""


def page(title: str, body: str, active: str, with_charts: bool = False) -> str:
    script = f"<div id='tip'></div><script>{charts.CHART_JS}</script>" if with_charts else ""
    def link(href, label, key):
        return f'<a href="{href}" class="{"on" if key == active else ""}">{label}</a>'
    return f"""<!doctype html><html lang="it"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="apple-mobile-web-app-capable" content="yes"><meta name="mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-title" content="Cash Monitoring"><meta name="apple-mobile-web-app-status-bar-style" content="default">
<link rel="manifest" href="/manifest.webmanifest"><link rel="apple-touch-icon" href="/apple-touch-icon.png">
<title>{esc(title)}</title><style>{CSS}{charts.CHART_CSS}</style></head><body><main>{body}</main>
<nav>{link("/", "Report", "report")}{link("/grafici", "Grafici", "grafici")}{link("/nuova", "Nuova voce", "nuova")}{link("/voci", "Voci", "voci")}</nav>
{script}</body></html>"""


# ---------------------------------------------------------------- pages
def report_page(query) -> str:
    riepilogo = read_csv("riepilogo")
    if not riepilogo:
        return page("Report", "<h1>Report</h1><p class='muted'>I dati del report non sono ancora arrivati: "
                    "li scrive l'aggiornamento mensile in data/report.</p>", "report")
    months = [r["mese"] for r in riepilogo]
    sel = query.get("mese", [months[-1]])[0]
    if sel not in months:
        sel = months[-1]
    cur = next(r for r in riepilogo if r["mese"] == sel)
    idx = months.index(sel)
    prev = riepilogo[idx - 1] if idx > 0 else None

    def delta(field, good_if_up=True):
        if not prev:
            return ""
        d = float(cur[field]) - float(prev[field])
        good = d >= 0 if good_if_up else d <= 0
        return f"<div class='muted'><span class='{'ok' if good else 'bad'}'>{signed(d)}</span> vs {MESI[int(prev['mese'][5:]) - 1]}</div>"

    res = float(cur["risultato"])
    options = "".join(f"<option value='{esc(m)}' {'selected' if m == sel else ''}>{esc(month_label(m))}</option>"
                      for m in reversed(months))
    body = [f"""<h1>Report di {esc(month_label(sel))}</h1>
<form method="get"><select name="mese" onchange="this.form.submit()">{options}</select></form>
<div class="grid" style="margin-top:12px">
<div class="card"><div class="muted">Entrate</div><div class="big">{eur(cur['entrate'])}</div>{delta('entrate')}</div>
<div class="card"><div class="muted">Spese (competenza)</div><div class="big">{eur(cur['uscite'])}</div>{delta('uscite', False)}</div>
<div class="card"><div class="muted">Risultato</div><div class="big {'ok' if res >= 0 else 'bad'}">{signed(res)}</div></div>
<div class="card"><div class="muted">Liquidità netta</div><div class="big">{eur(cur['liquidita_netta'])}</div>{delta('liquidita_netta')}</div>
</div>"""]

    ce = [r for r in read_csv("conto_economico") if r["mese"] == sel and float(r["importo"]) != 0]
    if ce:
        rows = []
        for section, title in (("Entrate", "Entrate"), ("Uscite", "Spese")):
            items = sorted((r for r in ce if r["sezione"] == section), key=lambda r: -float(r["importo"]))
            if items:
                rows.append(f"<tr><th colspan='2'>{title}</th></tr>")
                rows += [f"<tr><td>{esc(r['categoria'])}</td><td class='num'>{eur(r['importo'], 2)}</td></tr>" for r in items]
        body.append("<h2>Conto economico</h2><table>" + "".join(rows) + "</table>")

    cassa = [r for r in read_csv("cassa") if r["mese"] == sel and r["conto"] == "Conto corrente" and float(r["importo"]) != 0]
    if cassa:
        ok = abs(float(cur["cc_quadratura"])) < 0.005
        body.append("<h2>Conto corrente</h2><table>"
                    + f"<tr><td>Saldo iniziale</td><td class='num'>{eur(cur['cc_iniziale'], 2)}</td></tr>"
                    + "".join(f"<tr><td>{esc(r['voce'])}</td><td class='num'>{signed(r['importo'], 2)}</td></tr>" for r in cassa)
                    + f"<tr><td><b>Saldo finale</b></td><td class='num'><b>{eur(cur['cc_finale'], 2)}</b></td></tr></table>"
                    + f"<p class='{'ok' if ok else 'bad'}'>{'✓ quadra con l’estratto conto' if ok else '✗ non quadra con l’estratto conto'}</p>")

    prev_rows = read_csv("previsione")
    if prev_rows:
        ends = {r["mese"]: r for r in prev_rows}
        summary = []
        for ym in ("2026-12", "2027-12"):
            if ym in ends:
                summary.append(f"<div class='card'><div class='muted'>Fine {esc(month_label(ym))}</div><div class='big'>{eur(ends[ym]['liquidita_netta_prevista'])}</div></div>")
        body.append("<h2>Previsione liquidità netta</h2><div class='grid'>" + "".join(summary) + "</div>"
                    + "<table style='margin-top:10px'><tr><th>Mese</th><th class='num'>Entrate</th><th class='num'>Spese</th><th class='num'>Liquidità</th></tr>"
                    + "".join(f"<tr><td>{esc(month_label(r['mese']))}</td><td class='num'>{eur(r['entrate'])}</td>"
                              f"<td class='num'>{eur(r['spese_competenza'])}</td><td class='num'>{eur(r['liquidita_netta_prevista'])}</td></tr>"
                              for r in prev_rows)
                    + "</table><p class='muted'>Voci fisse più 900 € al mese di spese variabili. Le previsioni straordinarie che inserisci qui o nel bot non sono ancora incluse in questa tabella.</p>")
    return page("Report", "".join(body), "report")


def _period(months, query):
    """Returns (dal, al, preset) from the query, defaulting to the last 12 months."""
    presets = {"3": 3, "6": 6, "12": 12}
    preset = query.get("p", [""])[0]
    last = months[-1]
    if preset in presets:
        return months[max(0, len(months) - presets[preset])], last, preset
    if preset == "anno":
        return next(m for m in months if m[:4] == last[:4]), last, preset
    if preset == "tutto":
        return months[0], last, preset
    dal = query.get("dal", [""])[0]
    al = query.get("al", [""])[0]
    if dal in months and al in months:
        if dal > al:
            dal, al = al, dal
        return dal, al, ""
    return months[max(0, len(months) - 12)], last, "12"


def charts_page(query) -> str:
    riepilogo = read_csv("riepilogo")
    if not riepilogo:
        return page("Grafici", "<h1>Grafici</h1><p class='muted'>I dati del report non sono ancora arrivati.</p>", "grafici")
    months = [r["mese"] for r in riepilogo]
    dal, al, preset = _period(months, query)
    sel = [r for r in riepilogo if dal <= r["mese"] <= al]
    ms = [r["mese"] for r in sel]
    ce = [r for r in read_csv("conto_economico") if dal <= r["mese"] <= al]
    spend_cats = sorted({r["categoria"] for r in read_csv("conto_economico") if r["sezione"] == "Uscite"})
    cat = query.get("cat", [""])[0]
    if cat not in spend_cats:
        cat = ""

    def opts(selected):
        return "".join(f"<option value='{esc(m)}' {'selected' if m == selected else ''}>{esc(month_label(m))}</option>"
                       for m in months)
    cat_opts = "<option value=''>— nessuna —</option>" + "".join(
        f"<option {'selected' if c == cat else ''}>{esc(c)}</option>" for c in spend_cats)
    cat_q = f"&cat={urllib.parse.quote(cat)}" if cat else ""
    preset_links = "".join(
        f"<a href='/grafici?p={k}{cat_q}' class='{'on' if preset == k else ''}'>{lbl}</a>"
        for k, lbl in (("3", "3 mesi"), ("6", "6 mesi"), ("12", "12 mesi"), ("anno", f"Anno {months[-1][:4]}"), ("tutto", "Tutto")))
    title = month_label(dal) if dal == al else f"{month_label(dal)} – {month_label(al)}"
    body = [f"""<h1>Grafici</h1><div class='muted'>{esc(title)}</div>
<form method="get" action="/grafici" style="margin-top:10px">
<div class="filters"><div><label for="dal">Dal</label><select id="dal" name="dal" onchange="this.form.submit()">{opts(dal)}</select></div>
<div><label for="al">Al</label><select id="al" name="al" onchange="this.form.submit()">{opts(al)}</select></div></div>
<label for="cat">Una categoria mese per mese</label><select id="cat" name="cat" onchange="this.form.submit()">{cat_opts}</select>
</form><div class="presets">{preset_links}</div>"""]

    entrate = [float(r["entrate"]) for r in sel]
    uscite = [float(r["uscite"]) for r in sel]
    risultato = [float(r["risultato"]) for r in sel]
    idx = months.index(dal)
    start_liq = float(riepilogo[idx - 1]["liquidita_netta"]) if idx > 0 else None
    end_liq = float(sel[-1]["liquidita_netta"])
    var_liq = (f"<div class='muted'><span class='{'ok' if end_liq >= start_liq else 'bad'}'>{signed(end_liq - start_liq)}</span> "
               f"nel periodo</div>") if start_liq is not None else ""
    tot_res = sum(risultato)
    body.append(f"""<div class="grid" style="margin-top:12px">
<div class="card"><div class="muted">Entrate</div><div class="big">{eur(sum(entrate))}</div></div>
<div class="card"><div class="muted">Spese (competenza)</div><div class="big">{eur(sum(uscite))}</div></div>
<div class="card"><div class="muted">Risultato</div><div class="big {'ok' if tot_res >= 0 else 'bad'}">{signed(tot_res)}</div></div>
<div class="card"><div class="muted">Liquidità netta a fine periodo</div><div class="big">{eur(end_liq)}</div>{var_liq}</div></div>""")

    body.append(charts.columns(
        "Conto economico mese per mese", ms,
        [("Entrate", entrate, "--s1"), ("Spese", uscite, "--s2")],
        subtitle="Per competenza: una spesa con carta conta nel mese dell'acquisto.",
        extra_tip=lambda i: f"Risultato: {signed(risultato[i])}"))
    body.append(charts.columns(
        "Risultato del mese", ms, [("Risultato", risultato, "--s1")],
        subtitle="Entrate meno spese. In rosso i mesi in perdita.",
        color_for=lambda v: "--s1" if v >= 0 else "--neg"))

    totals = {}
    for r in ce:
        if r["sezione"] == "Uscite":
            totals[r["categoria"]] = totals.get(r["categoria"], 0.0) + float(r["importo"])
    ranked = sorted(((c, v) for c, v in totals.items() if v > 0.5), key=lambda x: -x[1])
    if ranked:
        top, rest = ranked[:10], ranked[10:]
        if rest:
            top.append((f"Altre ({len(rest)})", sum(v for _, v in rest)))
        n = len(ms)
        tips = [f"{c}|{eur(v, 2)} nel periodo|{eur(v / n)} al mese in media" for c, v in top]
        body.append(charts.hbars("Spese per categoria", top, subtitle=f"Totale del periodo, {n} mes{'e' if n == 1 else 'i'}.", tips=tips))

    if cat:
        by = {m: 0.0 for m in ms}
        for r in ce:
            if r["categoria"] == cat and r["sezione"] == "Uscite":
                by[r["mese"]] += float(r["importo"])
        vals = [by[m] for m in ms]
        avg = sum(vals) / len(vals) if vals else 0
        body.append(charts.columns(cat, ms, [(cat, vals, "--s1")], subtitle=f"Media {eur(avg)} al mese nel periodo."))

    body.append(charts.lines(
        "Saldi a fine mese", ms,
        [("Conto corrente", [float(r["cc_finale"]) for r in sel], "--s1"),
         ("Deposito", [float(r["dep_finale"]) for r in sel], "--s2"),
         ("Liquidità netta", [float(r["liquidita_netta"]) for r in sel], "--s3")],
        subtitle="Liquidità netta = conti + Satispay + Krak − carta Nexi e rate ancora da pagare."))

    cash_in = {m: 0.0 for m in ms}
    cash_out = {m: 0.0 for m in ms}
    for r in read_csv("cassa"):
        if r["conto"] != "Conto corrente" or r["mese"] not in cash_in or "Deposito" in r["voce"]:
            continue
        v = float(r["importo"])
        if v >= 0:
            cash_in[r["mese"]] += v
        else:
            cash_out[r["mese"]] -= v
    if any(cash_in.values()) or any(cash_out.values()):
        body.append(charts.columns(
            "Cassa del conto corrente", ms,
            [("Entrate di cassa", [cash_in[m] for m in ms], "--s1"), ("Uscite di cassa", [cash_out[m] for m in ms], "--s2")],
            subtitle="Quando i soldi entrano ed escono davvero dal conto (carta Nexi a 60 giorni, ricariche). "
                     "Esclusi i giri col conto deposito.",
            extra_tip=lambda i: f"Netto: {signed(cash_in[ms[i]] - cash_out[ms[i]])}"))
    return page("Grafici", "".join(body), "grafici", with_charts=True)


def form_page(conn, flash: str = "", error: str = "") -> str:
    cats = "<option value=''>Automatica</option>" + "".join(f"<option>{esc(c)}</option>" for c in ENTRY_CATEGORIES)
    today = date.today().isoformat()
    msg = (f"<div class='flash'>{esc(flash)}</div>" if flash else "") + (f"<div class='flash' style='border-color:var(--bad)'>{esc(error)}</div>" if error else "")
    body = f"""<h1>Nuova voce</h1>{msg}
<form method="post" action="/nuova">
<div class="seg"><label><input type="radio" name="tipo" value="spesa" checked><span>Spesa</span></label>
<label><input type="radio" name="tipo" value="entrata"><span>Entrata</span></label></div>
<label for="importo">Importo (€)</label><input id="importo" name="importo" inputmode="decimal" placeholder="12,50" required>
<label for="descrizione">Descrizione</label><input id="descrizione" name="descrizione" placeholder="Esselunga" required maxlength="120">
<label for="data">Data</label><input id="data" name="data" type="date" value="{today}" required>
<p class="muted">Con una data futura diventa una previsione (spesa o entrata straordinaria attesa).</p>
<label for="categoria">Categoria</label><select id="categoria" name="categoria">{cats}</select>
<label class="check"><input type="checkbox" name="satispay" value="1"> Pagata con Satispay</label>
<button type="submit">Salva</button></form>"""
    return page("Nuova voce", body, "nuova")


def save_entry(conn, account_id: int, form) -> str:
    tipo = form.get("tipo", ["spesa"])[0]
    cents = parse_amount(form.get("importo", [""])[0])
    if tipo == "spesa":
        cents = -cents
    description = form.get("descrizione", [""])[0].strip()[:120]
    if not description:
        raise ValueError("manca la descrizione")
    when = date.fromisoformat(form.get("data", [""])[0]).isoformat()
    category = form.get("categoria", [""])[0] or None
    if category and category not in ENTRY_CATEGORIES:
        raise ValueError("categoria non valida")
    category = category or categorize(conn, description)
    if when > date.today().isoformat():
        add_projection(conn, when, cents, description, category)
        return f"Previsione salvata: {eur(cents / 100, 2)} il {when} – {description}"
    satispay = form.get("satispay", [""])[0] == "1"
    # Same sources the Telegram bot uses for manual entries, so statement
    # reconciliation treats entries from the app and from the bot identically.
    add_transaction(conn, date=when, amount_cents=cents, description=description,
                    source="satispay" if satispay else "telegram", account_id=account_id,
                    category=category, status="confirmed",
                    counts_toward_balance=0 if satispay else 1, dedupe=False)
    return f"Registrato: {eur(cents / 100, 2)} – {description}" + (f" [{category}]" if category else " (categoria da assegnare)")


def entries_page(conn, flash: str = "") -> str:
    rows = conn.execute(
        """SELECT id, date, amount_cents, description, category, source FROM transactions
           WHERE source IN ('telegram','satispay') AND superseded_by_id IS NULL
           ORDER BY date DESC, id DESC LIMIT 40""").fetchall()
    projs = list_projections(conn)
    msg = f"<div class='flash'>{esc(flash)}</div>" if flash else ""

    def del_button(kind, rid):
        return (f"<form method='post' action='/{kind}/{rid}/elimina' onsubmit=\"return confirm('Eliminare questa voce?')\">"
                f"<button class='small' type='submit'>Elimina</button></form>")
    t_rows = "".join(
        f"<tr><td>{esc(r['date'][8:])}/{esc(r['date'][5:7])}</td><td>{esc(r['description'])}"
        f"<div class='muted'>{esc(r['category'] or 'da categorizzare')}{' · Satispay' if r['source'] == 'satispay' else ''}</div></td>"
        f"<td class='num {'ok' if r['amount_cents'] > 0 else ''}'>{eur(r['amount_cents'] / 100, 2)}</td><td>{del_button('movimento', r['id'])}</td></tr>"
        for r in rows) or "<tr><td colspan='4' class='muted'>Nessuna voce inserita a mano.</td></tr>"
    p_rows = "".join(
        f"<tr><td>{esc(p['date'])}</td><td>{esc(p['description'])}</td><td class='num'>{eur(p['amount_cents'] / 100, 2)}</td>"
        f"<td>{del_button('previsione', p['id'])}</td></tr>"
        for p in projs) or "<tr><td colspan='4' class='muted'>Nessuna previsione in sospeso.</td></tr>"
    body = (f"<h1>Voci</h1>{msg}<h2>Previsioni straordinarie</h2><table>{p_rows}</table>"
            f"<h2>Movimenti inseriti a mano</h2><p class='muted'>Dall'app e dal bot. Quando arriva l'estratto conto vengono confermati e non si possono più eliminare da qui.</p>"
            f"<table>{t_rows}</table>")
    return page("Voci", body, "voci")


# ---------------------------------------------------------------- WSGI
def _authorized(environ) -> bool:
    if ALLOW_LOCAL:
        return True
    login = environ.get("HTTP_TAILSCALE_USER_LOGIN", "").strip().lower()
    return bool(ALLOWED_LOGIN) and login == ALLOWED_LOGIN


def _same_origin(environ) -> bool:
    origin = environ.get("HTTP_ORIGIN")
    if not origin:
        return True
    return urllib.parse.urlparse(origin).netloc == environ.get("HTTP_HOST", "")


def make_app(db_path: str = DB_PATH):
    conn = db.connect(db_path)
    db.init_schema(conn)
    account_id = get_account_id(conn, DEFAULT_ACCOUNT_NAME)

    def app(environ, start_response):
        def respond(status, body, ctype="text/html; charset=utf-8", extra=()):
            data = body if isinstance(body, bytes) else body.encode("utf-8")
            headers = [("Content-Type", ctype), ("Content-Length", str(len(data))),
                       ("Cache-Control", "no-store"), ("X-Content-Type-Options", "nosniff"),
                       ("Referrer-Policy", "no-referrer"), ("X-Frame-Options", "DENY")] + list(extra)
            start_response(status, headers)
            return [data]

        if not _authorized(environ):
            return respond("403 Forbidden", "Accesso non consentito.", "text/plain; charset=utf-8")
        method = environ["REQUEST_METHOD"]
        path = environ.get("PATH_INFO", "/")
        query = urllib.parse.parse_qs(environ.get("QUERY_STRING", ""))

        if path in ("/manifest.webmanifest", "/apple-touch-icon.png", "/icon-512.png"):
            name = path.lstrip("/")
            ctype = "application/manifest+json" if name.endswith("webmanifest") else "image/png"
            return respond("200 OK", (STATIC_DIR / name).read_bytes(), ctype)

        if method == "POST":
            if not _same_origin(environ):
                return respond("403 Forbidden", "Richiesta non valida.", "text/plain; charset=utf-8")
            length = int(environ.get("CONTENT_LENGTH") or 0)
            form = urllib.parse.parse_qs(environ["wsgi.input"].read(min(length, 10000)).decode("utf-8"))
            if path == "/nuova":
                try:
                    return respond("200 OK", form_page(conn, flash=save_entry(conn, account_id, form)))
                except (ValueError, sqlite3.Error) as exc:
                    return respond("200 OK", form_page(conn, error=f"Non salvato: {exc}"))
            parts = path.strip("/").split("/")
            if len(parts) == 3 and parts[2] == "elimina" and parts[1].isdigit():
                rid = int(parts[1])
                if parts[0] == "movimento":
                    ok = delete_transaction(conn, rid)
                elif parts[0] == "previsione":
                    ok = delete_projection(conn, rid)
                else:
                    ok = None
                if ok is not None:
                    return respond("200 OK", entries_page(conn, "Eliminata." if ok else "Questa voce non si può eliminare."))
            return respond("404 Not Found", "Pagina non trovata.", "text/plain; charset=utf-8")

        if path == "/":
            return respond("200 OK", report_page(query))
        if path == "/grafici":
            return respond("200 OK", charts_page(query))
        if path == "/nuova":
            return respond("200 OK", form_page(conn))
        if path == "/voci":
            return respond("200 OK", entries_page(conn))
        return respond("404 Not Found", "Pagina non trovata.", "text/plain; charset=utf-8")

    return app


class _QuietHandler(WSGIRequestHandler):
    def log_message(self, *args):  # no request log: URLs never carry secrets, but keep logs small
        pass


def main() -> None:
    if not ALLOWED_LOGIN and not ALLOW_LOCAL:
        raise SystemExit("Imposta WEBAPP_ALLOWED_LOGIN nel file .env (il tuo login Tailscale).")
    with make_server(HOST, PORT, make_app(), handler_class=_QuietHandler) as server:
        print(f"Cash Monitoring web app su http://{HOST}:{PORT}")
        server.serve_forever()


if __name__ == "__main__":
    main()
