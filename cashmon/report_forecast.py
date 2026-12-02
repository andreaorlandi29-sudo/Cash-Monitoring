"""Balance forecast aligned with the monthly report.

The monthly report job writes data/report/riepilogo.csv (actual months, with
net liquidity = checking + deposit + Satispay + Krak - Nexi debt - instalments
still owed) and data/report/previsione.csv (one row per future month with the
planned result: salary, 13th/14th, mortgage, car, MBA, condo, utilities,
insurance and the flat allowance for variable spending).

This module starts from the net liquidity of the last reported month, adds the
planned result of every future month fully elapsed by the target date, and
then the extraordinary items the user entered in the bot or web app
(unmatched projections dated after the last reported month). It is the same
number the report shows, plus those extra items.
"""
import calendar
import csv
import sqlite3
from datetime import date
from pathlib import Path


def _cents(value: str) -> int:
    return round(float(value or 0) * 100)


def _month_end(year_month: str) -> str:
    y, m = int(year_month[:4]), int(year_month[5:7])
    return f"{year_month}-{calendar.monthrange(y, m)[1]:02d}"


def _read(path: Path):
    with open(path, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def report_available(report_dir) -> bool:
    d = Path(report_dir)
    return (d / "riepilogo.csv").exists() and (d / "previsione.csv").exists()


def report_forecast(conn: sqlite3.Connection, report_dir, target_date: str) -> dict:
    """Returns a dict with:
      base_month, base_date, base_cents and its parts (cc, deposito, satispay,
      krak, debito_nexi, debito_rate),
      months: [(year_month, result_cents)] counted,
      plan_cents, extras: [(date, description, cents)], extras_cents,
      forecast_date (last month end counted, or base_date), total_cents,
      status: "ok" | "past" (target before the last reported month end) |
              "beyond" (target after the last planned month).
    """
    d = Path(report_dir)
    actual = _read(d / "riepilogo.csv")
    plan = _read(d / "previsione.csv")
    last = actual[-1]
    base_month = last["mese"]
    base_date = _month_end(base_month)
    result = {
        "base_month": base_month,
        "base_date": base_date,
        "base_cents": _cents(last["liquidita_netta"]),
        "parts": {
            "cc": _cents(last["cc_finale"]),
            "deposito": _cents(last["dep_finale"]),
            "satispay": _cents(last.get("satispay")),
            "krak": _cents(last.get("krak")),
            "debito_nexi": _cents(last.get("debito_nexi")),
            "debito_rate": _cents(last.get("debito_paypal")),
        },
        "months": [],
        "plan_cents": 0,
        "extras": [],
        "extras_cents": 0,
        "forecast_date": base_date,
        "status": "ok",
    }
    if target_date < base_date:
        result["status"] = "past"
        result["total_cents"] = result["base_cents"]
        return result

    future = [r for r in plan if r["mese"] > base_month]
    if future and target_date > _month_end(future[-1]["mese"]):
        result["status"] = "beyond"
    for r in future:
        if _month_end(r["mese"]) <= target_date:
            result["months"].append((r["mese"], _cents(r["risultato"])))
            result["forecast_date"] = _month_end(r["mese"])
    result["plan_cents"] = sum(c for _, c in result["months"])
    counted = [r for r in future if _month_end(r["mese"]) <= target_date]
    if counted and counted[-1].get("liquidita_netta_prevista"):
        # use the report's own running total, so the cents match exactly
        result["plan_cents"] = _cents(counted[-1]["liquidita_netta_prevista"]) - result["base_cents"]

    rows = conn.execute(
        "SELECT date, description, amount_cents FROM projections "
        "WHERE matched_transaction_id IS NULL AND date > ? AND date <= ? ORDER BY date",
        (base_date, target_date),
    ).fetchall()
    result["extras"] = [(r["date"], r["description"], r["amount_cents"]) for r in rows]
    result["extras_cents"] = sum(r["amount_cents"] for r in rows)
    result["total_cents"] = result["base_cents"] + result["plan_cents"] + result["extras_cents"]
    return result


MONTHS_IT = ["", "gennaio", "febbraio", "marzo", "aprile", "maggio", "giugno", "luglio",
             "agosto", "settembre", "ottobre", "novembre", "dicembre"]


def month_label(year_month: str) -> str:
    return f"{MONTHS_IT[int(year_month[5:7])]} {year_month[:4]}"


def _signed(cents: int) -> str:
    from cashmon.bot.formatting import format_eur
    return ("+" if cents > 0 else "") + format_eur(cents)


def _it_date(iso: str) -> str:
    return f"{iso[8:10]}/{iso[5:7]}/{iso[:4]}"


def format_report_forecast(result: dict, target_date: str) -> str:
    """Italian reply for the bot."""
    from cashmon.bot.formatting import format_eur
    p = result["parts"]
    base_label = month_label(result["base_month"])
    if result["status"] == "past":
        return (
            f"Il {_it_date(target_date)} è prima della fine dell'ultimo mese del report ({base_label}).\n"
            f"Liquidità netta a fine {base_label}: {format_eur(result['base_cents'])}"
        )
    lines = [f"Previsione al {_it_date(target_date)} (stessa base del report mensile)", ""]
    lines.append(f"Liquidità netta a fine {base_label}: {format_eur(result['base_cents'])}")
    detail = [f"conto corrente {format_eur(p['cc'])}", f"deposito {format_eur(p['deposito'])}"]
    if p["satispay"]:
        detail.append(f"Satispay {format_eur(p['satispay'])}")
    if p["krak"]:
        detail.append(f"Krak {format_eur(p['krak'])}")
    minus = []
    if p["debito_nexi"]:
        minus.append(f"carta Nexi da addebitare {format_eur(p['debito_nexi'])}")
    if p["debito_rate"]:
        minus.append(f"rate PayPal/Amazon {format_eur(p['debito_rate'])}")
    lines.append("  = " + " + ".join(detail) + ("".join(f" − {m}" for m in minus)))

    months = result["months"]
    if months:
        if len(months) <= 6:
            lines.append("Risultato previsto del piano:")
            lines += [f"  {month_label(ym)}: {_signed(c)}" for ym, c in months]
        else:
            lines.append(
                f"Risultato previsto del piano, {month_label(months[0][0])} – {month_label(months[-1][0])} "
                f"({len(months)} mesi): {_signed(result['plan_cents'])}"
            )
        lines.append("  (stipendio, 13ª e 14ª, mutuo, auto, MBA, condominio, utenze, assicurazioni, 900 € al mese di spese variabili)")
    if result["extras"]:
        lines.append("Voci straordinarie che hai inserito:")
        lines += [f"  {_it_date(d)} {desc}: {_signed(c)}" for d, desc, c in result["extras"]]
    lines.append("")
    lines.append(f"Totale previsto al {_it_date(result['forecast_date'])}: {format_eur(result['total_cents'])}")
    if result["forecast_date"] != target_date and result["status"] == "ok":
        lines.append("Il piano ragiona a mesi interi, quindi il dato è a fine dell'ultimo mese completo.")
    if result["status"] == "beyond":
        lines.append("Il piano del report arriva fino a qui: oltre non ho ancora ipotesi.")
    return "\n".join(lines)
