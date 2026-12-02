"""Local web dashboard: `python -m tradebot.cli dashboard`, then open http://localhost:8000.

Runs separately from the bot. It reads the same files the bot writes (logs/), plus the
NinjaTrader bridge files, and offers Pause / Resume / Kill switch / Flatten buttons.
It only listens on 127.0.0.1, so only this computer can open it. It can close positions
(Flatten, Kill switch) but never opens new ones.
"""
from __future__ import annotations

import json
import logging
from datetime import date, datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from zoneinfo import ZoneInfo

from .agents import Titan
from .brokers.base import BrokerError
from .brokers.ninjatrader import NinjaTraderBroker
from .config import Settings
from .data import DataError
from .data.ninjatrader import NinjaTraderMarketData
from .instruments import get as get_instrument
from .models import AccountState
from .pipeline import KILL_FILE, PAUSE_FILE, desk_key, desk_settings

log = logging.getLogger("dashboard")
HTML = Path(__file__).with_name("dashboard.html")


class Dashboard:
    def __init__(self, settings: Settings, state_dir: str = "logs"):
        self.s = settings
        self.state_dir = Path(state_dir)
        self.tz = ZoneInfo(settings.timezone)
        nt = settings.brokers.ninjatrader
        self.accounts = []
        if nt.enabled:
            for a in nt.accounts:
                if not a.enabled:
                    continue
                # live_armed=False: this process can never place an order, only close positions.
                b = NinjaTraderBroker(a.live, False, a.name, nt.nt_folder, nt.contracts, bot_only=a.bot_only,
                                      risk_overrides=a.risk_overrides())
                self.accounts.append(b)
        self.data = NinjaTraderMarketData(nt.nt_folder, nt.contracts, settings.session.bar_minutes) if nt.enabled else None

    # -- helpers ----------------------------------------------------------------
    def _read_json(self, path: Path, default):
        try:
            return json.loads(path.read_text())
        except (OSError, ValueError):
            return default

    def _mark(self, symbol: str) -> float | None:
        if not self.data:
            return None
        try:
            bars = self.data.bars(symbol, self.s.session.bar_minutes, 1)
            return bars[-1].close if bars else None
        except DataError:
            return None

    def _trading_here(self, b: NinjaTraderBroker) -> bool:
        return self.s.mode == "live" or (self.s.mode == "demo" and not b.live)

    # -- state ------------------------------------------------------------------
    def account_view(self, b: NinjaTraderBroker) -> dict:
        key = desk_key(b)
        view: dict = {"name": b.account, "live": b.live, "active": self._trading_here(b),
                      "kind": "prop" if b.risk_overrides.get("prop") else ("live" if b.live else "sim")}
        try:
            equity, positions = b.snapshot()
        except BrokerError as e:
            view["error"] = str(e)
            return view
        details = self._read_json(b.outgoing / f"tradebot_account_{b.account}.json", {})
        st = self._read_json(self.state_dir / f"state_{key}.json", {})
        today = datetime.now(self.tz).date().isoformat()
        sod = st.get("start_of_day_equity", equity) if st.get("date") == today else equity
        trades_today = st.get("trades_today", 0) if st.get("date") == today else 0
        ds = desk_settings(self.s, b.risk_overrides)
        titan = Titan(ds)
        prop = ds.risk.prop
        peak = st.get("peak_intraday" if prop.trailing_type == "intraday" else "peak_eod", equity)
        acct = AccountState(equity=equity, start_of_day_equity=sod, peak_equity=peak,
                            trades_today=trades_today, positions=positions)
        drawdown_room = titan.drawdown_room(acct)
        pos_rows = []
        for p in positions:
            inst = get_instrument(p.symbol)
            mark = self._mark(p.symbol)
            unreal = None if mark is None else (mark - p.avg_price) / inst.tick_size * inst.tick_value * p.quantity
            pos_rows.append({"symbol": p.symbol, "qty": p.quantity, "avg": p.avg_price, "mark": mark,
                             "unrealized": unreal})
        orders = self._read_json(self.state_dir / f"orders_{key}.json", {}).get("brackets", [])
        working = [o for o in orders if o.get("status") in ("pending", "open")]
        view.update({
            "equity": equity,
            "cash": details.get("CashValue"),
            "open_pnl": details.get("UnrealizedProfitLoss"),
            "day_pnl": equity - sod,
            "trades_today": trades_today,
            "max_trades": ds.risk.max_trades_per_day,
            "daily_limit": titan.daily_loss_limit(acct),
            "daily_room": titan.daily_risk_remaining(acct),
            "drawdown_room": None if drawdown_room == float("inf") else drawdown_room,
            "drawdown_floor": titan.drawdown_floor(acct) if prop.enabled and prop.trailing_drawdown else None,
            "halted": titan.trading_halted(acct),
            "risk_per_trade_pct": ds.risk.risk_per_trade_pct,
            "positions": pos_rows,
            "working": working,
        })
        return view

    def journal(self, limit: int = 400) -> list[dict]:
        files = sorted(self.state_dir.glob("journal_*.jsonl"))[-2:]
        rows = []
        for f in files:
            try:
                rows += [json.loads(line) for line in f.read_text().splitlines() if line.strip()]
            except (OSError, ValueError):
                continue
        return rows[-limit:]

    @staticmethod
    def feed_row(r: dict) -> dict:
        """Turn one journal record into a readable feed row."""
        agent, ev, d = r.get("agent", ""), r.get("event", ""), r.get("data") or {}
        sym, status, text = d.get("symbol", ""), ev, ""
        if agent == "ATLAS":
            items = d.get("items", [])
            text = "Watchlist: " + (", ".join(f"{i['rank']}. {i['symbol']}" for i in items) or "nothing worth trading")
            status = "scan"
        elif agent == "VEGA":
            status = d.get("setup") or "no setup"
            text = d.get("reasoning", "")
        elif agent == "ORION":
            status = "blackout" if d.get("blackout") else d.get("net_bias", "neutral")
            text = d.get("blackout_reason") or d.get("summary", "")
        elif agent == "LUNA":
            status = f"hype {d.get('hype_risk', 'low')}"
            text = f"Crowd {d.get('mood', 'neutral')} ({d.get('mood_score', 0):+.2f}). {d.get('summary', '')}"
        elif agent == "NOVA" and ev == "draft":
            if not d:
                return {}
            status = "draft"
            text = f"{d.get('direction')} {d.get('symbol')} @ {d.get('entry')}, stop {d.get('stop')}, target {d.get('target')} (confidence {d.get('confidence')})"
        elif agent == "NOVA":
            status = d.get("action", "")
            plan = d.get("plan") or {}
            sym = plan.get("symbol", sym)
            text = d.get("reasoning", "")
        elif agent == "TITAN" and ev == "review":
            status = d.get("verdict", "")
            plan = d.get("proposal") or {}
            sym = plan.get("symbol", sym)
            extra = f" | x{plan.get('quantity')} risk ${d.get('risk_dollars', 0):,.2f} R:R {d.get('reward_risk')}" if plan else ""
            text = "; ".join(d.get("reasons", [])) + extra
        elif agent == "TITAN":
            status = ev
            text = d.get("reason", "")
        elif agent == "broker":
            status = "order placed" if d.get("ok") else "order failed"
            text = d.get("message") or d.get("error") or f"order {d.get('order_id')}"
        elif agent == "orders":
            status = ev
            text = d.get("message", "")
        return {"ts": r.get("ts"), "agent": agent, "account": r.get("broker", "").replace("ninjatrader:", ""),
                "symbol": sym, "status": status, "text": text}

    def state(self) -> dict:
        records = self.journal()
        feed = [row for row in (self.feed_row(r) for r in reversed(records)) if row][:150]
        desk: dict[str, dict] = {}
        for row in feed:
            desk.setdefault(row["agent"], row)
        history = []
        for b in self.accounts:
            for o in self._read_json(self.state_dir / f"orders_{desk_key(b)}.json", {}).get("brackets", []):
                history.append({**o, "account": b.account})
        history.sort(key=lambda o: o.get("placed_at", ""), reverse=True)
        return {
            "now": datetime.now(timezone.utc).isoformat(),
            "mode": self.s.mode,
            "paused": PAUSE_FILE.exists(),
            "killed": KILL_FILE.exists(),
            "accounts": [self.account_view(b) for b in self.accounts],
            "desk": {a: desk.get(a) for a in ("ATLAS", "VEGA", "ORION", "LUNA", "TITAN", "NOVA")},
            "feed": feed,
            "history": history,
            "settings": self.settings_view(),
        }

    def settings_view(self) -> dict:
        r, sess = self.s.risk, self.s.session
        accounts = []
        for b in self.accounts:
            ds = desk_settings(self.s, b.risk_overrides)
            p = ds.risk.prop
            accounts.append({"name": b.account, "live": b.live, "active": self._trading_here(b),
                             "risk_per_trade_pct": ds.risk.risk_per_trade_pct,
                             "daily_loss_limit_pct": ds.risk.daily_loss_limit_pct,
                             "prop": p.model_dump() if p.enabled else None})
        return {"mode": self.s.mode, "universe": self.s.universe, "data_source": self.s.data.source,
                "news_source": self.s.news.source,
                "session": {"first_entry": f"{sess.first_entry:%H:%M}", "last_entry": f"{sess.last_entry:%H:%M}",
                            "flatten_at": f"{sess.flatten_at:%H:%M}", "bar_minutes": sess.bar_minutes},
                "risk": {"risk_per_trade_pct": r.risk_per_trade_pct, "daily_loss_limit_pct": r.daily_loss_limit_pct,
                         "max_trades_per_day": r.max_trades_per_day, "max_open_positions": r.max_open_positions,
                         "max_contracts_per_trade": r.max_contracts_per_trade, "min_reward_risk": r.min_reward_risk},
                "accounts": accounts}

    # -- actions ----------------------------------------------------------------
    def pause(self) -> str:
        PAUSE_FILE.write_text(datetime.now(self.tz).isoformat())
        return "Paused: no new trades. Open trades keep their stop and target."

    def resume(self) -> str:
        PAUSE_FILE.unlink(missing_ok=True)
        KILL_FILE.unlink(missing_ok=True)
        return "Resumed: the bot may take new trades again."

    def kill(self) -> str:
        KILL_FILE.write_text(datetime.now(self.tz).isoformat())
        done = []
        for b in self.accounts:
            try:
                b.flatten_all()
                done.append(b.account)
            except BrokerError as e:
                log.error("flatten %s failed: %s", b.account, e)
        return f"Kill switch ON. Close-all sent to: {', '.join(done) or 'no accounts'}."

    def flatten(self, account: str, symbol: str) -> str:
        for b in self.accounts:
            if b.account == account:
                b.close_position(symbol)
                return f"Close sent for {symbol} on {account}."
        raise BrokerError(f"unknown account {account}")


def make_handler(dash: Dashboard):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):  # keep the console quiet
            pass

        def _send(self, code: int, body: bytes, ctype: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, code: int, obj) -> None:
            self._send(code, json.dumps(obj, default=str).encode(), "application/json")

        def do_GET(self):
            if self.path in ("/", "/index.html"):
                self._send(200, HTML.read_bytes(), "text/html; charset=utf-8")
            elif self.path == "/api/state":
                try:
                    self._json(200, dash.state())
                except Exception as e:  # never crash the page
                    log.exception("state failed")
                    self._json(500, {"error": str(e)})
            else:
                self._send(404, b"not found", "text/plain")

        def do_POST(self):
            # Same-origin only: blocks other websites from pressing buttons through your browser.
            origin = self.headers.get("Origin", "")
            host = self.headers.get("Host", "")
            if origin and origin.split("://", 1)[-1] != host:
                return self._json(403, {"error": "cross-site request refused"})
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length) or b"{}") if length else {}
            try:
                if self.path == "/api/pause":
                    msg = dash.pause()
                elif self.path == "/api/resume":
                    msg = dash.resume()
                elif self.path == "/api/kill":
                    msg = dash.kill()
                elif self.path == "/api/flatten":
                    msg = dash.flatten(str(body.get("account", "")), str(body.get("symbol", "")))
                else:
                    return self._json(404, {"error": "unknown action"})
                self._json(200, {"message": msg})
            except Exception as e:
                self._json(500, {"error": str(e)})

    return Handler


def serve(settings: Settings, port: int = 8000, open_browser: bool = True) -> None:
    dash = Dashboard(settings)
    server = ThreadingHTTPServer(("127.0.0.1", port), make_handler(dash))
    url = f"http://localhost:{port}"
    print(f"Dashboard running at {url}  (leave this window open; Ctrl+C to stop)")
    if open_browser:
        import webbrowser
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
