"""Conversational assistant for the Telegram bot.

Any message that isn't one of the quick fixed formats ("spesa 12,50 Bar",
"previsione saldo al 2026-12-31", ...) goes to Claude together with the last
few exchanges of the chat, and Claude answers in plain Italian using the tools
below. Every number comes from a tool, never from the model's memory:

  - saldo_attuale, previsione_saldo        balances (same base as the report)
  - riepilogo_mese, spese_per_categoria,
    cerca_movimenti                        questions on the monthly report data
  - elenca_previsioni, registra_movimento,
    registra_previsione, modifica_previsione,
    elimina_previsione, elimina_movimento  writes to the bot's own database

The module has no python-telegram-bot dependency: AssistantTools runs the
tools against SQLite + the report CSVs, and converse() runs the tool loop
against any client exposing messages.create (the real Anthropic client, or a
fake one in the tests).
"""
import asyncio
import csv
import logging
import re
import unicodedata
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, List, Optional, Tuple

from cashmon import ledger
from cashmon.bot.formatting import format_eur
from cashmon.categorizer import CATEGORIES, categorize
from cashmon import report_forecast as rf

MAX_ROWS = 25

logger = logging.getLogger(__name__)

MONTHS_IT = {name: i for i, name in enumerate(rf.MONTHS_IT) if name}


def _month(value: Optional[str]) -> Optional[str]:
    """Accepts 'YYYY-MM', 'YYYY-MM-DD' or 'ottobre 2026' and returns 'YYYY-MM'."""
    if not value:
        return None
    v = value.strip().lower()
    if len(v) >= 7 and v[4] == "-" and v[:4].isdigit():
        return v[:7]
    parts = v.split()
    if len(parts) == 2 and parts[0] in MONTHS_IT and parts[1].isdigit():
        return f"{parts[1]}-{MONTHS_IT[parts[0]]:02d}"
    return None


def _euro(value: str) -> float:
    try:
        return float(value or 0)
    except ValueError:
        return 0.0


def _fmt(euros: float) -> str:
    return format_eur(round(euros * 100))


def _norm(text: str) -> str:
    """'Open Cafè' -> 'open cafe': no accents, no punctuation, single spaces."""
    t = unicodedata.normalize("NFKD", text or "")
    t = "".join(ch for ch in t if not unicodedata.combining(ch)).lower()
    return " ".join(re.sub(r"[^a-z0-9]+", " ", t).split())


def _matches(query: str, *texts: str) -> bool:
    """Every word of the query appears in the text (any order, accents ignored)."""
    words = _norm(query).split()
    hay = " ".join(_norm(t) for t in texts if t)
    return all(w in hay for w in words)


ACCOUNTS = ["CC", "Deposito", "Nexi", "Satispay", "Krak", "PayPal", "Amazon", "Welfare"]


TOOLS = [
    {
        "name": "saldo_attuale",
        "description": (
            "Saldi dei conti all'ultima chiusura del report mensile (conto corrente, deposito, Satispay, Krak, "
            "carta Nexi da addebitare, rate ancora da pagare, liquidità netta) più i movimenti inseriti a mano dopo."
        ),
        "input_schema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "previsione_saldo",
        "description": (
            "Saldo totale previsto a una data (liquidità netta, stessa base del report: piano mensile con stipendio, "
            "13ª/14ª, rate, condominio, utenze, assicurazioni, 900 € di spese variabili, più le voci straordinarie)."
        ),
        "input_schema": {
            "type": "object",
            "properties": {"data": {"type": "string", "description": "YYYY-MM-DD"}},
            "required": ["data"],
            "additionalProperties": False,
        },
    },
    {
        "name": "riepilogo_mese",
        "description": "Entrate, uscite, risultato e spese per categoria di un mese chiuso del report (per competenza).",
        "input_schema": {
            "type": "object",
            "properties": {"mese": {"type": "string", "description": "YYYY-MM"}},
            "required": ["mese"],
            "additionalProperties": False,
        },
    },
    {
        "name": "spese_per_categoria",
        "description": (
            "Totale mese per mese di una categoria del conto economico (es. 'Ristoranti', 'Spesa alimentare', "
            "'Auto e trasporti', 'Viaggi'), anche con nome parziale. Senza categoria restituisce l'elenco delle categorie."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "categoria": {"type": ["string", "null"]},
                "da_mese": {"type": ["string", "null"], "description": "YYYY-MM"},
                "a_mese": {"type": ["string", "null"], "description": "YYYY-MM"},
            },
            "required": ["categoria", "da_mese", "a_mese"],
            "additionalProperties": False,
        },
    },
    {
        "name": "cerca_movimenti",
        "description": (
            "Cerca singoli movimenti per testo nella descrizione o nella nota (es. 'Esselunga', 'Amazon', 'benzina') "
            "e/o per mese e categoria. Include anche quelli inseriti a mano nel bot."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "testo": {"type": ["string", "null"]},
                "mese": {"type": ["string", "null"], "description": "YYYY-MM"},
                "categoria": {"type": ["string", "null"]},
                "conto": {"type": ["string", "null"], "enum": ACCOUNTS + [None]},
            },
            "required": ["testo", "mese", "categoria", "conto"],
            "additionalProperties": False,
        },
    },
    {
        "name": "spese_esercente",
        "description": (
            "Quanto ho speso in un esercizio o con un fornitore (es. 'Open Cafè', 'Esselunga', 'Q8', 'Amazon'): "
            "totale, numero di acquisti, importo medio, mese per mese e su quale conto/carta. Il nome può essere "
            "parziale e senza accenti. Usa 'conto' solo se l'utente lo specifica (es. 'con Satispay')."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "esercente": {"type": "string"},
                "conto": {"type": ["string", "null"], "enum": ACCOUNTS + [None]},
                "da_mese": {"type": ["string", "null"], "description": "YYYY-MM"},
                "a_mese": {"type": ["string", "null"], "description": "YYYY-MM"},
            },
            "required": ["esercente", "conto", "da_mese", "a_mese"],
            "additionalProperties": False,
        },
    },
    {
        "name": "elenca_previsioni",
        "description": "Elenca le voci straordinarie future inserite (previsioni in sospeso) con il loro numero.",
        "input_schema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "registra_movimento",
        "description": (
            "Registra una spesa o entrata già avvenuta (oggi salvo data diversa). "
            "satispay=true solo se l'utente cita Satispay."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "tipo": {"type": "string", "enum": ["spesa", "entrata"]},
                "importo_euro": {"type": "number"},
                "descrizione": {"type": "string", "description": "breve, es. 'Esselunga', 'Benzina Q8'"},
                "data": {"type": "string", "description": "YYYY-MM-DD"},
                "satispay": {"type": "boolean"},
                "categoria": {"type": ["string", "null"], "enum": CATEGORIES + [None]},
            },
            "required": ["tipo", "importo_euro", "descrizione", "data", "satispay", "categoria"],
            "additionalProperties": False,
        },
    },
    {
        "name": "registra_previsione",
        "description": (
            "Registra una spesa o entrata straordinaria futura, a una data precisa. Non usarla per voci già nel piano "
            "(stipendio, mutuo, rate, condominio, utenze, assicurazioni, spese di tutti i giorni)."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "tipo": {"type": "string", "enum": ["spesa", "entrata"]},
                "importo_euro": {"type": "number"},
                "descrizione": {"type": "string"},
                "data": {"type": "string", "description": "YYYY-MM-DD"},
            },
            "required": ["tipo", "importo_euro", "descrizione", "data"],
            "additionalProperties": False,
        },
    },
    {
        "name": "modifica_previsione",
        "description": "Sostituisce importo, data e descrizione di una previsione esistente (numero da elenca_previsioni).",
        "input_schema": {
            "type": "object",
            "properties": {
                "numero": {"type": "integer"},
                "tipo": {"type": "string", "enum": ["spesa", "entrata"]},
                "importo_euro": {"type": "number"},
                "descrizione": {"type": "string"},
                "data": {"type": "string", "description": "YYYY-MM-DD"},
            },
            "required": ["numero", "tipo", "importo_euro", "descrizione", "data"],
            "additionalProperties": False,
        },
    },
    {
        "name": "elimina_previsione",
        "description": "Elimina una previsione in sospeso. Solo dopo che l'utente l'ha chiesto chiaramente.",
        "input_schema": {
            "type": "object",
            "properties": {"numero": {"type": "integer"}},
            "required": ["numero"],
            "additionalProperties": False,
        },
    },
    {
        "name": "elimina_movimento",
        "description": (
            "Elimina un movimento inserito a mano nel bot (non quelli degli estratti conto). "
            "Solo dopo che l'utente l'ha chiesto chiaramente."
        ),
        "input_schema": {
            "type": "object",
            "properties": {"numero": {"type": "integer"}},
            "required": ["numero"],
            "additionalProperties": False,
        },
    },
]


def system_prompt(today: str) -> str:
    return (
        "Sei l'assistente di cassa personale di Andrea, su Telegram. Rispondi in italiano, in modo naturale e "
        "conciso, come un collega di cui si fida: niente elenchi lunghi se non servono, niente formule di cortesia.\n"
        f"Oggi è {today}.\n\n"
        "Contesto dei conti: conto corrente Findomestic (conto principale), conto deposito Findomestic collegato al "
        "corrente, Satispay (si ricarica ogni settimana dal corrente fino a 300 €), carta Krak (ricaricata a mano "
        "dal corrente), carta di credito Nexi (addebitata sul corrente a 60 giorni). Il report mensile ragiona per "
        "competenza: una spesa con Nexi conta nel mese dell'acquisto.\n\n"
        "Regole:\n"
        "- Ogni cifra che dai deve venire da uno strumento. Non inventare e non stimare a memoria.\n"
        "- Per domande su saldi futuri usa previsione_saldo; per 'quanto ho' usa saldo_attuale.\n"
        "- Per 'quanto ho speso da/al/in <esercizio>' usa spese_esercente; se non trova nulla riprova con una "
        "parola sola del nome prima di dire che non c'è. Se l'utente dice 'il bar al lavoro' o simili e non sai "
        "il nome, chiediglielo.\n"
        "- Se una domanda riguarda un mese non ancora chiuso nel report, dillo e offri quello che c'è "
        "(movimenti inseriti a mano, previsione).\n"
        "- Prima di eliminare qualcosa, se l'utente non l'ha detto in modo esplicito, chiedi conferma.\n"
        "- Se per registrare manca l'importo o non è chiaro se è spesa o entrata, chiedi. La data mancante di "
        "una spesa è oggi.\n"
        "- Dopo una registrazione conferma in una riga cosa hai salvato (importo, data, descrizione).\n"
        "- Importi nel formato italiano: 1.234,56 €. Date come 31/12/2026.\n"
        "- Se l'utente chiede cosa sai fare: registrare spese ed entrate, previsioni straordinarie, saldo attuale e "
        "previsto, analisi delle spese per mese e categoria, ricerca dei movimenti. Gli estratti conto si "
        "importano mandando il PDF."
    )


@dataclass
class CategoryQuestion:
    transaction_id: int
    description: str
    amount_cents: int
    date: str


@dataclass
class AssistantTools:
    conn: object
    report_dir: str
    checking_account_id: int
    today: str
    follow_ups: List[CategoryQuestion] = field(default_factory=list)

    # ---------- helpers ----------
    def _csv(self, name: str):
        path = Path(self.report_dir) / f"{name}.csv"
        if not path.exists():
            return []
        with open(path, newline="", encoding="utf-8") as f:
            return list(csv.DictReader(f))

    def _report_end(self) -> Optional[str]:
        rows = self._csv("riepilogo")
        return rf._month_end(rows[-1]["mese"]) if rows else None

    def _manual_since(self, since: Optional[str]):
        sql = (
            "SELECT id, date, amount_cents, description, category, source FROM transactions "
            "WHERE source IN ('telegram', 'satispay') AND superseded_by_id IS NULL"
        )
        params: Tuple = ()
        if since:
            sql += " AND date > ?"
            params = (since,)
        return self.conn.execute(sql + " ORDER BY date", params).fetchall()

    # ---------- dispatcher ----------
    def run(self, name: str, args: dict) -> str:
        handler: Optional[Callable] = getattr(self, f"t_{name}", None)
        if handler is None:
            return f"Strumento sconosciuto: {name}"
        try:
            return handler(**args)
        except Exception as exc:  # reported back to the model, which tells the user
            logger.exception("Strumento %s fallito", name)
            return f"Errore: {exc}"

    # ---------- read tools ----------
    def t_saldo_attuale(self) -> str:
        rows = self._csv("riepilogo")
        if not rows:
            lines = [f"{a['name']}: {format_eur(ledger.balance_at(self.conn, self.today, a['id']))}"
                     for a in ledger.list_accounts(self.conn)]
            return "Nessun report disponibile. Saldi dal database del bot:\n" + "\n".join(lines)
        last = rows[-1]
        end = rf._month_end(last["mese"])
        lines = [
            f"Saldi a fine {rf.month_label(last['mese'])} (ultimo report chiuso; il prossimo arriva con gli estratti conto):",
            f"conto corrente {_fmt(_euro(last['cc_finale']))}",
            f"deposito {_fmt(_euro(last['dep_finale']))}",
            f"Satispay {_fmt(_euro(last.get('satispay')))}",
            f"Krak {_fmt(_euro(last.get('krak')))}",
            f"carta Nexi da addebitare {_fmt(_euro(last.get('debito_nexi')))}",
            f"rate PayPal/Amazon da pagare {_fmt(_euro(last.get('debito_paypal')))}",
            f"liquidità netta {_fmt(_euro(last['liquidita_netta']))}",
        ]
        manual = self._manual_since(end)
        if manual:
            total = sum(r["amount_cents"] for r in manual)
            lines.append(f"Movimenti inseriti a mano dopo il {end}: {len(manual)}, totale {format_eur(total)}")
        return "\n".join(lines)

    def t_previsione_saldo(self, data: str) -> str:
        if rf.report_available(self.report_dir):
            return rf.format_report_forecast(rf.report_forecast(self.conn, self.report_dir, data), data)
        cents = ledger.total_forecast_at(self.conn, data, self.checking_account_id)
        return f"Nessun report disponibile. Stima dai soli saldi del bot al {data}: {format_eur(cents)}"

    def t_riepilogo_mese(self, mese: str) -> str:
        m = _month(mese)
        row = next((r for r in self._csv("riepilogo") if r["mese"] == m), None)
        if row is None:
            months = [r["mese"] for r in self._csv("riepilogo")]
            span = f"{months[0]} – {months[-1]}" if months else "nessuno"
            return f"Il mese {mese} non è nel report (mesi chiusi: {span})."
        lines = [
            f"{rf.month_label(m)}: entrate {_fmt(_euro(row['entrate']))}, uscite {_fmt(_euro(row['uscite']))}, "
            f"risultato {_fmt(_euro(row['risultato']))}, liquidità netta a fine mese {_fmt(_euro(row['liquidita_netta']))}",
        ]
        ce = [r for r in self._csv("conto_economico") if r["mese"] == m]
        for section in ("Entrate", "Uscite"):
            items = sorted((r for r in ce if r["sezione"] == section), key=lambda r: -abs(_euro(r["importo"])))
            if items:
                lines.append(f"{section}: " + "; ".join(f"{r['categoria']} {_fmt(_euro(r['importo']))}" for r in items))
        return "\n".join(lines)

    def t_spese_per_categoria(self, categoria=None, da_mese=None, a_mese=None) -> str:
        ce = self._csv("conto_economico")
        if not ce:
            return "Nessun report disponibile."
        if not categoria:
            cats = sorted({(r["sezione"], r["categoria"]) for r in ce})
            return "Categorie del report: " + "; ".join(f"{c} ({s})" for s, c in cats)
        needle = categoria.lower()
        lo, hi = _month(da_mese) or "0000-00", _month(a_mese) or "9999-99"
        by = defaultdict(float)
        names = set()
        for r in ce:
            if needle in r["categoria"].lower() and lo <= r["mese"] <= hi:
                by[r["mese"]] += _euro(r["importo"])
                names.add(r["categoria"])
        if not by:
            return f"Nessuna categoria che contiene '{categoria}' nel periodo."
        months = sorted(by)
        total = sum(by.values())
        lines = [f"Categoria: {', '.join(sorted(names))}"]
        lines += [f"{rf.month_label(m)}: {_fmt(by[m])}" for m in months]
        lines.append(f"Totale {_fmt(total)}, media mensile {_fmt(total / len(months))} su {len(months)} mesi")
        return "\n".join(lines)

    def _movements(self, testo=None, conto=None, categoria=None, lo="0000-00", hi="9999-99"):
        """Report movements plus entries typed in the bot after the last report
        month, filtered; accents and punctuation are ignored when matching."""
        out = []
        for r in self._csv("movimenti"):
            out.append({"data": r["data"], "conto": r["conto"], "descrizione": r["descrizione"],
                        "nota": r.get("nota") or "", "categoria": r["categoria"], "euro": _euro(r["importo"]), "id": None})
        for r in self._manual_since(self._report_end()):
            out.append({"data": r["date"], "conto": "Satispay" if r["source"] == "satispay" else "CC",
                        "descrizione": r["description"], "nota": "", "categoria": r["category"] or "da categorizzare",
                        "euro": r["amount_cents"] / 100, "id": r["id"]})
        keep = []
        for r in out:
            if not (lo <= r["data"][:7] <= hi):
                continue
            if conto and _norm(conto) != _norm(r["conto"]):
                continue
            if testo and not _matches(testo, r["descrizione"], r["nota"]):
                continue
            if categoria and not _matches(categoria, r["categoria"]):
                continue
            keep.append(r)
        keep.sort(key=lambda r: r["data"])
        return keep

    @staticmethod
    def _line(r) -> str:
        note = f" ({r['nota']})" if r["nota"] else ""
        origin = f"inserito nel bot #{r['id']}" if r["id"] else r["conto"]
        return f"{r['data']} {origin}: {r['descrizione']}{note} {_fmt(r['euro'])} [{r['categoria']}]"

    def t_cerca_movimenti(self, testo=None, mese=None, categoria=None, conto=None) -> str:
        m = _month(mese)
        found = self._movements(testo, conto, categoria, m or "0000-00", m or "9999-99")
        if not found:
            return "Nessun movimento trovato."
        head = f"{len(found)} movimenti, totale {_fmt(sum(r['euro'] for r in found))}"
        if len(found) > MAX_ROWS:
            head += f" (mostro gli ultimi {MAX_ROWS})"
        return head + "\n" + "\n".join(self._line(r) for r in found[-MAX_ROWS:])

    def t_spese_esercente(self, esercente, conto=None, da_mese=None, a_mese=None) -> str:
        found = self._movements(esercente, conto, None, _month(da_mese) or "0000-00", _month(a_mese) or "9999-99")
        if not found:
            where = f" su {conto}" if conto else ""
            return f"Nessun movimento che contenga '{esercente}'{where} nel periodo."
        spese = [r for r in found if r["euro"] < 0]
        entrate = [r for r in found if r["euro"] > 0]
        names = defaultdict(int)
        accounts = defaultdict(float)
        by_month = defaultdict(lambda: [0.0, 0])
        for r in spese:
            names[r["descrizione"]] += 1
            accounts[r["conto"]] += r["euro"]
            by_month[r["data"][:7]][0] += r["euro"]
            by_month[r["data"][:7]][1] += 1
        lines = []
        if spese:
            total = sum(r["euro"] for r in spese)
            months = sorted(by_month)
            lines.append(
                f"Spese: {len(spese)} acquisti dal {spese[0]['data']} al {spese[-1]['data']}, totale {_fmt(-total)}, "
                f"importo medio {_fmt(-total / len(spese))}, media mensile {_fmt(-total / len(months))} su {len(months)} mesi con acquisti"
            )
            lines.append("Per mese: " + "; ".join(
                f"{rf.month_label(m)} {_fmt(-by_month[m][0])} ({by_month[m][1]})" for m in months))
            lines.append("Per conto: " + "; ".join(f"{a} {_fmt(-v)}" for a, v in sorted(accounts.items(), key=lambda x: x[1])))
            lines.append("Nomi trovati: " + "; ".join(f"{n} ({c})" for n, c in sorted(names.items(), key=lambda x: -x[1])[:8]))
        if entrate:
            lines.append(f"Entrate/rimborsi dallo stesso nome: {len(entrate)}, totale {_fmt(sum(r['euro'] for r in entrate))}")
        end = self._report_end()
        if end:
            lines.append(f"Dati completi fino al {end}; dopo, solo quello che è stato inserito nel bot.")
        return "\n".join(lines)

    def t_elenca_previsioni(self) -> str:
        rows = ledger.list_projections(self.conn)
        end = self._report_end()
        if not rows:
            return "Nessuna previsione in sospeso."
        lines = []
        for r in rows:
            stale = " (data già coperta dal report: non conta nella previsione)" if end and r["date"] <= end else ""
            lines.append(f"#{r['id']} {r['date']}: {format_eur(r['amount_cents'])} - {r['description']}{stale}")
        return "\n".join(lines)

    # ---------- write tools ----------
    @staticmethod
    def _signed(tipo: str, importo_euro: float) -> int:
        cents = round(abs(float(importo_euro)) * 100)
        return -cents if tipo == "spesa" else cents

    def t_registra_movimento(self, tipo, importo_euro, descrizione, data, satispay, categoria=None) -> str:
        cents = self._signed(tipo, importo_euro)
        category = categoria if categoria in CATEGORIES else categorize(self.conn, descrizione)
        result = ledger.add_transaction(
            self.conn, date=data, amount_cents=cents, description=descrizione,
            source="satispay" if satispay else "telegram", account_id=self.checking_account_id,
            category=category, status="confirmed", counts_toward_balance=0 if satispay else 1, dedupe=False,
        )
        if category is None:
            self.follow_ups.append(CategoryQuestion(result.transaction_id, descrizione, cents, data))
        cat = category or "da categorizzare (chiedo io all'utente con i pulsanti)"
        return f"Registrato movimento #{result.transaction_id}: {format_eur(cents)} il {data} - {descrizione} [{cat}]"

    def t_registra_previsione(self, tipo, importo_euro, descrizione, data) -> str:
        if data <= self.today:
            return "La data deve essere futura: per una spesa già fatta usa registra_movimento."
        cents = self._signed(tipo, importo_euro)
        pid = ledger.add_projection(self.conn, data, cents, descrizione, categorize(self.conn, descrizione))
        return f"Registrata previsione #{pid}: {format_eur(cents)} il {data} - {descrizione}"

    def t_modifica_previsione(self, numero, tipo, importo_euro, descrizione, data) -> str:
        cents = self._signed(tipo, importo_euro)
        ok = ledger.update_projection(self.conn, numero, data, cents, descrizione, categorize(self.conn, descrizione))
        return (f"Previsione #{numero} aggiornata: {format_eur(cents)} il {data} - {descrizione}" if ok
                else f"Previsione #{numero} non trovata.")

    def t_elimina_previsione(self, numero) -> str:
        return f"Previsione #{numero} eliminata." if ledger.delete_projection(self.conn, numero) \
            else f"Previsione #{numero} non trovata."

    def t_elimina_movimento(self, numero) -> str:
        return f"Movimento #{numero} eliminato." if ledger.delete_transaction(self.conn, numero) \
            else f"Movimento #{numero} non trovato o non eliminabile (solo quelli inseriti a mano)."


def _reply_or_tools(response, messages: list, tools: "AssistantTools") -> Optional[str]:
    """Returns the final text if Claude answered, otherwise runs the requested
    tools and appends the exchange to `messages` (returns None)."""
    tool_uses = [b for b in response.content if b.type == "tool_use"]
    if not tool_uses:
        return "".join(b.text for b in response.content if b.type == "text").strip() or "Fatto."
    messages.append({"role": "assistant", "content": response.content})
    messages.append({
        "role": "user",
        "content": [
            {"type": "tool_result", "tool_use_id": b.id, "content": tools.run(b.name, dict(b.input))}
            for b in tool_uses
        ],
    })
    return None


LOST = "Mi sono perso nei calcoli: puoi riformulare la domanda?"


def _request(model: str, messages: list, tools: "AssistantTools") -> dict:
    return dict(model=model, max_tokens=1500, system=system_prompt(tools.today), tools=TOOLS, messages=messages)


def converse(client, model: str, history: list, text: str, tools: AssistantTools, max_steps: int = 8) -> str:
    """Runs one user turn. `history` holds earlier plain-text turns
    ([{"role": "user"|"assistant", "content": str}, ...]); it is not modified.
    Returns the assistant's reply text."""
    messages = list(history) + [{"role": "user", "content": text}]
    for _ in range(max_steps):
        reply = _reply_or_tools(client.messages.create(**_request(model, messages, tools)), messages, tools)
        if reply is not None:
            return reply
    return LOST


async def converse_async(client, model: str, history: list, text: str, tools: AssistantTools, max_steps: int = 8) -> str:
    """Same as converse, for the bot's event loop: only the network call goes
    to a worker thread, the tools run here, on the thread that owns the SQLite
    connection (sqlite3 refuses a connection created on another thread)."""
    messages = list(history) + [{"role": "user", "content": text}]
    for _ in range(max_steps):
        response = await asyncio.to_thread(lambda: client.messages.create(**_request(model, messages, tools)))
        reply = _reply_or_tools(response, messages, tools)
        if reply is not None:
            return reply
    return LOST
