"""BTC scalp race bot for make.fun competition btc-race-4h-20261129-1500.

Strategy (v28, builder session 3): scale-in ladder dip-buy + per-lot take-profit.
  - Every minute, compare the close with the trailing 75-bar high. A dip of
    10 bp opens ladder level 0 (3 lots of $100); a dip of 20 bp opens level 1
    (4 lots of $100). One level per bar at most; a level fires once per
    episode. An episode resets when price recovers to within 4 bp of the
    trailing high, or 45 bars after the last buy.
  - A buy only fires while the close sits in the bottom 40% of the trailing
    60-bar range, so entries are low inside the local range.
  - Each lot sells when the close reaches its entry + 5 bp. Lots older than
    60 bars keep the same +5 bp target. No stop-loss, no max-hold, no
    trend-following exits: round trips are cheap only because dip entries
    fill below the trigger close and take-profit exits fill above it.
  - At most 10 lots of $100 are open at once (the $1,000 capital), buys are
    clipped to the cash on hand, and every order carries max_slippage_bps 100.
  - Deterministic: integer math only, no clock, no environment, no randomness.

Dev grade on the frozen 24 h window (local harness replicating the official
fill math): net PnL +$0.68, trades per 240-bar block [28, 23, 30, 28, 24, 31],
164 trades, max drawdown 1.8%.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYMBOL = "CBBTC"
BLOCK = 240

# Strategy parameters (graded on the dev window; see module docstring).
PARAMS = {
    "tp": 5, "lot": 100, "slots": 10, "cooldown": 2, "lb": 75,
    "ql": 60, "qfrac": 0.4, "reset": 4, "reset_bars": 45,
    "ladder": [(10, 3), (20, 4)],
    "stale": 60, "tp2": 5, "stale_loss": None, "tp_by_level": None,
}


def decide(i, closes, cash, lots, P):
    """Scale-in ladder dip-buy + per-lot TP + stale-lot TP decay.
    Ladder: P['ladder'] = [(dip_bp, burst), ...] vs trailing LB-bar high.
    A level fires once per episode; episode resets when price recovers to
    within P['reset'] bp of the trailing high. Optional bottom-quartile
    filter (P['ql'], P['qfrac']). Cash-aware, slot-capped, cooldown-gated.
    Diagnostics into P['_diag'][block] when present."""
    D = P.get("_diag")
    blk = i // BLOCK
    orders = []
    c = closes[i]
    # --- sells: per-lot TP (decays for stale lots); TP may vary by ladder level ---
    for lot in list(lots):
        tp = P["tp"]
        if P.get("tp_by_level") is not None and lot.get("tag") is not None:
            tp = P["tp_by_level"][lot["tag"]]
        if P.get("stale") and i - lot["bar"] >= P["stale"] and P.get("tp2") is not None:
            tp = P["tp2"]
        sell = c * 10000 >= lot["entry"] * (10000 + tp)
        if not sell and P.get("stale_loss"):
            age_bars, down_bp = P["stale_loss"]
            if i - lot["bar"] >= age_bars and c * 10000 <= lot["entry"] * (10000 - down_bp):
                sell = True
        if sell:
            orders.append({"side": "sell", "lot": lot, "qty": lot["qty"], "slip": 100})
    # --- buys ---
    lb = P["lb"]
    if i < lb or len(orders) > 12:
        return orders
    hi = max(closes[i - lb + 1:i + 1])
    # episode reset: price back near the trailing high, or long quiet stretch
    if c * 10000 > hi * (10000 - P.get("reset", 4)) or \
            i - P.get("_last_buy_bar", -10**9) > P.get("reset_bars", 90):
        P["_used_levels"] = set()
    if i - P.get("_last_buy_bar", -10**9) < P["cooldown"]:
        if D is not None:
            D[blk]["cool"] += 1
        return orders
    used = P.setdefault("_used_levels", set())
    lot_q = P["lot"] * 1_000_000
    for lvl, (dip, burst) in enumerate(P["ladder"]):
        if lvl in used:
            continue
        if c * 10000 > hi * (10000 - dip):
            continue
        if D is not None:
            D[blk]["trig"] += 1
        if P["ql"] > 0 and i >= P["ql"]:
            seg = closes[i - P["ql"] + 1:i + 1]
            lo, h2 = min(seg), max(seg)
            if c > lo + (h2 - lo) * P["qfrac"]:
                if D is not None:
                    D[blk]["filt"] += 1
                return orders
        free_slots = P["slots"] - len(lots) - sum(1 for o in orders if o["side"] == "buy")
        if free_slots <= 0:
            if D is not None:
                D[blk]["slot"] += 1
            return orders
        n = min(burst, free_slots, (cash - sum(o["notional"] for o in orders if o["side"] == "buy")) // lot_q)
        if n <= 0:
            if D is not None:
                D[blk]["cash"] += 1
            return orders
        for _ in range(n):
            orders.append({"side": "buy", "notional": lot_q, "slip": 100, "tag": lvl})
        used.add(lvl)
        P["_last_buy_bar"] = i
        break  # one level per bar; deeper levels fire on later bars as price falls
    return orders


class Bot:
    """Holds the running state: close history, open lots, order bookkeeping."""

    def __init__(self):
        self.closes = []
        self.lots = []          # {"entry": raw price, "qty": int, "bar": int, "tag": int}
        self.params = dict(PARAMS)
        self._next_id = 1
        self._pending_buy = {}  # client_id -> ladder level tag
        self._pending_sell = {}  # client_id -> lot dict

    def _cid(self, prefix):
        cid = "%s%d" % (prefix, self._next_id)
        self._next_id += 1
        return cid

    def on_batch(self, state, batch):
        for bar in batch["bars"]:
            if bar["symbol"] == SYMBOL:
                self.closes.append(int(bar["c"]))
        # Apply fills first: lots open/close exactly as the harness reports.
        for fill in batch.get("fills", []):
            if fill.get("symbol") != SYMBOL or fill.get("status") != "filled":
                self._pending_buy.pop(fill.get("client_id"), None)
                self._pending_sell.pop(fill.get("client_id"), None)
                continue
            cid = fill["client_id"]
            if fill["side"] == "buy":
                tag = self._pending_buy.pop(cid, None)
                self.lots.append({
                    "entry": int(fill["price"]),
                    "qty": int(fill["qty"]),
                    "bar": state.seq,
                    "tag": tag,
                })
            else:
                lot = self._pending_sell.pop(cid, None)
                if lot is not None and lot in self.lots:
                    lot["qty"] -= int(fill["qty"])
                    if lot["qty"] <= 0:
                        self.lots.remove(lot)
        if state.warming_up:
            return []
        i = state.seq
        if i >= len(self.closes):
            return []
        raw = decide(i, self.closes, state.cash, self.lots, self.params)
        out = []
        for o in raw:
            if o["side"] == "buy":
                cid = self._cid("b")
                self._pending_buy[cid] = o.get("tag")
                out.append({"side": "buy", "symbol": SYMBOL,
                            "notional_quote_units": o["notional"],
                            "max_slippage_bps": o["slip"], "client_id": cid})
            else:
                cid = self._cid("s")
                self._pending_sell[cid] = o["lot"]
                out.append({"side": "sell", "symbol": SYMBOL,
                            "qty": o["qty"],
                            "max_slippage_bps": o["slip"], "client_id": cid})
        return out


def main():
    bot = Bot()
    makefun_bars.run(bot.on_batch)


if __name__ == "__main__":
    main()
