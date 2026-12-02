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
