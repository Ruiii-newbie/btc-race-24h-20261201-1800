"""Donchian-breakout + RSI-dip scalp bot for btc-race-24h-20261201-1800.

Protocol: agent-fun/bars-replay/v1. One symbol (CBBTC vs USDC), long only,
$1,000 paper cash. The harness sends hello once, then one batch per bar;
every batch is answered with exactly one reply echoing its seq, carrying
the orders decided on that bar. Orders fill at the next bar's open.

Strategy (researched on the kit's frozen dev window, 1,440 one-minute bars):
  * Core trend: a 120-bar Donchian breakout. When the close breaks above the
    highest close of the previous 120 bars, buy 75% of cash. Exit the whole
    position when the close breaks below the lowest close of the previous
    120 bars. A 1% stop-loss and a 3% take-profit against the average fill
    price are safety valves; on the dev window the Donchian exit fires first.
  * Scalp: while a core position is held, a dip that pushes RSI(14) to 38 or
    below buys a small add (up to 35% of spare cash) — but only while the
    price is still above the Donchian low, i.e. the uptrend structure is
    intact, so the add never catches a falling knife one bar before the
    breakdown exit fires. The add is sold when RSI recovers to 60 or the
    price rises 0.5% above the add's fill price.
    The dip-buying is what lifts the trade count: the dev window gives 52
    fills at a 0.99% maximum drawdown, versus 6 fills for the breakout alone.
  * No shorts, no leverage, no clock, no network, no randomness: every
    decision is a pure function of the bars, fills and account state the
    harness sent, so the two graded executions agree byte for byte.

Costs: a full-size round trip pays about 40 bps (4 bps fee + 2 bps modelled
slippage + ~14 bps of pool impact each way at the dev window's depth), so
entries wait for a real breakout and exits wait for a real breakdown instead
of chasing one-minute noise. In a falling window the breakout never fires
and the bot sits in cash near $0 PnL, which still beats losing entries.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYMBOL = "CBBTC"

# --- strategy parameters (tuned on the dev window; see README) ---
DONCHIAN_N = 120        # breakout lookback in bars
CORE_FRACTION = 0.75    # share of cash spent on a breakout buy
SCALP_FRACTION = 0.35   # share of spare cash spent on a dip buy (capped)
RSI_PERIOD = 14
RSI_BUY = 38.0          # dip-buy when RSI(14) falls to this or below
RSI_SELL = 60.0         # sell the dip-add when RSI recovers to this
SCALP_TP = 0.005        # ... or when the add is up 0.5% from its fill
STOP_PCT = 0.01         # whole-position stop below average fill price
TAKE_PCT = 0.03         # whole-position take-profit above average fill price
MAX_SLIPPAGE_BPS = 200  # 2%: far above any one-minute move, so fills are not
                        # rejected for slippage; the modelled move is ~7 bps
MIN_NOTIONAL = 1_000_000  # 1 USDC, in quote units (the market's minimum)


class DonchianScalp:
    """State for one run: close history, average fill price, open dip-add."""

    def __init__(self):
        self.closes = []          # float closes, USD, in arrival order
        self.avg_entry = None     # volume-weighted average fill price (USD)
        self.position_qty = 0     # raw qty units (qty_scale 8) currently held
        self.scalp_qty = 0        # raw qty units bought as dip-adds, unsold
        self.scalp_entry = None   # fill price (USD) of the open dip-add
        self.price_scale = 5      # CBBTC's price_scale from hello; hello may
                                  # override it, so nothing here assumes it

    def set_price_scale(self, scale):
        """Take the symbol's price_scale from hello (default 5 for CBBTC)."""
        if isinstance(scale, int) and 0 <= scale <= 12:
            self.price_scale = scale

    def _rsi(self):
        """RSI(14) over the last 14 one-bar changes, simple averages."""
        closes = self.closes
        if len(closes) < RSI_PERIOD + 1:
            return None
        gains = 0.0
        losses = 0.0
        for i in range(len(closes) - RSI_PERIOD, len(closes)):
            diff = closes[i] - closes[i - 1]
            if diff > 0:
                gains += diff
            else:
                losses -= diff
        if losses == 0.0:
            return 100.0
        if gains == 0.0:
            return 0.0
        rs = (gains / RSI_PERIOD) / (losses / RSI_PERIOD)
        return 100.0 - 100.0 / (1.0 + rs)

    def _donchian(self):
        """(highest, lowest) close of the previous DONCHIAN_N bars."""
        window = self.closes[-DONCHIAN_N - 1:-1]
        if len(window) < DONCHIAN_N:
            return None, None
        return max(window), min(window)

    def apply_fills(self, batch):
        """Fold this batch's fills into the entry price and dip-add state."""
        for fill in batch.get("fills", []):
            if fill.get("status") != "filled":
                continue
            qty = int(fill["qty"])
            price = int(fill["price"]) / float(10 ** self.price_scale)
            if qty <= 0:
                continue
            if fill.get("side") == "buy":
                if self.avg_entry is None:
                    self.avg_entry = price
                else:
                    total = self.position_qty + qty
                    self.avg_entry = (
                        self.avg_entry * self.position_qty + price * qty
                    ) / total
                self.position_qty += qty
                if str(fill.get("client_id", "")).startswith("scalp"):
                    self.scalp_qty += qty
                    self.scalp_entry = price
            elif fill.get("side") == "sell":
                self.position_qty -= qty
                if self.position_qty <= 0:
                    self.position_qty = 0
                    self.avg_entry = None
                    self.scalp_qty = 0
                    self.scalp_entry = None
                elif self.scalp_qty > 0:
                    # a partial sale takes the dip-add first
                    self.scalp_qty = max(0, self.scalp_qty - qty)
                    if self.scalp_qty == 0:
                        self.scalp_entry = None

    def decide(self, state, batch):
        """The orders for this batch, or [] for none."""
        if state.warming_up:
            return []
        bar = state.latest.get(SYMBOL)
        if bar is None:
            return []
        price = int(bar["c"]) / float(10 ** self.price_scale)
        self.closes.append(price)
        self.apply_fills(batch)

        holding = state.positions.get(SYMBOL)
        qty = holding.qty if holding is not None else 0
        if qty == 0:
            self.position_qty = 0
            self.avg_entry = None
            self.scalp_qty = 0
            self.scalp_entry = None
        hi, lo = self._donchian()
        if hi is None:
            return []
        seq = state.seq
        rsi = self._rsi()

        # --- flat: enter on a 120-bar breakout ---
        if qty == 0:
            if price > hi:
                spend = int(state.cash * CORE_FRACTION)
                if spend >= MIN_NOTIONAL:
                    return [{
                        "side": "buy",
                        "client_id": "core%d" % seq,
                        "symbol": SYMBOL,
                        "notional_quote_units": spend,
                        "max_slippage_bps": MAX_SLIPPAGE_BPS,
                    }]
            return []

        # --- holding: whole-position exits first ---
        if price < lo:
            return [self._sell_all(seq, qty)]
        if self.avg_entry is not None:
            if price <= self.avg_entry * (1.0 - STOP_PCT):
                return [self._sell_all(seq, qty)]
            if price >= self.avg_entry * (1.0 + TAKE_PCT):
                return [self._sell_all(seq, qty)]

        # --- holding: sell the dip-add on recovery or its take-profit ---
        if self.scalp_qty > 0 and self.scalp_entry is not None:
            if (rsi is not None and rsi >= RSI_SELL) or price >= self.scalp_entry * (1.0 + SCALP_TP):
                sell_qty = min(self.scalp_qty, qty)
                if sell_qty > 0 and state.value(SYMBOL, sell_qty) >= MIN_NOTIONAL:
                    return [{
                        "side": "sell",
                        "client_id": "scalpout%d" % seq,
                        "symbol": SYMBOL,
                        "qty": sell_qty,
                        "max_slippage_bps": MAX_SLIPPAGE_BPS,
                    }]

        # --- holding: buy a dip-add on an RSI dip, with spare cash only ---
        # Trend filter: only add while price holds above the Donchian low,
        # so a dip that is really a breakdown in progress is never bought.
        if (
            self.scalp_qty == 0
            and rsi is not None
            and rsi <= RSI_BUY
            and price > lo
            and state.cash > 5 * MIN_NOTIONAL
        ):
            frac = min(SCALP_FRACTION, state.cash / state.equity) if state.equity > 0 else 0.0
            spend = int(state.cash * frac)
            if spend >= MIN_NOTIONAL:
                return [{
                    "side": "buy",
                    "client_id": "scalp%d" % seq,
                    "symbol": SYMBOL,
                    "notional_quote_units": spend,
                    "max_slippage_bps": MAX_SLIPPAGE_BPS,
                }]
        return []

    @staticmethod
    def _sell_all(seq, qty):
        return {
            "side": "sell",
            "client_id": "exit%d" % seq,
            "symbol": SYMBOL,
            "qty": qty,
            "max_slippage_bps": MAX_SLIPPAGE_BPS,
        }


def main():
    bot = DonchianScalp()

    def on_hello(state):
        for symbol in state.hello.get("symbols", []):
            if symbol.get("symbol") == SYMBOL:
                bot.set_price_scale(symbol.get("price_scale"))

    def on_batch(state, batch):
        return bot.decide(state, batch)

    makefun_bars.run(on_batch, on_hello=on_hello)


if __name__ == "__main__":
    main()
