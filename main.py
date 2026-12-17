"""Solana hourly bars bot: EMA trend-following with risk guards.

Strategy (deterministic, long-only, 72h forward window):
- Track closes per symbol through warm-up and live bars.
- A symbol qualifies when EMA(9) > EMA(21) and its 12h return is
  positive; that pairing avoids buying a slow drift that is already
  rolling over. With too little history (<21 bars) only the majors
  SOL/JITOSOL/WETH qualify, so early bars still get market exposure
  instead of sitting in cash while buy-and-hold runs.
- Equal-weight qualifying symbols, each capped at 24% of equity
  (under the 25% max-weight cap), buys funded only from cash on hand.
- Exits: trend flips (EMA9 <= EMA21), a -8% stop from cost, or a
  +30% take-profit. Sells are sent before buys; orders per bar are
  capped by hello caps. Slippage guard 150 bps on every order.

Wire protocol (bars-replay/v1): read hello/batch/done JSON lines on
stdin, answer each batch with one reply line echoing its seq.
"""
import json
import sys
from collections import deque

FAST, SLOW, MOM = 9, 21, 12
STOP, TAKE = 0.92, 1.30
MAX_WEIGHT = 0.24
SLIPPAGE_BPS = 120  # revision: tighter cap; hourly bars rarely justify 150bps
MAJORS = {"SOL", "JITOSOL", "WETH"}


def ema(values, span):
    if len(values) < span:
        return None
    k = 2.0 / (span + 1)
    acc = sum(values[:span]) / span
    for v in values[span:]:
        acc += k * (v - acc)
    return acc


class Bot:
    def __init__(self, hello):
        self.hello = hello
        self.caps = hello.get("caps", {})
        self.warmup = int(hello.get("warmup_bars", 0) or 0)
        self.min_notional = int(hello.get("fees", {}).get("min_notional_quote_units", 0) or 0)
        self.symbols = [s["symbol"] for s in hello.get("symbols", [])]
        self.scales = {s["symbol"]: (s.get("qty_scale", 6), s.get("price_scale", 6))
                       for s in hello.get("symbols", [])}
        self.quote_scale = hello.get("capital", {}).get("quote_scale", 6)
        self.history = {s: deque(maxlen=96) for s in self.symbols}
        self.counter = 0

    def order_id(self):
        self.counter += 1
        return f"o{self.counter}"

    def value(self, symbol, qty, price):
        qs, ps = self.scales.get(symbol, (6, 6))
        return qty * price * 10 ** self.quote_scale // 10 ** (qs + ps)

    def qualifies(self, symbol):
        closes = list(self.history[symbol])
        if len(closes) < SLOW:
            return symbol in MAJORS and len(closes) >= 2 and closes[-1] >= closes[0]
        fast, slow = ema(closes, FAST), ema(closes, SLOW)
        mom = closes[-1] / closes[-1 - MOM] - 1.0 if len(closes) > MOM else 0.0
        return fast > slow and mom > 0

    def on_batch(self, batch):
        for bar in batch.get("bars", []):
            sym = bar.get("symbol")
            if sym in self.history:
                self.history[sym].append(int(bar["c"]))
        if int(batch.get("seq", 0)) < self.warmup:
            return []
        account = batch.get("account", {})
        cash = int(account.get("cash_quote_units", 0))
        equity = int(account.get("equity_quote_units", cash)) or cash
        positions = {p["symbol"]: p for p in account.get("positions", [])
                     if int(p.get("qty", 0)) > 0}
        max_orders = int(self.caps.get("max_orders_per_bar", 16))
        max_pos = int(self.caps.get("max_open_positions", 10))
        orders = []

        # Exits first: trend flip, stop-loss, take-profit.
        for sym in self.symbols:
            pos = positions.get(sym)
            if not pos or len(orders) >= max_orders:
                continue
            closes = self.history[sym]
            if not closes:
                continue
            worth = self.value(sym, int(pos["qty"]), closes[-1])
            cost = int(pos.get("cost_quote_units", 0))
            if (not self.qualifies(sym)) or (cost and worth <= cost * STOP) \
                    or (cost and worth >= cost * TAKE):
                orders.append({"side": "sell", "client_id": self.order_id(),
                               "symbol": sym, "qty": str(pos["qty"]),
                               "max_slippage_bps": SLIPPAGE_BPS})
                del positions[sym]

        # Entries: equal weight across qualifiers we do not hold.
        wanted = [s for s in self.symbols if s not in positions and self.qualifies(s)]
        slots = max(0, max_pos - len(positions))
        wanted = wanted[:slots]
        if wanted and cash > 0:
            per = min(int(equity * MAX_WEIGHT), cash // len(wanted))
            for sym in wanted:
                if len(orders) >= max_orders or per < max(self.min_notional, 1):
                    break
                orders.append({"side": "buy", "client_id": self.order_id(),
                               "symbol": sym, "notional_quote_units": str(per),
                               "max_slippage_bps": SLIPPAGE_BPS})
        return orders[:max_orders]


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
            reply = {"type": "reply", "seq": msg["seq"], "orders": bot.on_batch(msg)}
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
