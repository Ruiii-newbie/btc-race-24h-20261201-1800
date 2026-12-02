"""Long-only CBBTC/USDC bot: Donchian-120 breakout plus RSI dip-adds.

The harness speaks protocol agent-fun/bars-replay/v1. It sends one hello,
then one batch per one-minute bar, and expects exactly one reply per batch
echoing that batch's seq with the orders chosen on that bar. Fills land at
the next bar's open.

How the bot trades (parameters fitted on the kit's frozen 1,440-bar dev
window; the reasoning is in README.md):

* Trend leg. A close above the highest close of the previous 120 bars is
  a breakout: buy with 75% of cash. A close below the lowest close of the
  previous 120 bars is a breakdown: sell the whole position. A 1%
  stop-loss and a 3% take-profit measured from the average fill price sit
  behind the Donchian exit as safety valves; on the dev window the
  Donchian exit fires first.
* Dip leg. While a trend position is open, an RSI(14) dip to 38 or below
  buys a small add with spare cash (at most 35% of it) -- but only while
  the close is still above the Donchian low, so the add never buys into a
  breakdown that is already under way. The add is sold when RSI recovers
  to 60 or the price climbs 0.5% above the add's fill. Dip-buying is what
  lifts the fill count: 52 fills on the dev window against 6 for the
  breakout alone, at a 0.99% maximum drawdown.
* Costs. A full-size round trip costs roughly 40 bps (4 bps fee, 2 bps
  modelled slippage, about 14 bps of pool impact per side at the dev
  window's depth), so the bot waits for genuine breakouts and breakdowns
  instead of chasing one-minute noise. In a falling window the breakout
  never fires and the bot sits in cash near $0 PnL, which still beats
  paying to lose.
* Determinism. No shorts, no leverage, no clock, no network, no random
  numbers: every order is a pure function of the bars, fills and account
  state the harness sent, so the two graded executions agree exactly.
"""

import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, "vendor"))

import makefun_bars

PAIR = "CBBTC"

# Strategy constants, fitted on the dev window (see README.md).
LOOKBACK = 120        # Donchian channel length, in bars
CORE_SHARE = 0.75     # fraction of cash spent on a breakout buy
ADD_SHARE = 0.35      # cap on the fraction of spare cash a dip-add spends
RSI_LEN = 14          # RSI lookback, in one-bar changes
RSI_DIP = 38.0        # buy the dip-add when RSI(14) falls to this or below
RSI_HEAL = 60.0       # sell the dip-add when RSI(14) recovers to this
ADD_TP = 0.005        # ... or when the add is up 0.5% from its fill
STOP = 0.01           # whole-position stop below the average fill price
TAKE = 0.03           # whole-position take-profit above the average fill
MAX_SLIP_BPS = 200    # 2%: far above any one-minute move, so fills are
                      # never rejected for slippage (modelled move ~7 bps)
MIN_ORDER = 1_000_000  # 1 USDC, in quote units (the market's minimum)


class BreakoutScalper:
    """Per-run state: close history, average fill, and the open dip-add."""

    def __init__(self):
        self.history = []      # float closes in USD, in arrival order
        self.entry_px = None   # volume-weighted average fill price (USD)
        self.held = 0          # raw qty units held (qty_scale 8)
        self.add_qty = 0       # raw qty units bought as dip-adds, unsold
        self.add_px = None     # fill price (USD) of the open dip-add
        self.px_scale = 5      # CBBTC's price_scale from hello; hello may
                               # override it, so nothing here assumes it

    def use_price_scale(self, scale):
        """Take the symbol's price_scale from hello (default 5 for CBBTC)."""
        if isinstance(scale, int) and 0 <= scale <= 12:
            self.px_scale = scale

    def _to_usd(self, raw_price):
        return int(raw_price) / float(10 ** self.px_scale)

    def _rsi(self):
        """RSI(14) over the last 14 one-bar changes, simple averages."""
        closes = self.history
        if len(closes) < RSI_LEN + 1:
            return None
        up = 0.0
        down = 0.0
        for i in range(len(closes) - RSI_LEN, len(closes)):
            move = closes[i] - closes[i - 1]
            if move > 0:
                up += move
            else:
                down -= move
        if down == 0.0:
            return 100.0
        if up == 0.0:
            return 0.0
        strength = (up / RSI_LEN) / (down / RSI_LEN)
        return 100.0 - 100.0 / (1.0 + strength)

    def _channel(self):
        """(highest, lowest) close of the previous LOOKBACK bars."""
        if len(self.history) < LOOKBACK + 1:
            return None, None
        window = self.history[-LOOKBACK - 1:-1]
        return max(window), min(window)

    def _exiting(self, price, channel_low):
        """True when a whole-position exit fires on this bar.

        Breakdown below the Donchian low first; the stop-loss and the
        take-profit against the average fill price are safety valves
        behind it.
        """
        if price < channel_low:
            return True
        if self.entry_px is None:
            return False
        if price <= self.entry_px * (1.0 - STOP):
            return True
        return price >= self.entry_px * (1.0 + TAKE)

    def _record_fills(self, batch):
        """Fold this batch's fills into the entry price and dip-add state."""
        for fill in batch.get("fills", []):
            if fill.get("status") != "filled":
                continue
            qty = int(fill["qty"])
            if qty <= 0:
                continue
            price = self._to_usd(fill["price"])
            if fill.get("side") == "buy":
                if self.entry_px is None:
                    self.entry_px = price
                else:
                    total = self.held + qty
                    self.entry_px = (
                        self.entry_px * self.held + price * qty
                    ) / total
                self.held += qty
                if str(fill.get("client_id", "")).startswith("scalp"):
                    self.add_qty += qty
                    self.add_px = price
            elif fill.get("side") == "sell":
                self.held -= qty
                if self.held <= 0:
                    self.held = 0
                    self.entry_px = None
                    self.add_qty = 0
                    self.add_px = None
                elif self.add_qty > 0:
                    # A partial sale takes the dip-add first.
                    self.add_qty = max(0, self.add_qty - qty)
                    if self.add_qty == 0:
                        self.add_px = None

    def _buy_order(self, seq, tag, spend):
        return {
            "side": "buy",
            "client_id": "%s%d" % (tag, seq),
            "symbol": PAIR,
            "notional_quote_units": spend,
            "max_slippage_bps": MAX_SLIP_BPS,
        }

    def _sell_order(self, seq, tag, qty):
        return {
            "side": "sell",
            "client_id": "%s%d" % (tag, seq),
            "symbol": PAIR,
            "qty": qty,
            "max_slippage_bps": MAX_SLIP_BPS,
        }

    def orders_for(self, state, batch):
        """The orders for this batch, or [] when nothing should trade."""
        if state.warming_up:
            return []
        bar = state.latest.get(PAIR)
        if bar is None:
            return []
        price = self._to_usd(bar["c"])
        self.history.append(price)
        self._record_fills(batch)

        holding = state.positions.get(PAIR)
        qty = holding.qty if holding is not None else 0
        if qty == 0:
            self.held = 0
            self.entry_px = None
            self.add_qty = 0
            self.add_px = None
        hi, lo = self._channel()
        if hi is None:
            return []
        seq = state.seq
        rsi = self._rsi()

        # --- flat: enter on a 120-bar breakout ---
        if qty == 0:
            if price > hi:
                spend = int(state.cash * CORE_SHARE)
                if spend >= MIN_ORDER:
                    return [self._buy_order(seq, "core", spend)]
            return []

        # --- holding: whole-position exits first ---
        if self._exiting(price, lo):
            return [self._sell_order(seq, "exit", qty)]

        # --- holding: sell the dip-add on recovery or its take-profit ---
        if self.add_qty > 0 and self.add_px is not None:
            healed = rsi is not None and rsi >= RSI_HEAL
            in_profit = price >= self.add_px * (1.0 + ADD_TP)
            if healed or in_profit:
                sell_qty = min(self.add_qty, qty)
                if sell_qty > 0 and state.value(PAIR, sell_qty) >= MIN_ORDER:
                    return [self._sell_order(seq, "scalpout", sell_qty)]

        # --- holding: buy a dip-add on an RSI dip, with spare cash only ---
        # Trend filter: only add while the price holds above the Donchian
        # low, so a dip that is really a breakdown in progress is never
        # bought one bar before the breakdown exit fires.
        if (
            self.add_qty == 0
            and rsi is not None
            and rsi <= RSI_DIP
            and price > lo
            and state.cash > 5 * MIN_ORDER
        ):
            if state.equity > 0:
                share = min(ADD_SHARE, state.cash / state.equity)
            else:
                share = 0.0
            spend = int(state.cash * share)
            if spend >= MIN_ORDER:
                return [self._buy_order(seq, "scalp", spend)]
        return []


def main():
    bot = BreakoutScalper()

    def on_hello(state):
        for symbol in state.hello.get("symbols", []):
            if symbol.get("symbol") == PAIR:
                bot.use_price_scale(symbol.get("price_scale"))

    def on_batch(state, batch):
        return bot.orders_for(state, batch)

    makefun_bars.run(on_batch, on_hello=on_hello)


if __name__ == "__main__":
    main()
