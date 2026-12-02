import io
import urllib.parse

import pytest

from cashmon import db
from cashmon.web import app as webapp


@pytest.fixture
def client(tmp_path, monkeypatch):
    db_path = tmp_path / "test.db"
    conn = db.connect(str(db_path))
    db.init_schema(conn)
    conn.execute(
        "INSERT INTO accounts (name, initial_balance_cents, initial_balance_date) VALUES (?, ?, ?)",
        (webapp.DEFAULT_ACCOUNT_NAME, 100_000, "2026-01-01"),
    )
    conn.commit()
    conn.close()
    report = tmp_path / "report"
    report.mkdir()
    (report / "riepilogo.csv").write_text(
        "mese,entrate,uscite,risultato,liquidita_netta,cc_iniziale,cc_finale,cc_quadratura\n"
        "2026-09,5000,3000,2000,14000,2000,2500,0\n2026-10,3900,5000,-1100,12900,2500,2400,0\n"
    )
    monkeypatch.setattr(webapp, "REPORT_DIR", report)
    monkeypatch.setattr(webapp, "ALLOWED_LOGIN", "andrea@example.com")
    monkeypatch.setattr(webapp, "ALLOW_LOCAL", False)
    application = webapp.make_app(str(db_path))

    def call(method, path, form=None, login="andrea@example.com", origin=None):
        body = urllib.parse.urlencode(form or {}).encode()
        path_only, _, qs = path.partition("?")
        environ = {
            "REQUEST_METHOD": method, "PATH_INFO": path_only, "QUERY_STRING": qs,
            "CONTENT_LENGTH": str(len(body)), "wsgi.input": io.BytesIO(body), "HTTP_HOST": "mini.tail.ts.net",
        }
        if login:
            environ["HTTP_TAILSCALE_USER_LOGIN"] = login
        if origin:
            environ["HTTP_ORIGIN"] = origin
        status = {}
        out = b"".join(application(environ, lambda s, h: status.setdefault("s", s)))
        return status["s"], out.decode("utf-8", "replace")

    call.db_path = str(db_path)
    return call


def test_requires_tailscale_login(client):
    assert client("GET", "/", login=None)[0].startswith("403")
    assert client("GET", "/", login="someone@else.com")[0].startswith("403")
    status, body = client("GET", "/")
    assert status.startswith("200") and "ottobre 2026" in body


def test_month_selection(client):
    _, body = client("GET", "/?mese=2026-09")
    assert "Report di settembre 2026" in body


def test_add_spending_and_projection(client):
    status, body = client("POST", "/nuova", {"tipo": "spesa", "importo": "12,50", "descrizione": "Esselunga",
                                              "data": "2026-12-01", "categoria": ""})
    assert "Registrato" in body
    status, body = client("POST", "/nuova", {"tipo": "entrata", "importo": "1.000", "descrizione": "Bonus",
                                              "data": "2099-01-01", "categoria": ""})
    assert "Previsione salvata" in body
    conn = db.connect(client.db_path)
    t = conn.execute("SELECT amount_cents, source FROM transactions").fetchone()
    p = conn.execute("SELECT amount_cents FROM projections").fetchone()
    assert (t["amount_cents"], t["source"]) == (-1250, "telegram")
    assert p["amount_cents"] == 100000
    _, body = client("GET", "/voci")
    assert "Esselunga" in body and "Bonus" in body


def test_cross_origin_post_refused(client):
    status, _ = client("POST", "/nuova", {"tipo": "spesa", "importo": "1", "descrizione": "x", "data": "2026-12-01"},
                       origin="https://evil.example")
    assert status.startswith("403")


def test_delete_projection(client):
    client("POST", "/nuova", {"tipo": "spesa", "importo": "50", "descrizione": "Regalo", "data": "2099-05-01"})
    conn = db.connect(client.db_path)
    pid = conn.execute("SELECT id FROM projections").fetchone()["id"]
    _, body = client("POST", f"/previsione/{pid}/elimina")
    assert "Eliminata" in body


@pytest.fixture
def full_report(client):
    d = webapp.REPORT_DIR
    (d / "riepilogo.csv").write_text(
        "mese,entrate,uscite,risultato,liquidita_netta,cc_iniziale,cc_finale,dep_finale,cc_quadratura\n"
        "2026-08,3000,4000,-1000,13000,2000,2000,11000,0\n"
        "2026-09,5000,3000,2000,14000,2000,2500,11500,0\n"
        "2026-10,3900,5000,-1100,12900,2500,2400,10500,0\n"
    )
    (d / "conto_economico.csv").write_text(
        "mese,sezione,categoria,importo\n"
        "2026-09,Uscite,\"Ristoranti, bar e delivery\",300\n2026-10,Uscite,\"Ristoranti, bar e delivery\",450\n"
        "2026-10,Uscite,Mutuo,624\n2026-10,Entrate,Stipendio,2950\n"
    )
    (d / "cassa.csv").write_text(
        "mese,conto,voce,importo\n2026-10,Conto corrente,Stipendio,2950\n"
        "2026-10,Conto corrente,Addebito carta Nexi,-800\n2026-10,Conto corrente,CC → Deposito,-1000\n"
    )
    return client


def test_charts_page_default_period(full_report):
    status, body = full_report("GET", "/grafici")
    assert status.startswith("200")
    assert body.count("<svg") == 5  # P&L, result, categories, balances, cash
    assert "Ristoranti, bar e delivery" in body and "data-tip=" in body
    assert "Uscite di cassa: 800 €" in body  # deposit transfer left out of cash flow


def test_charts_page_range_and_category(full_report):
    _, body = full_report("GET", "/grafici?dal=2026-10&al=2026-09&cat=Ristoranti%2C+bar+e+delivery")
    assert "settembre 2026 – ottobre 2026" in body  # swapped into order
    assert "Media 375 € al mese" in body
    assert "+−" not in body and "−1.100 €" in body.replace("&#x27;", "'")


def test_charts_page_without_report(client, tmp_path, monkeypatch):
    monkeypatch.setattr(webapp, "REPORT_DIR", tmp_path / "vuota")
    status, body = client("GET", "/grafici")
    assert status.startswith("200") and "non sono ancora arrivati" in body


def test_charts_always_reach_year_end_with_forecast(full_report):
    d = webapp.REPORT_DIR
    (d / "previsione.csv").write_text(
        "mese,entrate,spese_competenza,uscite_cassa,risultato,liquidita_netta_prevista,mutuo,spese_variabili\n"
        "2026-11,3687.5,2274.13,2573.53,1413.37,14313.37,624,900\n"
        "2026-12,5900,2274.13,2091.09,3625.87,17939.24,624,900\n"
        "2027-01,2950,3977.03,4241.2,-1027.03,16912.21,624,900\n"
    )
    _, body = full_report("GET", "/grafici")
    assert "agosto 2026 – dicembre 2026" in body and "poi previsione" in body
    assert "Proiezione a fine 2026" in body and "17.939 €" in body
    assert "class='fc'" in body and "barre chiare = previsione" in body
    _, body = full_report("GET", "/grafici?p=y2027")
    assert "tutta previsione" in body and "Spese previste per voce" in body
    assert ">2026<" in body and ">2027<" in body  # year buttons


def test_extra_items_change_the_projection(full_report):
    d = webapp.REPORT_DIR
    (d / "previsione.csv").write_text(
        "mese,entrate,spese_competenza,uscite_cassa,risultato,liquidita_netta_prevista\n"
        "2026-11,3000,2000,2000,1000,13900\n2026-12,3000,2000,2000,1000,14900\n")
    from cashmon.ledger import add_projection
    conn = db.connect(full_report.db_path)
    add_projection(conn, "2026-12-10", -80000, "Dentista")
    add_projection(conn, "2026-10-05", -15000, "vecchia, già nel report")
    conn.close()
    _, body = full_report("GET", "/grafici")
    assert "14.100 €" in body  # 14.900 - 800; the October item is ignored
