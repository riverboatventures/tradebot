"""NinjaTrader 8 connector via the Automated Trading Interface (ATI).

How it works:
  * Orders: tradebot writes Order Instruction Files (OIF) into
    <NinjaTrader 8>/incoming/. NinjaTrader picks them up and places the orders.
  * Positions: NinjaTrader writes <instrument> <account>_position.txt into outgoing/.
  * Account balance: the TradebotBridge indicator (ninjatrader/TradebotBridge.cs)
    writes outgoing/tradebot_account_<account>.json every second. Without it TITAN
    can't see the balance, so this connector refuses to trade (fail closed).

Setup in NinjaTrader: Tools > Options > Automated trading interface > enable "AT Interface".
tradebot must run on the same Windows PC as NinjaTrader (or share the folder).
"""
from __future__ import annotations

import json
import logging
import os
import time
import uuid
from pathlib import Path

from ..models import OrderResult, Position, TradeProposal
from .base import Broker, BrokerError

log = logging.getLogger("ninjatrader")

STALE_AFTER_S = 30


class NinjaTraderBroker(Broker):
    name = "ninjatrader"

    def __init__(self, live: bool, live_armed: bool, account: str, nt_folder: str, contracts: dict[str, str],
                 bot_only: bool = True, risk_overrides: dict | None = None):
        super().__init__(live=live, live_armed=live_armed)
        self.account = account
        self.risk_overrides = risk_overrides or {}
        self.name = f"ninjatrader:{account}"
        self.bot_only = bot_only
        self.root = Path(nt_folder)
        self.incoming = self.root / "incoming"
        self.outgoing = self.root / "outgoing"
        self.contracts = contracts

    def nt_instrument(self, symbol: str) -> str:
        month = self.contracts.get(symbol)
        if not month:
            raise BrokerError(f"No contract month configured for {symbol} (brokers.ninjatrader.contracts)")
        return f"{symbol} {month}"

    def connect(self) -> None:
        if not self.incoming.is_dir():
            raise BrokerError(f"NinjaTrader incoming folder not found: {self.incoming}. "
                              "Is NinjaTrader installed and ATI enabled?")
        self.snapshot()  # verifies the bridge indicator is running
        log.info("Connected to NinjaTrader account %s%s", self.account, " (LIVE)" if self.live else "")

    def _write_oif(self, lines: list[str]) -> None:
        name = f"oif{uuid.uuid4().hex[:12]}.txt"
        tmp = self.incoming / (name + ".tmp")
        tmp.write_text("\n".join(lines) + "\n")
        os.replace(tmp, self.incoming / name)  # atomic: NT never sees a half-written file

    def snapshot(self) -> tuple[float, list[Position]]:
        f = self.outgoing / f"tradebot_account_{self.account}.json"
        if not f.exists():
            raise BrokerError(f"{f.name} missing. Add the TradebotBridge indicator to a 5 Minute chart in NinjaTrader.")
        if time.time() - f.stat().st_mtime > STALE_AFTER_S:
            raise BrokerError(f"{f.name} is stale (>{STALE_AFTER_S}s). Is NinjaTrader running and connected?")
        data = json.loads(f.read_text())
        equity = float(data["NetLiquidation"])
        positions = []
        for sym in self.contracts:
            pf = self.outgoing / f"{self.nt_instrument(sym)} {self.account}_position.txt"
            if not pf.exists():
                continue
            parts = pf.read_text().strip().split(";")  # e.g. LONG;2;6012.25 / FLAT;0;0
            if len(parts) >= 3 and parts[0] in ("LONG", "SHORT") and int(parts[1]):
                qty = int(parts[1]) * (1 if parts[0] == "LONG" else -1)
                positions.append(Position(symbol=sym, quantity=qty, avg_price=float(parts[2])))
        return equity, positions

    def _place_bracket(self, plan: TradeProposal) -> OrderResult:
        inst = self.nt_instrument(plan.symbol)
        entry, exit_ = ("BUY", "SELL") if plan.direction == "long" else ("SELL", "BUY")
        oco = f"tb{uuid.uuid4().hex[:10]}"
        q = plan.quantity
        # PLACE;ACCOUNT;INSTRUMENT;ACTION;QTY;ORDER TYPE;LIMIT;STOP;TIF;OCO ID;ORDER ID;STRATEGY;STRATEGY ID
        self._write_oif([
            f"PLACE;{self.account};{inst};{entry};{q};MARKET;0;0;DAY;;{oco}E;;",
            f"PLACE;{self.account};{inst};{exit_};{q};STOPMARKET;0;{plan.stop};DAY;{oco};{oco}S;;",
            f"PLACE;{self.account};{inst};{exit_};{q};LIMIT;{plan.target};0;DAY;{oco};{oco}T;;",
        ])
        return OrderResult(ok=True, broker=self.name, order_id=f"{oco}E", stop_id=f"{oco}S", target_id=f"{oco}T",
                           message="OIF submitted; fill and stop are verified by the order tracker")

    # NinjaTrader writes outgoing/<ORDER ID>.txt containing "<STATE>;<FILLED QTY>;<AVG PRICE>".
    WORKING = {"ACCEPTED", "WORKING", "TRIGGERPENDING", "SUBMITTED", "CHANGEPENDING", "CHANGESUBMITTED",
               "INITIALIZED"}

    def order_fill(self, order_id: str) -> tuple[str, int, float | None]:
        """(state, filled qty, average fill price) from NinjaTrader's order state file."""
        if not order_id:
            return "", 0, None
        candidates = [self.outgoing / f"{order_id}.txt", *self.outgoing.glob(f"*_{order_id}.txt")]
        for f in candidates:
            if f.exists():
                parts = f.read_text().strip().split(";")
                filled = int(float(parts[1])) if len(parts) > 1 and parts[1] else 0
                try:
                    price = float(parts[2]) if len(parts) > 2 and float(parts[2]) else None
                except ValueError:
                    price = None
                return parts[0].strip().upper().replace(" ", ""), filled, price
        return "", 0, None

    def order_state(self, order_id: str) -> tuple[str, int]:
        state, filled, _ = self.order_fill(order_id)
        return state, filled

    def bracket_status(self, bracket):
        from ..orders import BracketStatus
        entry_state, _, entry_px = self.order_fill(bracket.entry_id)
        entry = {"FILLED": "filled", "REJECTED": "rejected", "CANCELLED": "cancelled",
                 "CANCELED": "cancelled", "": "unknown"}.get(entry_state, "pending")
        stop_state, _, stop_px = self.order_fill(bracket.stop_id or "")
        target_state, _, target_px = self.order_fill(bracket.target_id or "")
        return BracketStatus(entry=entry, stop_working=stop_state in self.WORKING,
                             target_working=target_state in self.WORKING,
                             entry_price=entry_px if entry_state == "FILLED" else None,
                             stop_filled_price=stop_px if stop_state == "FILLED" else None,
                             target_filled_price=target_px if target_state == "FILLED" else None)

    def cancel_order(self, order_id: str) -> None:
        # CANCEL;;;;;;;;;;<ORDER ID>;;
        self._write_oif([f"CANCEL;;;;;;;;;;{order_id};;"])

    def close_position(self, symbol: str) -> None:
        self._write_oif([f"CLOSEPOSITION;{self.account};{self.nt_instrument(symbol)};DAY"])

    def flatten_all(self) -> None:
        # CLOSEPOSITION cancels working orders and closes the position for THIS account only.
        # (FLATTENEVERYTHING would hit every account in NinjaTrader, including ones the bot doesn't own.)
        self._write_oif([f"CLOSEPOSITION;{self.account};{self.nt_instrument(s)};DAY" for s in self.contracts])
