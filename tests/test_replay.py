import pytest
from fastapi.testclient import TestClient

from vol_surface import oems, replay
from vol_surface.web import app


def test_short_call_replay_reproduces_interview_hedges_and_applies_band():
    result = replay.run()
    immediate = result["strategies"]["immediate"]
    band = result["strategies"]["band"]
    assert result["path"][0]["delta"] == pytest.approx(0.55, abs=0.001)
    assert result["path"][1]["delta"] == pytest.approx(0.62, abs=0.001)
    assert immediate["steps"][0]["hedge_shares"] == band["steps"][0]["hedge_shares"] == 550
    assert immediate["steps"][1]["hedge_shares"] == 70
    assert band["steps"][1]["hedge_shares"] == 0
    assert any(step["hedge_shares"] for step in band["steps"][2:])
    assert immediate["summary"]["turnover"] > band["summary"]["turnover"]
    assert immediate["summary"]["execution_cost"] > band["summary"]["execution_cost"]
    assert result == replay.run()


@pytest.mark.parametrize("band", [15, 100, 400])
def test_explain_reconciles_to_each_step_of_both_replay_pnls(band):
    result = replay.run(band)
    for strategy in result["strategies"].values():
        previous_pnl = 0
        for step in strategy["steps"]:
            explain = step["explain"]
            movements = ("delta", "gamma", "vega", "theta", "residual", "entry_edge")
            expected = sum(explain[key] for key in movements) - explain["execution_cost"]
            assert step["pnl"] - previous_pnl == pytest.approx(expected, abs=1e-8)
            previous_pnl = step["pnl"]
        assert strategy["summary"]["pnl"] == previous_pnl


def test_replay_endpoint_validates_band_and_never_opens_paper_db(monkeypatch):
    def fail(**kwargs):
        pytest.fail("Replay must not touch the paper database")

    monkeypatch.setattr(oems, "_database", fail)
    with TestClient(app) as client:
        response = client.get("/api/oems/replay", params={"band": 60})
        assert response.status_code == 200
        assert response.json()["strategies"]["band"]["steps"][1]["hedge_shares"] == 70
        assert client.get("/api/oems/replay", params={"band": 0}).status_code == 422
