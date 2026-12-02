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
    s = Settings.model_validate({"mode": "demo", "brokers": {"ninjatrader": {
        "enabled": True, "nt_folder": str(nt), "contracts": {"MES": "12-26"}, "accounts": [{"name": "Sim101"}]}}})
    st = Dashboard(s, state_dir=str(logs)).state()
    (acct,) = st["accounts"]
    assert acct["equity"] == 100000 and acct["active"] and acct["positions"][0]["qty"] == 2
    assert st["desk"]["TITAN"]["status"] == "reject" and "Stop too tight" in st["desk"]["TITAN"]["text"]


def test_pause_blocks_new_trades(settings, tmp_path, midday, monkeypatch):
    monkeypatch.chdir(tmp_path)
    PAUSE_FILE.write_text("x")
    broker = PaperBroker(50000)
    pipe = Pipeline(settings, SyntheticMarketData(), StaticNewsFeed(), StaticSentimentFeed(), [broker],
                    state_dir=str(tmp_path / "logs"), llm=LLM(enabled=False))
    pipe.run_once(midday)
    assert broker.brackets == {}
