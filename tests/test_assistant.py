from types import SimpleNamespace

import pytest

from cashmon.bot.assistant import TOOLS, AssistantTools, _month, converse
from cashmon.ledger import add_projection, list_projections

RIEPILOGO = (
    "mese,entrate,uscite,risultato,cc_finale,dep_finale,satispay,krak,debito_nexi,debito_paypal,liquidita_netta\n"
    "2026-09,3000,2500,500,1000,10000,300,0,500,100,10700\n"
    "2026-10,3100,2000,1100,2000,12000,300,50,4500,600,9250\n"
)
CONTO_ECONOMICO = (
    "mese,sezione,categoria,importo\n"
    "2026-09,Entrate,Stipendio,2950\n"
    "2026-09,Uscite,\"Ristoranti, bar e delivery\",120.5\n"
    "2026-10,Uscite,\"Ristoranti, bar e delivery\",200\n"
    "2026-10,Uscite,Spesa alimentare,310\n"
)
MOVIMENTI = (
    "id,data,mese,conto,descrizione,categoria,importo,nota\n"
    "1,2026-10-03,2026-10,CC,ESSELUNGA MILANO,Spesa alimentare,-80.20,\n"
    "2,2026-10-20,2026-10,Nexi,AMAZON MKTPLACE,Elettronica e tecnologia,-89.90,MX Keys S\n"
)
PREVISIONE = "mese,risultato,liquidita_netta_prevista\n2026-11,1000,10250\n2026-12,3000,13250\n"


@pytest.fixture
def tools(seeded_conn, account_id, tmp_path):
    for name, text in [("riepilogo", RIEPILOGO), ("conto_economico", CONTO_ECONOMICO),
                       ("movimenti", MOVIMENTI), ("previsione", PREVISIONE)]:
        (tmp_path / f"{name}.csv").write_text(text)
    return AssistantTools(seeded_conn, str(tmp_path), account_id, "2026-12-02")


def test_month_parsing():
    assert _month("ottobre 2026") == "2026-10"
    assert _month("2026-10-15") == "2026-10"
    assert _month("boh") is None


def test_tool_schemas_have_names_and_dispatch(tools):
    for t in TOOLS:
        assert hasattr(tools, "t_" + t["name"]), t["name"]


def test_saldo_and_forecast(tools):
    assert "liquidità netta 9.250,00 €" in tools.run("saldo_attuale", {})
    assert "13.250,00 €" in tools.run("previsione_saldo", {"data": "2026-12-31"})


def test_category_and_month_questions(tools):
    out = tools.run("spese_per_categoria", {"categoria": "ristoranti", "da_mese": None, "a_mese": None})
    assert "320,50 €" in out and "ottobre 2026: 200,00 €" in out
    assert "Spesa alimentare 310,00 €" in tools.run("riepilogo_mese", {"mese": "ottobre 2026"})
    assert "non è nel report" in tools.run("riepilogo_mese", {"mese": "2026-11"})


def test_search_includes_notes_and_manual_entries(tools):
    assert "MX Keys S" in tools.run("cerca_movimenti", {"testo": "mx keys", "mese": None, "categoria": None})
    tools.run("registra_movimento", {"tipo": "spesa", "importo_euro": 23, "descrizione": "Benzina Q8",
                                     "data": "2026-12-01", "satispay": False, "categoria": "Trasporti"})
    out = tools.run("cerca_movimenti", {"testo": "benzina", "mese": None, "categoria": None})
    assert "-23,00 €" in out and "inserito nel bot" in out


def test_record_without_category_asks_user(tools):
    out = tools.run("registra_movimento", {"tipo": "spesa", "importo_euro": 12.5, "descrizione": "Zxq srl",
                                           "data": "2026-12-02", "satispay": False, "categoria": None})
    assert "da categorizzare" in out
    assert len(tools.follow_ups) == 1 and tools.follow_ups[0].amount_cents == -1250


def test_projection_lifecycle(tools):
    assert "data deve essere futura" in tools.run(
        "registra_previsione", {"tipo": "spesa", "importo_euro": 800, "descrizione": "Dentista", "data": "2026-11-01"})
    out = tools.run("registra_previsione", {"tipo": "spesa", "importo_euro": 800, "descrizione": "Dentista",
                                            "data": "2027-03-10"})
    pid = int(out.split("#")[1].split(":")[0])
    assert "Dentista" in tools.run("elenca_previsioni", {})
    assert "aggiornata" in tools.run("modifica_previsione", {"numero": pid, "tipo": "spesa", "importo_euro": 750,
                                                              "descrizione": "Dentista", "data": "2027-03-12"})
    assert "eliminata" in tools.run("elimina_previsione", {"numero": pid})
    assert list_projections(tools.conn) == []


def test_old_projection_flagged(tools):
    add_projection(tools.conn, "2026-10-05", -15000, "Rata condominiale")
    assert "già coperta dal report" in tools.run("elenca_previsioni", {})


def test_bad_arguments_reported_not_raised(tools):
    assert tools.run("previsione_saldo", {}).startswith("Errore")
    assert "sconosciuto" in tools.run("boh", {})


class FakeClient:
    """Replays scripted responses and records what was sent."""

    def __init__(self, script):
        self.script = list(script)
        self.calls = []
        self.messages = self

    def create(self, **kwargs):
        self.calls.append(kwargs)
        return SimpleNamespace(content=self.script.pop(0))


def _text(t):
    return SimpleNamespace(type="text", text=t)


def _tool(name, args, id_="t1"):
    return SimpleNamespace(type="tool_use", name=name, input=args, id=id_)


def test_converse_runs_tools_then_answers(tools):
    client = FakeClient([
        [_tool("previsione_saldo", {"data": "2026-12-31"})],
        [_text("A fine anno dovresti avere circa 13.250 €.")],
    ])
    history = [{"role": "user", "content": "ciao"}, {"role": "assistant", "content": "Ciao!"}]
    reply = converse(client, "m", history, "quanto avrò a fine anno?", tools)
    assert reply == "A fine anno dovresti avere circa 13.250 €."
    second = client.calls[1]["messages"]
    assert second[0]["content"] == "ciao"  # history passed along
    assert "13.250,00 €" in second[-1]["content"][0]["content"]  # tool result fed back
    assert len(history) == 2  # caller's history untouched


def test_converse_async_runs_tools_on_the_connection_thread(tools):
    """Regression: the bot's SQLite connection belongs to the event-loop
    thread, so tools must not run inside the worker thread of the API call."""
    import asyncio
    from cashmon.bot.assistant import converse_async
    tools.run("registra_movimento", {"tipo": "spesa", "importo_euro": 5, "descrizione": "Bar",
                                     "data": "2026-12-01", "satispay": False, "categoria": "Svago"})
    client = FakeClient([
        [_tool("cerca_movimenti", {"testo": "bar", "mese": None, "categoria": None})],
        [_text("Trovato.")],
    ])
    assert asyncio.run(converse_async(client, "m", [], "cerca bar", tools)) == "Trovato."
    result = client.calls[1]["messages"][-1]["content"][0]["content"]
    assert not result.startswith("Errore") and "Bar" in result


def test_merchant_spending_ignores_accents_and_filters_account(tools, tmp_path):
    (tmp_path / "movimenti.csv").write_text(
        "id,data,mese,conto,descrizione,categoria,importo,nota\n"
        "1,2026-09-09,2026-09,Satispay,Open Cafè,\"Ristoranti, bar e delivery\",-3.60,\n"
        "2,2026-10-12,2026-10,Satispay,Open Cafè,\"Ristoranti, bar e delivery\",-6.50,\n"
        "3,2026-10-14,2026-10,Nexi,OPEN CAFE' MILANO,\"Ristoranti, bar e delivery\",-10.00,\n"
        "4,2026-10-15,2026-10,Satispay,Esselunga,Spesa alimentare,-40.00,\n"
    )
    out = tools.run("spese_esercente", {"esercente": "open cafe", "conto": "Satispay", "da_mese": None, "a_mese": None})
    assert "2 acquisti" in out and "totale 10,10 €" in out and "importo medio 5,05 €" in out
    assert "ottobre 2026 6,50 € (1)" in out
    everywhere = tools.run("spese_esercente", {"esercente": "Open Cafè", "conto": None, "da_mese": None, "a_mese": None})
    assert "3 acquisti" in everywhere and "Nexi" in everywhere
    assert "Nessun movimento" in tools.run("spese_esercente", {"esercente": "starbucks", "conto": None,
                                                                 "da_mese": None, "a_mese": None})
