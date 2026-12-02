from cashmon.ledger import add_projection
from cashmon.report_forecast import format_report_forecast, report_available, report_forecast

RIEPILOGO = (
    "mese,cc_finale,dep_finale,satispay,krak,debito_nexi,debito_paypal,liquidita_netta\n"
    "2026-09,1000.00,10000.00,300.00,0.0,500.00,100.00,10700.00\n"
    "2026-10,2000.00,12000.00,300.00,50.00,4500.00,600.00,9250.00\n"
)
PREVISIONE = (
    "mese,risultato,liquidita_netta_prevista\n"
    "2026-11,1000.00,10250.00\n"
    "2026-12,3000.50,13250.50\n"
    "2027-01,-500.00,12750.50\n"
)


def _report(tmp_path):
    (tmp_path / "riepilogo.csv").write_text(RIEPILOGO)
    (tmp_path / "previsione.csv").write_text(PREVISIONE)
    return tmp_path


def test_matches_report_plan_at_month_end(seeded_conn, tmp_path):
    d = _report(tmp_path)
    assert report_available(d)
    r = report_forecast(seeded_conn, d, "2026-12-31")
    assert r["base_cents"] == 925000
    assert [m for m, _ in r["months"]] == ["2026-11", "2026-12"]
    assert r["total_cents"] == 1325050  # same as previsione.csv liquidita_netta_prevista


def test_mid_month_counts_only_complete_months(seeded_conn, tmp_path):
    r = report_forecast(seeded_conn, _report(tmp_path), "2026-12-15")
    assert r["forecast_date"] == "2026-11-30"
    assert r["total_cents"] == 1025000


def test_adds_only_future_extraordinary_projections(seeded_conn, tmp_path):
    add_projection(seeded_conn, "2026-10-05", -15000, "vecchia rata, già nel report")
    add_projection(seeded_conn, "2026-12-10", -200000, "viaggio")
    add_projection(seeded_conn, "2027-03-01", 50000, "rimborso fuori periodo")
    r = report_forecast(seeded_conn, _report(tmp_path), "2026-12-31")
    assert r["extras_cents"] == -200000
    assert r["total_cents"] == 1325050 - 200000
    text = format_report_forecast(r, "2026-12-31")
    assert "viaggio" in text and "11.250,50 €" in text


def test_past_and_beyond(seeded_conn, tmp_path):
    d = _report(tmp_path)
    assert report_forecast(seeded_conn, d, "2026-09-30")["status"] == "past"
    r = report_forecast(seeded_conn, d, "2028-06-30")
    assert r["status"] == "beyond" and r["forecast_date"] == "2027-01-31"


def test_no_report(tmp_path):
    assert not report_available(tmp_path)
