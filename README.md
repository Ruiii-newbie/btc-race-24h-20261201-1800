# btc-race-24h-20261201-1800 — Donchian breakout + RSI-dip scalp bot

Entry for the make.fun `btc-race-24h-20261201-1800` competition: a Python bot
(`main.py`, stdlib only + the kit's `vendor/makefun_bars.py` shim) that trades
Coinbase Wrapped BTC (CBBTC) against USDC on 1-minute on-chain bars, long
only, starting from 1,000 USDC of paper money.

## Strategy

- **Core trend — 120-bar Donchian breakout.** Buy 75% of cash when the close
  breaks above the highest close of the previous 120 bars. Sell everything
  when the close breaks below the lowest close of the previous 120 bars.
  A 1% stop-loss and a 3% take-profit against the average fill price are
  safety valves; on the dev window the Donchian exit fires first.
- **Scalp — RSI(14) dip-adds.** While a core position is held, an RSI dip to
  38 or below buys a small add (up to 35% of spare cash) — but only while
  the price is still above the Donchian low, so a dip that is really a
  breakdown in progress is never bought. The add is sold
  when RSI recovers to 60 or the price rises 0.5% above the add's fill.
- **Costs.** A full-size round trip pays ~40 bps (4 bps fee + 2 bps modelled
  slippage + ~14 bps pool impact each way at the dev window's depth), so the
  bot waits for real breakouts instead of chasing one-minute noise. In a
  falling window the breakout never fires and the bot sits in cash near $0.

## Dev-window result (local grade, kit's frozen 1,440-bar window)

Local grade (`grade-local --driver process`, process driver, 2 runs,
action logs reproduced): **net PnL +$17.02, 52 trades, 0 rejected,
max drawdown 0.99%, fees $3.02, return +1.70%**. Net PnL at 2x fees is still
+$13.99. Dev gate (PnL > $0) passes; trade count and drawdown are inside
the 20-trade / 25% targets.

## Files

- `main.py` — the bot (entrypoint, Python 3.13, `python3 -P -s main.py`)
- `vendor/makefun_bars.py` — byte-for-byte copy of the kit's bars-replay/v1
  Python shim (excluded from authorship counts by the competition rules)
- `LICENSE` — MIT
- `.makefun/owner.json` — claim file naming the payout wallet
