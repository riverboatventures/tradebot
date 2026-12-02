"""Local web dashboard: `python -m tradebot.cli dashboard`, then open http://localhost:8000.

Runs separately from the bot. It reads the same files the bot writes (logs/), plus the
NinjaTrader bridge files. Tabs: Dashboard, Setup, Trade history, Settings.
It only listens on 127.0.0.1, so only this computer can open it. It can close positions
(Flatten, Kill switch) and send a 1-contract test trade to a SIM account, but it never
opens trades on live or prop accounts.

Settings changed here are saved to config/overrides.yaml (settings.yaml is left untouched);
the running bot notices the change and reloads by itself.
"""
from __future__ import annotations

import calendar
import copy
import json
import logging
import os
import time
from datetime import date, datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml

from .agents import Titan
from .brokers.base import BrokerError
from .brokers.ninjatrader import NinjaTraderBroker
from .config import (LIVE_ARM_VALUE, NinjaTraderAccountCfg, Settings, apply_overrides, load_overrides,
                     load_settings, overrides_path)
from .data import DataError
from .data.ninjatrader import NinjaTraderMarketData
from .instruments import INSTRUMENTS
from .instruments import get as get_instrument
from .models import AccountState, TradeProposal
from .pipeline import KILL_FILE, PAUSE_FILE, desk_key, desk_settings

log = logging.getLogger("dashboard")
HTML = Path(__file__).with_name("dashboard.html")
LIVE_PHRASE = "I understand this trades real money"
FRESH_S = 30          # account files must be newer than this
BARS_FRESH_S = 120    # price files must be newer than this
BOT_ALIVE_S = 180     # bot writes its state every cycle (60 s)


class Dashboard:
    def __init__(self, settings_path: str = "config/settings.yaml", state_dir: str = "logs"):
        self.settings_path = settings_path
        self.state_dir = Path(state_dir)
        self.reload()

    # -- setup ------------------------------------------------------------------
    def reload(self) -> None:
        self.s: Settings = load_settings(self.settings_path)
        self.tz = ZoneInfo(self.s.timezone)
        nt = self.s.brokers.ninjatrader
        self.nt_root = Path(nt.nt_folder) if nt.nt_folder else None
        self.configured: dict[str, NinjaTraderAccountCfg] = {a.name: a for a in nt.accounts} if nt.enabled else {}
        self.data = NinjaTraderMarketData(nt.nt_folder, nt.contracts, self.s.session.bar_minutes) if self.nt_root else None

    def _broker(self, name: str) -> NinjaTraderBroker:
        nt = self.s.brokers.ninjatrader
        cfg = self.configured.get(name)
        # live_armed=False: this process can never place a live/prop order, only close positions.
        if cfg:
            return NinjaTraderBroker(cfg.live, False, name, nt.nt_folder, nt.contracts, bot_only=cfg.bot_only,
                                     risk_overrides=cfg.risk_overrides())
        return NinjaTraderBroker(True, False, name, nt.nt_folder, nt.contracts, bot_only=False)

    def discovered_accounts(self) -> list[str]:
        """Every account NinjaTrader reports through the bridge, plus every account in the settings."""
        names = list(self.configured)
        if self.nt_root:
            for f in sorted((self.nt_root / "outgoing").glob("tradebot_account_*.json")):
                n = f.stem.removeprefix("tradebot_account_")
                if n not in names:
                    names.append(n)
        return names

    def _role(self, name: str) -> tuple[str, str, bool]:
        """(kind, status label, traded now) for an account."""
        cfg = self.configured.get(name)
        if not cfg:
            return "other", "watch only", False
        kind = "prop" if cfg.prop else ("live" if cfg.live else "sim")
        if not cfg.enabled:
            return kind, "off", False
        traded = self.s.mode == "live" or (self.s.mode == "demo" and not cfg.live)
        return kind, "trading" if traded else f"not traded in {self.s.mode} mode", traded

    # -- helpers ----------------------------------------------------------------
    @staticmethod
    def _read_json(path: Path, default):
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

    # -- dashboard tab ----------------------------------------------------------
    def account_view(self, name: str) -> dict:
        kind, status, traded = self._role(name)
        b = self._broker(name)
        view: dict = {"name": name, "kind": kind, "status": status, "traded": traded,
                      "configured": name in self.configured}
        try:
            equity, positions = b.snapshot()
        except BrokerError as e:
            view["error"] = str(e)
            return view
        details = self._read_json(b.outgoing / f"tradebot_account_{name}.json", {})
        pos_rows = []
        for p in positions:
            inst = get_instrument(p.symbol)
            mark = self._mark(p.symbol)
            unreal = None if mark is None else (mark - p.avg_price) / inst.tick_size * inst.tick_value * p.quantity
            pos_rows.append({"symbol": p.symbol, "qty": p.quantity, "avg": p.avg_price, "mark": mark, "unrealized": unreal})
        view.update({"equity": equity, "cash": details.get("CashValue"), "open_pnl": details.get("UnrealizedProfitLoss"),
                     "realized_pnl": details.get("RealizedProfitLoss"), "positions": pos_rows, "working": []})
        if name not in self.configured:
            view["day_pnl"] = details.get("RealizedProfitLoss")
            return view
        key = desk_key(b)
        st = self._read_json(self.state_dir / f"state_{key}.json", {})
        today = datetime.now(self.tz).date().isoformat()
        sod = st.get("start_of_day_equity", equity) if st.get("date") == today else equity
        trades_today = st.get("trades_today", 0) if st.get("date") == today else 0
        ds = desk_settings(self.s, b.risk_overrides)
        titan, prop = Titan(ds), ds.risk.prop
        peak = st.get("peak_intraday" if prop.trailing_type == "intraday" else "peak_eod", equity)
        acct = AccountState(equity=equity, start_of_day_equity=sod, peak_equity=peak, trades_today=trades_today,
                            positions=positions)
        room = titan.drawdown_room(acct)
        orders = self._read_json(self.state_dir / f"orders_{key}.json", {}).get("brackets", [])
        view.update({
            "day_pnl": equity - sod, "trades_today": trades_today, "max_trades": ds.risk.max_trades_per_day,
            "daily_limit": titan.daily_loss_limit(acct), "daily_room": titan.daily_risk_remaining(acct),
            "drawdown_room": None if room == float("inf") else room,
            "drawdown_floor": titan.drawdown_floor(acct) if prop.enabled and prop.trailing_drawdown else None,
            "profit_target": (prop.starting_balance + prop.profit_target) if prop.enabled and prop.profit_target and prop.starting_balance else None,
            "halted": titan.trading_halted(acct), "risk_per_trade_pct": ds.risk.risk_per_trade_pct,
            "working": [o for o in orders if o.get("status") in ("pending", "open")],
        })
        return view

    def journal(self, limit: int = 400) -> list[dict]:
        rows = []
        for f in sorted(self.state_dir.glob("journal_*.jsonl"))[-2:]:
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
            status, text = d.get("setup") or "no setup", d.get("reasoning", "")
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
            text = (f"{d.get('direction')} {d.get('symbol')} @ {d.get('entry')}, stop {d.get('stop')}, "
                    f"target {d.get('target')} (confidence {d.get('confidence')})")
        elif agent == "NOVA":
            plan = d.get("plan") or {}
            status, sym, text = d.get("action", ""), plan.get("symbol", sym), d.get("reasoning", "")
        elif agent == "TITAN" and ev == "review":
            plan = d.get("proposal") or {}
            status, sym = d.get("verdict", ""), plan.get("symbol", sym)
            extra = f" | x{plan.get('quantity')} risk ${d.get('risk_dollars', 0):,.2f} R:R {d.get('reward_risk')}" if plan else ""
            text = "; ".join(d.get("reasons", [])) + extra
        elif agent == "TITAN":
            status, text = ev, d.get("reason", "")
        elif agent == "broker":
            status = "order placed" if d.get("ok") else "order failed"
            text = d.get("message") or d.get("error") or f"order {d.get('order_id')}"
        elif agent in ("orders", "dashboard"):
            status, text = ev, d.get("message", "")
            if ev == "exit":
                parts = text.split()
                sym = parts[2] if len(parts) > 2 else sym
        row = {"ts": r.get("ts"), "agent": agent, "account": (r.get("broker") or "").replace("ninjatrader:", ""),
               "symbol": sym, "status": status, "text": text}
        # Structured details the trading-floor animation uses
        if agent == "NOVA" and ev == "draft":
            row["plan"] = {k: d.get(k) for k in ("symbol", "direction", "entry", "stop", "target", "confidence")}
        elif agent == "NOVA":
            row["plan"] = d.get("plan")
        elif agent == "TITAN" and ev == "review":
            row["plan"] = d.get("proposal")
            row["risk"] = d.get("risk_dollars")
        elif agent == "ATLAS":
            row["symbols"] = [i["symbol"] for i in d.get("items", [])]
        return row

    def state(self) -> dict:
        self.reload()
        feed = [row for row in (self.feed_row(r) for r in reversed(self.journal())) if row][:150]
        desk: dict[str, dict] = {}
        for row in feed:
            desk.setdefault(row["agent"], row)
        accounts = [self.account_view(n) for n in self.discovered_accounts()]
        order = {"trading": 0}
        accounts.sort(key=lambda a: (order.get(a["status"], 1 if a["configured"] else 2), a["name"]))
        history = []
        for n, cfg in self.configured.items():
            for o in self._read_json(self.state_dir / f"orders_{desk_key(self._broker(n))}.json", {}).get("brackets", []):
                history.append({**o, "account": n})
        history.sort(key=lambda o: o.get("placed_at", ""), reverse=True)
        return {
            "now": datetime.now(timezone.utc).isoformat(), "mode": self.s.mode,
            "paused": PAUSE_FILE.exists(), "killed": KILL_FILE.exists(),
            "halted": any(a.get("halted") and a["traded"] for a in accounts),
            "accounts": accounts,
            "desk": {a: desk.get(a) for a in ("ATLAS", "VEGA", "ORION", "LUNA", "TITAN", "NOVA")},
            "feed": feed, "history": history, "marks": self.marks(),
        }

    # -- results tab ------------------------------------------------------------
    def results(self) -> dict:
        self.reload()
        sources = []
        bot = []
        for n in self.configured:
            for o in self._read_json(self.state_dir / f"orders_{desk_key(self._broker(n))}.json", {}).get("brackets", []):
                if o.get("status") == "closed" and o.get("pnl") is not None:
                    bot.append({**o, "account": n})
        sources.append({"id": "bot", "label": "Bot accounts (real fills)", "trades": bot})
        for f in sorted((self.state_dir / "backtests").glob("backtest_*.json"), reverse=True)[:20]:
            d = self._read_json(f, None)
            if d:
                sources.append({"id": f.stem, "label": f"Backtest · {d.get('label', '')} · {d.get('created', '')[:10]}",
                                "trades": d.get("trades", [])})
        return {"sources": sources}

    def marks(self) -> list[dict]:
        """Last price and % change over the loaded bars, for the ticker tape."""
        rows = []
        if not self.data:
            return rows
        for sym in self.s.universe:
            if sym not in INSTRUMENTS or (not INSTRUMENTS[sym].micro and not self.s.risk.allow_full_size):
                continue
            try:
                bars = self.data.bars(sym, self.s.session.bar_minutes, 78)
            except DataError:
                continue
            if bars:
                first, last = bars[0].open, bars[-1].close
                rows.append({"symbol": sym, "last": last, "chg": (last - first) / first * 100 if first else 0})
        return rows

    # -- setup tab --------------------------------------------------------------
    @staticmethod
    def _roll_date(month_code: str) -> date | None:
        """Equity index futures expire the 3rd Friday of the month; volume rolls ~8 days before."""
        try:
            mm, yy = month_code.split("-")
            y, m = 2000 + int(yy), int(mm)
        except ValueError:
            return None
        fridays = [d for d in range(1, 22) if calendar.weekday(y, m, d) == calendar.FRIDAY]
        return date(y, m, fridays[2]) - timedelta(days=8)

    def setup(self) -> dict:
        self.reload()
        now = time.time()
        steps = []
        out = self.nt_root / "outgoing" if self.nt_root else None

        # 1. NinjaTrader bridge
        acct_files = sorted(out.glob("tradebot_account_*.json")) if out and out.is_dir() else []
        fresh = [f.stem.removeprefix("tradebot_account_") for f in acct_files if now - f.stat().st_mtime < FRESH_S]
        if not self.nt_root or not self.nt_root.is_dir():
            detail, ok = f"NinjaTrader folder not found: {self.s.brokers.ninjatrader.nt_folder or '(not set)'}. Set nt_folder in settings.yaml.", False
        elif fresh:
            detail, ok = f"Bridge running. Accounts seen: {', '.join(fresh)}.", True
        else:
            detail, ok = ("No fresh account files. Open NinjaTrader, log in, and keep a chart with the "
                          "TradebotBridge indicator open."), False
        steps.append({"title": "NinjaTrader bridge running", "done": ok, "detail": detail})

        # 2. Prices
        scan = [s for s in self.s.universe if s in INSTRUMENTS and (INSTRUMENTS[s].micro or self.s.risk.allow_full_size)]
        stale = []
        for sym in scan:
            month = self.s.brokers.ninjatrader.contracts.get(sym, "")
            f = out / f"tradebot_bars_{sym}_{month}_{self.s.session.bar_minutes}.csv" if out else None
            if not f or not f.exists() or now - f.stat().st_mtime > BARS_FRESH_S:
                stale.append(f"{sym} {month}".strip())
        steps.append({"title": "Live prices arriving", "done": bool(scan) and not stale,
                      "detail": ("All markets updating: " + ", ".join(scan)) if not stale else
                      (f"Not updating: {', '.join(stale)}. Normal when the market is closed; otherwise check the "
                       "chart with TradebotBridge and its 'Other instruments' list.")})

        # 3. Settings
        problems = []
        if self.s.data.source != "ninjatrader":
            problems.append("data source is 'synthetic' (fake prices)")
        if self.s.mode == "paper":
            problems.append("mode is 'paper' (simulated inside the bot; switch to demo on the Settings tab)")
        for n, c in self.configured.items():
            if c.enabled and n.startswith("YOUR-"):
                problems.append(f"account name '{n}' is still a placeholder")
        steps.append({"title": "Settings filled in", "done": not problems,
                      "detail": "Settings look right." if not problems else "; ".join(problems).capitalize() + "."})

        # 4. Test trade (sim only)
        sims = [n for n, c in self.configured.items() if not c.live]
        steps.append({"title": "Send a test trade (sim account)", "done": None, "test_accounts": sims,
                      "detail": "Buys 1 MES on a sim account with a stop and target, then closes it 5 seconds later. "
                                "Proves orders really reach NinjaTrader. Only works while the market is open."})

        # 5. Bot running
        states = list(self.state_dir.glob("state_*.json"))
        newest = max((p.stat().st_mtime for p in states), default=0)
        alive = now - newest < BOT_ALIVE_S
        steps.append({"title": "Bot running", "done": alive,
                      "detail": "The bot checked in " + (f"{int(now - newest)} s ago." if alive else
                                ("never." if not states else f"{int((now - newest) / 60)} min ago.")) +
                      ("" if alive else " Start it in a Command Prompt from the tradebot folder: python -m tradebot.cli run")})

        # 6. Contract months
        today = datetime.now(self.tz).date()
        rolls = []
        for sym, month in sorted(self.s.brokers.ninjatrader.contracts.items()):
            if sym not in scan:
                continue
            note = ""
            if INSTRUMENTS[sym].group == "equity_index":
                rd = self._roll_date(month)
                if rd and today >= rd:
                    note = f" · ROLL NOW (since {rd:%b %d})"
                elif rd and today >= rd - timedelta(days=5):
                    note = f" · roll on {rd:%b %d}"
            rolls.append(f"{sym} {month}{note}")
        due = [r for r in rolls if "ROLL NOW" in r]
        steps.append({"title": "Contract months current", "done": not due,
                      "detail": "; ".join(rolls) + (". Update them on the Settings tab, on the chart, and in the "
                                                     "TradebotBridge indicator's 'Other instruments'." if due else ".")})

        # 7. Going live
        armed = os.environ.get("TRADEBOT_LIVE_ARMED") == LIVE_ARM_VALUE
        notes = []
        for n, c in self.configured.items():
            if not c.live or not c.enabled:
                continue
            try:
                eq, _ = self._broker(n).snapshot()
            except BrokerError:
                continue
            ds = desk_settings(self.s, c.risk_overrides())
            budget = eq * ds.risk.risk_per_trade_pct / 100
            if budget < 10:
                notes.append(f"{n}: ${eq:,.2f} balance allows ${budget:,.2f} risk per trade, too small for even 1 "
                             "micro contract, so TITAN will reject every trade")
        detail = ("Live trading is unlocked on this computer." if armed else
                  "Live trading is locked. To unlock it, add TRADEBOT_LIVE_ARMED=yes-real-money to the .env file "
                  "in the tradebot folder, restart the bot and this dashboard, then switch mode on the Settings tab.")
        if notes:
            detail += " Note: " + "; ".join(notes) + "."
        steps.append({"title": "Going live (after a good run on sim)", "done": self.s.mode == "live" and armed,
                      "detail": detail})
        return {"steps": steps}

    def test_order(self, account: str) -> dict:
        self.reload()
        cfg = self.configured.get(account)
        if not cfg or cfg.live:
            return {"status": "rejected", "reason": "Test trades are only allowed on sim accounts."}
        b = self._broker(account)
        try:
            _, positions = b.snapshot()
        except BrokerError as e:
            return {"status": "rejected", "reason": str(e)}
        if any(p.symbol == "MES" for p in positions):
            return {"status": "rejected", "reason": f"{account} already has an MES position."}
        price = self._mark("MES")
        if price is None:
            return {"status": "rejected", "reason": "No live MES price (is the market open and TradebotBridge running?)."}
        inst = get_instrument("MES")
        plan = TradeProposal(symbol="MES", direction="long", entry=price, stop=inst.round_price(price - 20 * inst.tick_size),
                             target=inst.round_price(price + 40 * inst.tick_size), quantity=1, confidence=1.0,
                             thesis="dashboard test trade")
        res = b.place_bracket(plan)
        time.sleep(5)
        entry_state, _ = b.order_state(res.order_id or "")
        stop_state, _ = b.order_state(res.stop_id or "")
        b.close_position("MES")
        filled = entry_state == "FILLED"
        reason = (f"Entry {entry_state or 'no response'}, stop {stop_state or 'no response'}. Position closed again."
                  if filled else
                  f"NinjaTrader didn't confirm the fill (entry: {entry_state or 'no response'}). Check that AT Interface is "
                  "enabled and the market is open. A close was sent just in case.")
        return {"status": "accepted" if filled else "rejected", "reason": reason}

    # -- settings tab -----------------------------------------------------------
    def settings_view(self) -> dict:
        self.reload()
        r, sess, nt = self.s.risk, self.s.session, self.s.brokers.ninjatrader
        markets = []
        for sym, inst in INSTRUMENTS.items():
            markets.append({"symbol": sym, "name": inst.name, "micro": inst.micro, "on": sym in self.s.universe,
                            "blocked": not inst.micro and not r.allow_full_size})
        accounts = []
        for n, c in self.configured.items():
            ds = desk_settings(self.s, c.risk_overrides())
            p = ds.risk.prop
            accounts.append({"name": n, "enabled": c.enabled, "kind": "prop" if c.prop else ("live" if c.live else "sim"),
                             "placeholder": n.startswith("YOUR-"), "risk_per_trade_pct": ds.risk.risk_per_trade_pct,
                             "prop": p.model_dump() if p.enabled else None})
        return {
            "mode": self.s.mode, "live_allowed": os.environ.get("TRADEBOT_LIVE_ARMED") == LIVE_ARM_VALUE,
            "live_phrase": LIVE_PHRASE, "markets": markets, "accounts": accounts,
            "risk": {k: getattr(r, k) for k in ("risk_per_trade_pct", "daily_loss_limit_pct", "max_trades_per_day",
                                                 "max_open_positions", "max_contracts_per_trade", "min_reward_risk",
                                                 "allow_full_size")},
            "session": {"first_entry": f"{sess.first_entry:%H:%M}", "last_entry": f"{sess.last_entry:%H:%M}",
                        "flatten_at": f"{sess.flatten_at:%H:%M}"},
            "contracts": dict(nt.contracts),
            "overrides_file": str(overrides_path(self.settings_path)),
        }

    def save_settings(self, patch: dict) -> str:
        ov = copy.deepcopy(load_overrides(self.settings_path))
        if "mode" in patch:
            mode = patch["mode"]
            if mode not in ("paper", "demo", "live"):
                raise ValueError("mode must be paper, demo or live")
            if mode == "live":
                if os.environ.get("TRADEBOT_LIVE_ARMED") != LIVE_ARM_VALUE:
                    raise ValueError("Live trading is locked on this computer (TRADEBOT_LIVE_ARMED isn't set).")
                if patch.get("confirm") != LIVE_PHRASE:
                    raise ValueError(f'Type "{LIVE_PHRASE}" exactly to switch to live.')
            ov["mode"] = mode
        if "universe" in patch:
            ov["universe"] = [s for s in patch["universe"] if s in INSTRUMENTS]
        if "risk" in patch:
            allowed = {"risk_per_trade_pct", "daily_loss_limit_pct", "max_trades_per_day", "max_open_positions",
                       "max_contracts_per_trade", "min_reward_risk", "allow_full_size"}
            ov.setdefault("risk", {}).update({k: v for k, v in patch["risk"].items() if k in allowed})
        if "session" in patch:
            ov.setdefault("session", {}).update({k: v for k, v in patch["session"].items()
                                                 if k in ("first_entry", "last_entry", "flatten_at")})
        if "contracts" in patch:
            ov["contracts"] = {str(k).upper(): str(v) for k, v in patch["contracts"].items() if str(k).upper() in INSTRUMENTS}
        if "account_enabled" in patch:
            for name, on in patch["account_enabled"].items():
                cfg = self.configured.get(name)
                if cfg and on and name.startswith("YOUR-"):
                    raise ValueError(f"'{name}' is a placeholder. Put the real account name in settings.yaml first.")
                ov.setdefault("account_enabled", {})[name] = bool(on)
        # Validate the result before saving anything
        base = yaml.safe_load(Path(self.settings_path).read_text()) or {}
        Settings.model_validate(apply_overrides(base, copy.deepcopy(ov)))
        overrides_path(self.settings_path).write_text(
            "# Saved by the TradeBot dashboard. These values override settings.yaml.\n"
            "# Delete this file to go back to settings.yaml as written.\n" + yaml.safe_dump(ov, sort_keys=False))
        self.reload()
        return "Settings saved. The running bot picks them up within a minute."

    # -- actions ----------------------------------------------------------------
    def pause(self) -> str:
        PAUSE_FILE.write_text(datetime.now(self.tz).isoformat())
        return "Paused: no new trades. Open trades keep their stop and target."

    def resume(self) -> str:
        PAUSE_FILE.unlink(missing_ok=True)
        KILL_FILE.unlink(missing_ok=True)
        return "Resumed: the bot may take new trades again."

    def kill(self, flatten: bool = True) -> str:
        if not flatten:
            PAUSE_FILE.write_text(datetime.now(self.tz).isoformat())
            return "Bot stopped (paused). Open positions were left alone with their stop and target."
        KILL_FILE.write_text(datetime.now(self.tz).isoformat())
        done = []
        for n, c in self.configured.items():
            if not c.enabled:
                continue  # accounts the bot doesn't trade are left alone
            try:
                self._broker(n).flatten_all()
                done.append(n)
            except BrokerError as e:
                log.error("flatten %s failed: %s", n, e)
        return f"Kill switch ON. Close-all sent to: {', '.join(done) or 'no accounts'}."

    def flatten(self, account: str, symbol: str) -> str:
        if account not in self.discovered_accounts():
            raise BrokerError(f"unknown account {account}")
        self._broker(account).close_position(symbol)
        return f"Close sent for {symbol} on {account}."


def make_handler(dash: Dashboard):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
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
            routes = {"/api/state": dash.state, "/api/setup": dash.setup, "/api/settings": dash.settings_view,
                      "/api/results": dash.results}
            if self.path in ("/", "/index.html"):
                self._send(200, HTML.read_bytes(), "text/html; charset=utf-8")
            elif self.path in routes:
                try:
                    self._json(200, routes[self.path]())
                except Exception as e:  # never crash the page
                    log.exception("%s failed", self.path)
                    self._json(500, {"error": str(e)})
            else:
                self._send(404, b"not found", "text/plain")

        def do_POST(self):
            # Same-origin only: blocks other websites from pressing buttons through your browser.
            origin, host = self.headers.get("Origin", ""), self.headers.get("Host", "")
            if origin and origin.split("://", 1)[-1] != host:
                return self._json(403, {"error": "cross-site request refused"})
            length = int(self.headers.get("Content-Length") or 0)
            try:
                body = json.loads(self.rfile.read(length) or b"{}") if length else {}
            except ValueError:
                return self._json(400, {"error": "bad request"})
            try:
                if self.path == "/api/pause":
                    return self._json(200, {"message": dash.pause()})
                if self.path == "/api/resume":
                    return self._json(200, {"message": dash.resume()})
                if self.path == "/api/kill":
                    return self._json(200, {"message": dash.kill(bool(body.get("flatten", True)))})
                if self.path == "/api/flatten":
                    return self._json(200, {"message": dash.flatten(str(body.get("account", "")), str(body.get("symbol", "")))})
                if self.path == "/api/settings":
                    return self._json(200, {"message": dash.save_settings(body)})
                if self.path == "/api/test-order":
                    return self._json(200, dash.test_order(str(body.get("account", ""))))
                self._json(404, {"error": "unknown action"})
            except Exception as e:
                self._json(400, {"error": str(e)})

    return Handler


def serve(settings_path: str = "config/settings.yaml", port: int = 8000, open_browser: bool = True) -> None:
    dash = Dashboard(settings_path)
    for p in (port, port + 1, port + 2):
        try:
            server = ThreadingHTTPServer(("127.0.0.1", p), make_handler(dash))
            break
        except OSError:
            continue
    else:
        raise SystemExit(f"Ports {port}-{port + 2} are all in use. Try: python -m tradebot.cli dashboard --port 8050")
    url = f"http://localhost:{server.server_port}"
    print(f"Dashboard running at {url}  (leave this window open; Ctrl+C to stop)")
    if open_browser:
        import webbrowser
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
