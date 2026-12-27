"""Hourly SOL/USDC paper-trading bot (agent-fun/bars-replay/v1, stdlib only).

Strategy -- "seed, then rotate between dip-buying and momentum":
  * Bar 0: seed a small equal basket (3% of equity in every symbol). This keeps
    some upside if the window rips immediately and guarantees trade count.
  * Every 6 bars from bar 12, recompute a target portfolio from scratch:
      - Momentum sleeve: if the median 18h return across the universe is
        above +1.5% (a broad uptrend), hold the top-3 symbols by 18h return
        above +2.5%, ~22% each. At bar 12 the same test runs on 12h returns
        (median > +1%, leaders > +2%) so a fast bull start is caught early.
      - Dip sleeve (otherwise): score each symbol by how far its close sits
        below its 18h/36h moving average, in units of its own hourly
        volatility (a z-score), blended with its 12h return so the least-broken
        of the oversold names rank first. Hold up to 4 names with z < -0.85,
        up to ~23.5% each; if none qualify, hold cash.
      - Seed exit: at bar 12, if the median move since the start is below -1%
        and no sleeve fired, drop the seed basket to cash.
  * Rotations sell first; buys in the same reply are capped by cash already on
    hand (sell proceeds never fund same-reply buys), and any unfunded remainder
    of the target is sent on the next bar.
  * Buy slippage is capped at 350 bps (do not chase a gap); sells are uncapped
    so exits always go through. The harness flattens everything at the end.

Deterministic and offline: no clock, no environment, no randomness, no network.
The line protocol is implemented directly in this file.
"""

import json
import math
import statistics
import sys

SEED_W = 0.03          # per-symbol seed weight at bar 0
CHECK_EVERY = 6        # bars between target recomputations
FIRST_CHECK = 12       # first scored bar that may rotate
DIP_Z = -0.85          # oversold threshold (volatility-scaled)
DIP_K = 4              # max dip positions
MAX_W = 0.235          # max target weight per symbol (cap is 25%)
MOM_K = 3              # momentum positions
MOM_W = 0.22           # momentum weight each
BUY_SLIP_BPS = 350
SELL_SLIP_BPS = 10000
MIN_TRADE_FRAC = 0.004  # ignore target diffs below 0.4% of equity (and $20)


def zscore(closes, lookback):
    """log(close / SMA) scaled by hourly vol * sqrt(lookback); None if short."""
    if len(closes) < lookback:
        return None
    window = closes[-lookback:]
    sma = sum(window) / lookback
    if sma <= 0 or closes[-1] <= 0:
        return None
    rets = [math.log(closes[j] / closes[j - 1])
            for j in range(len(closes) - lookback + 1, len(closes))
            if closes[j] > 0 and closes[j - 1] > 0]
    if len(rets) < 3:
        return None
    sd = statistics.pstdev(rets)
    return math.log(closes[-1] / sma) / max(sd * math.sqrt(lookback), 1e-4)


class Bot:
    def __init__(self, hello):
        self.hello = hello
        self.symbols = [s["symbol"] for s in hello["symbols"]]
        self.meta = {s["symbol"]: s for s in hello["symbols"]}
        self.quote_scale = hello["capital"]["quote_scale"]
        self.warmup = int(hello.get("warmup_bars", 0) or 0)
        self.max_orders = int(hello["caps"]["max_orders_per_bar"])
        self.max_weight_bps = int(hello["caps"]["max_weight_bps"])
        self.min_notional = int(hello["fees"]["min_notional_quote_units"])
        self.closes = {s: [] for s in self.symbols}   # latest close per batch
        self.latest = {}                              # symbol -> bar dict
        self.cash = int(hello["capital"]["quote_units"])
        self.equity = self.cash
        self.positions = {}                           # symbol -> qty (int)
        self.pending = None                           # unfunded target weights
        self.pending_retried = False
        self.seeded = False
        self.seed_closes = {}                         # close when seed was sent
        self.order_seq = 0

    # -- account helpers -------------------------------------------------
    def value(self, symbol, qty):
        bar = self.latest.get(symbol)
        if bar is None or qty <= 0:
            return 0
        meta = self.meta[symbol]
        price = int(bar["c"])
        return qty * price * 10 ** self.quote_scale // 10 ** (
            meta["qty_scale"] + meta["price_scale"])

    def weight_room(self, symbol):
        room = self.max_weight_bps * self.equity // 10000 - self.value(
            symbol, self.positions.get(symbol, 0))
        return room if room > 0 else 0

    # -- strategy --------------------------------------------------------
    def momentum_target(self, lookback, med_thr, lead_thr):
        rets = {}
        for s in self.symbols:
            c = self.closes[s]
            if len(c) > lookback and c[-1 - lookback] > 0:
                rets[s] = c[-1] / c[-1 - lookback] - 1.0
        if len(rets) < 3:
            return None
        if statistics.median(rets.values()) <= med_thr:
            return None
        cand = [s for s in sorted(rets, key=lambda s: (-rets[s], s))
                if rets[s] > lead_thr][:MOM_K]
        if not cand:
            return None
        return {s: MOM_W for s in cand}

    def dip_target(self):
        scores = {}
        for s in self.symbols:
            c = self.closes[s]
            z = zscore(c, 18)
            if z is None:
                continue
            z36 = zscore(c, 36)
            if z36 is not None:
                z = 0.5 * (z + z36)
            if z >= DIP_Z:
                continue
            ret12 = c[-1] / c[-13] - 1.0 if len(c) > 12 and c[-13] > 0 else 0.0
            scores[s] = -z + 8.0 * ret12
        top = sorted(scores, key=lambda s: (-scores[s], s))[:DIP_K]
        if not top:
            return None
        w = min(MAX_W, 0.98 / len(top))
        return {s: w for s in top}

    def target(self, rel):
        """Target weights {symbol: fraction of equity}, or None = no change."""
        if rel == 0:
            return {s: SEED_W for s in self.symbols if s in self.latest}
        if rel < FIRST_CHECK or rel % CHECK_EVERY != 0:
            return None
        if rel >= 18:
            t = self.momentum_target(18, 0.015, 0.025)
            if t:
                return t
        else:
            t = self.momentum_target(12, 0.01, 0.02)
            if t:
                return t
            # seed exit: broad early drop and no sleeve fired -> cash
            moves = [self.closes[s][-1] / self.seed_closes[s] - 1.0
                     for s in self.symbols
                     if self.closes[s] and self.seed_closes.get(s, 0) > 0]
            if moves and statistics.median(moves) < -0.01 and self.positions:
                return {}
            return None
        t = self.dip_target()
        return t if t else {}

    # -- order construction ----------------------------------------------
    def orders_for(self, target):
        """Sells + cash-funded buys moving toward target; sets self.pending."""
        threshold = max(20 * 10 ** self.quote_scale,
                        int(MIN_TRADE_FRAC * self.equity))
        sells, buys = [], []
        for s in self.symbols:
            cur = self.value(s, self.positions.get(s, 0))
            want = int(target.get(s, 0.0) * self.equity)
            if cur - want > threshold:
                sells.append((s, cur - want))
            elif want - cur > threshold and s in self.latest:
                buys.append((s, want - cur))
        orders = []
        for s, excess in sells:
            qty = self.positions.get(s, 0)
            cur = self.value(s, qty)
            sell_qty = qty if target.get(s, 0.0) <= 0 else max(
                0, qty * excess // cur) if cur > 0 else 0
            if sell_qty > 0:
                orders.append({"side": "sell", "symbol": s,
                               "qty": str(sell_qty),
                               "max_slippage_bps": SELL_SLIP_BPS})
        total_buy = sum(a for _, a in buys)
        budget = int(self.cash * 0.999)
        deferred = False
        for s, amount in buys:
            spend = amount if total_buy <= budget else amount * budget // total_buy
            spend = min(spend, int(self.weight_room(s) * 0.99))
            if spend < amount * 0.98:
                deferred = True
            if spend < max(self.min_notional, 1):
                continue
            orders.append({"side": "buy", "symbol": s,
                           "notional_quote_units": str(spend),
                           "max_slippage_bps": BUY_SLIP_BPS})
        # retry an unfunded remainder once, on the next bar, then let it go
        if deferred and sells and not self.pending_retried:
            self.pending = target
            self.pending_retried = True
        else:
            self.pending = None
            self.pending_retried = False
        return orders[: self.max_orders]

    def on_batch(self, batch):
        for bar in batch.get("bars", []):
            if bar["symbol"] in self.meta:
                self.latest[bar["symbol"]] = bar
        account = batch["account"]
        self.cash = int(account["cash_quote_units"])
        self.equity = int(account["equity_quote_units"])
        self.positions = {p["symbol"]: int(p["qty"])
                          for p in account.get("positions", [])
                          if int(p["qty"]) > 0}
        for s in self.symbols:
            bar = self.latest.get(s)
            if bar is not None:
                meta = self.meta[s]
                self.closes[s].append(int(bar["c"]) / 10 ** meta["price_scale"])
        seq = int(batch["seq"])
        if seq < self.warmup:
            return []
        rel = seq - self.warmup
        if self.pending is not None:
            target, self.pending = self.pending, None
            return self.orders_for(target)
        if rel == 0:
            self.seeded = True
            self.seed_closes = {s: self.closes[s][-1] for s in self.symbols
                                if self.closes[s]}
        elif not self.seeded and rel < FIRST_CHECK and not self.positions:
            # seed orders were rejected / no bars yet: retry the seed once bars exist
            if self.latest:
                self.seeded = True
                self.seed_closes = {s: self.closes[s][-1] for s in self.symbols
                                    if self.closes[s]}
                return self.orders_for(
                    {s: SEED_W for s in self.symbols if s in self.latest})
            return []
        target = self.target(rel)
        if target is None:
            return []
        return self.orders_for(target)


def main():
    bot = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            bot = Bot(msg)
        elif kind == "batch" and bot is not None:
            orders = bot.on_batch(msg)
            for order in orders:
                bot.order_seq += 1
                order["client_id"] = "o%d" % bot.order_seq
            # stable key order: side, client_id, symbol, amount, slippage
            wire = []
            for o in orders:
                amount_key = ("notional_quote_units" if o["side"] == "buy"
                              else "qty")
                wire.append({"side": o["side"], "client_id": o["client_id"],
                             "symbol": o["symbol"], amount_key: o[amount_key],
                             "max_slippage_bps": o["max_slippage_bps"]})
            out.write(json.dumps({"type": "reply", "seq": msg["seq"],
                                  "orders": wire},
                                 separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            return


if __name__ == "__main__":
    main()
