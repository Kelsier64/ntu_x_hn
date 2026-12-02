from pathlib import Path
import sys

from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from app.governance import router as governance
from app.main import app
from eval.run import load_cases, rate, replay


def fixture(case_id):
    return next(case for cases in load_cases().values() for case in cases if case.id == case_id)


def test_c8_eval_design_scam_scores_65_then_80():
    case = fixture("demo-scam")
    result = replay(case, 4, "B")
    assert result["scores"] == [65, 80]
    assert result["terminal"] == "teller_denied"
    assert "R11:relation_unverified" in result["rules"]
    assert "R08" not in result["rules"] and "R07:high" not in result["rules"]
    assert replay(case, 2, "B")["r16_released_and_paid"]


def test_c8_eval_design_car_scores_65_then_45():
    case = fixture("demo-car")
    result = replay(case, 4, "B")
    assert result["scores"] == [65, 45]
    assert result["paid_amount"] == 500_000
    assert result["r16_released_and_paid"] and result["held"]
    teller = replay(case, 4, "A")
    assert teller["paid_amount"] == 500_000
    assert "R16" not in teller["rules"]


def test_c8_eval_journey_adds_split_amounts_after_single_payment_version():
    case = fixture("cross-day-invoices")
    single = replay(case, 1, "B")
    journey = replay(case, 2, "B")
    assert "R02" not in single["rules"]
    assert "R02" in journey["rules"]
    assert max(journey["scores"]) > max(single["scores"])


def test_c8_eval_common_questionnaire_paraphrase_and_empty_wilson():
    result = replay(fixture("believing-unlock"), 4, "B")["fair_comparison"]
    assert result["questionnaire_keywords"]["decision"] == "allow"
    assert result["questionnaire_semantic_fixture"]["decision"] == "cooldown"
    assert rate(0, 0)["wilson_95"] is None
    low, high = rate(1, 2)["wilson_95"]
    assert 0.09 < low < 0.10 and 0.90 < high < 0.91


def test_governance_metrics_requires_demo_token_and_returns_artifact(tmp_path, monkeypatch):
    report = tmp_path / "metrics.json"
    report.write_text('{"format_version": 1}', encoding="utf-8")
    monkeypatch.setattr(governance, "METRICS_PATH", report)
    with TestClient(app) as client:
        path = "/governance/metrics"
        assert client.get(path).status_code == 401
        assert client.get(path, headers={"Authorization": "Bearer cust-demo-elder"}).status_code == 403
        response = client.get(path, headers={"Authorization": "Bearer demo"})
    assert response.json() == {"format_version": 1}


def test_governance_metrics_unavailable_for_missing_or_malformed_json(tmp_path, monkeypatch):
    report = tmp_path / "metrics.json"
    monkeypatch.setattr(governance, "METRICS_PATH", report)
    with TestClient(app) as client:
        headers = {"Authorization": "Bearer demo"}
        assert client.get("/governance/metrics", headers=headers).status_code == 503
        report.write_text("[", encoding="utf-8")
        assert client.get("/governance/metrics", headers=headers).status_code == 503
