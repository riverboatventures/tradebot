import json

from conftest import NY
from datetime import datetime

from tradebot.config import Settings
from tradebot.dashboard import Dashboard
from tradebot.data import StaticNewsFeed, StaticSentimentFeed, SyntheticMarketData
from tradebot.llm import LLM
from tradebot.pipeline import PAUSE_FILE, Pipeline
from tradebot.brokers import PaperBroker


def test_dashboard_state(tmp_path, monkeypatch):
    nt = tmp_path / "nt"
    (nt / "outgoing").mkdir(parents=True)
    (nt / "incoming").mkdir()
    (nt / "outgoing" / "tradebot_account_Sim101.json").write_text(json.dumps(
        {"NetLiquidation": 100000, "CashValue": 100000, "UnrealizedProfitLoss": 0}))
    (nt / "outgoing" / "MES 12-26 Sim101_position.txt").write_text("LONG;2;6000")
    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "journal_2026-12-02.jsonl").write_text(json.dumps(
        {"ts": "2026-12-02T15:00:00+00:00", "agent": "TITAN", "event": "review", "broker": "ninjatrader:Sim101",
         "data": {"verdict": "reject", "proposal": None, "reasons": ["Stop too tight"]}}) + "\n")
    (nt / "outgoing" / "tradebot_account_SimOther.json").write_text(json.dumps({"NetLiquidation": 5, "CashValue": 5}))
    cfg = tmp_path / "settings.yaml"
    import yaml
    cfg.write_text(yaml.safe_dump({"mode": "demo", "brokers": {"ninjatrader": {
        "enabled": True, "nt_folder": str(nt), "contracts": {"MES": "12-26"},
        "accounts": [{"name": "Sim101"}, {"name": "TDFY1", "live": True, "enabled": False}]}}}))
    dash = Dashboard(str(cfg), state_dir=str(logs))
    st = dash.state()
    by = {a["name"]: a for a in st["accounts"]}
    assert set(by) == {"Sim101", "TDFY1", "SimOther"}
    assert by["Sim101"]["status"] == "trading" and by["Sim101"]["positions"][0]["qty"] == 2
    assert by["TDFY1"]["status"] == "off" and by["SimOther"]["status"] == "watch only"
    # settings saved to overrides.yaml, settings.yaml untouched
    before = cfg.read_text()
    dash.save_settings({"risk": {"risk_per_trade_pct": 0.5}, "account_enabled": {"TDFY1": True}})
    assert cfg.read_text() == before and (tmp_path / "overrides.yaml").exists()
    assert dash.s.risk.risk_per_trade_pct == 0.5 and dash.configured["TDFY1"].enabled
    import pytest
    with pytest.raises(ValueError):
        dash.save_settings({"mode": "live", "confirm": "nope"})
    assert st["desk"]["TITAN"]["status"] == "reject" and "Stop too tight" in st["desk"]["TITAN"]["text"]


def test_pause_blocks_new_trades(settings, tmp_path, midday, monkeypatch):
    monkeypatch.chdir(tmp_path)
    PAUSE_FILE.write_text("x")
    broker = PaperBroker(50000)
    pipe = Pipeline(settings, SyntheticMarketData(), StaticNewsFeed(), StaticSentimentFeed(), [broker],
                    state_dir=str(tmp_path / "logs"), llm=LLM(enabled=False))
    pipe.run_once(midday)
    assert broker.brackets == {}
