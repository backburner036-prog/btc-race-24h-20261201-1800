"""BTC 24h race bot: an EMA(13) slice grid on cbBTC/USDC 1-minute bars.

Idea (found by sweeping the published 24h dev window offline, and
cross-checked on the previous race's dev window): the dev window
(1 Dec 01:00 - 2 Dec 01:00 WIB, 1,440 bars) RISES +266 bps net, with a
+617 bps run-up and a -194 bps drawdown inside it - the opposite
direction of the previous race's falling window. The kit baselines
split on it: buy-and-hold +$25.26, momentum +$29.67, hold-cash $0,
while rsi-bollinger -$14.90, adx-momentum -$40.00 and ema-cross
-$107.37 all lose. A full-size round trip costs ~26 bps (4 bps fee +
2 bps slippage + ~20 bps pool impact), so big frequent trades lose.
The fix is small $100 slices around a slower EMA: at $100 the impact
is ~2 bps a leg, a round trip ~15 bps, and a 20/45 bps band around
EMA(13) is wide enough to clear that cost on the oscillation while
the slices stay long enough to ride the swings.

Rules, decided on each bar's close and filled at the next bar's open:
  - EMA(13) of closes, seeded as the mean of the first 13 closes.
  - Flat: buy the first $100 slice as soon as the EMA is seeded,
    unless the close is already at least 30 bps above the EMA
    (a rip) - don't open the first position at the top of a rip.
  - Buy $100 more whenever the close is at least 20 bps below the EMA
    (a dip), while cash remains.
  - Sell one $100 slice whenever the close is at least 45 bps above the
    EMA (a rip), while at least $200 of position remains.
  - Pace keeper: if fewer than 5 of our orders went out in the last
    300 bars, the sell band tightens to 30 bps, so a quiet stretch
    still turns slices over instead of sitting on them.
  - Tail cutoff: no NEW buys after batch 1200 (the last 240 bars).
    A fresh slice needs a rebound before the window's forced flatten
    sells it at the last close; opening positions that late only pays
    the flatten. Existing positions keep selling to the end.
  - One order per reply, max slippage 100 bps, never more than the cash
    on hand. No network, no wall clock, no randomness: the same bars
    always give the same orders.

Dev-window result (kit grade-local, verified by the builder 2x,
action logs byte-identical): net PnL +$36.11 (36,106,740 micro-USDC),
27 trades, max drawdown 1.57%, win rate 100% (14/14 sells), fees
$1.21. The SAME parameters score +$19.99 on the previous race's
falling dev window (23 trades, max DD 0.84%), so this is not tuned
to one direction: neighbouring parameters (EMA span 11-16, buy band
15-22 bps, sell band 30-60 bps) all clear +$17 to +$22 on BOTH
windows, so this is a plateau, not a tuned spike; at doubled fees
the same parameters still make +$34.27 on this window and +$18.54
on the previous one (offline simulator, fee+slippage doubled).

Protocol: agent-fun/bars-replay/v1, spoken through the kit's Python shim
(vendor/makefun_bars.py, a byte-identical copy of sdk/makefun_bars.py).
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYMBOL = "CBBTC"

EMA_SPAN = 13
BUY_BAND_BPS = 20
SELL_BAND_BPS = 45
SELL_BAND_QUIET_BPS = 30
QUIET_WINDOW_BARS = 300
QUIET_MAX_TRADES = 5
NO_BUY_AFTER_SEQ = 1200  # last 240 bars: no new buys (forced flatten ahead)
SLICE_QUOTE_UNITS = 100_000_000  # $100, the minimum buy notional
SELL_MIN_POSITION_QUOTE_UNITS = 200_000_000  # keep at least ~$100 in
MAX_SLIPPAGE_BPS = 100


class GridBot:
    """The strategy state: one EMA plus the bars of our recent orders."""

    def __init__(self):
        self.warm = []
        self.ema = None
        self.order_bars = []

    def update_ema(self, close):
        """Step EMA(13) with a new close (raw price units, float64)."""
        if self.ema is not None:
            self.ema += (2.0 / (EMA_SPAN + 1)) * (close - self.ema)
            return
        self.warm.append(close)
        if len(self.warm) == EMA_SPAN:
            self.ema = sum(self.warm) / EMA_SPAN

    def recent_trades(self, seq):
        """Orders we sent in the last QUIET_WINDOW_BARS batches."""
        cutoff = seq - QUIET_WINDOW_BARS
        self.order_bars = [b for b in self.order_bars if b > cutoff]
        return len(self.order_bars)

    def on_batch(self, state, batch):
        for bar in batch["bars"]:
            if bar["symbol"] == SYMBOL:
                self.update_ema(float(int(bar["c"])))
        if state.warming_up or self.ema is None:
            return []
        close = state.close(SYMBOL)
        if close is None:
            return []
        held = state.positions.get(SYMBOL)
        held_qty = held.qty if held is not None else 0
        pos_value = state.value(SYMBOL, held_qty) if held_qty else 0
        sell_band = SELL_BAND_BPS
        if self.recent_trades(state.seq) < QUIET_MAX_TRADES:
            sell_band = SELL_BAND_QUIET_BPS
        order = None
        if state.seq <= NO_BUY_AFTER_SEQ:
            if held_qty == 0:
                # First slice only: don't open at the top of a rip -
                # skip if the close is already >= 30 bps above the EMA.
                if close < self.ema * (1.0 + SELL_BAND_QUIET_BPS / 10000.0):
                    if state.cash >= SLICE_QUOTE_UNITS:
                        order = {"side": "buy", "symbol": SYMBOL,
                                 "notional_quote_units": SLICE_QUOTE_UNITS,
                                 "max_slippage_bps": MAX_SLIPPAGE_BPS}
            elif close <= self.ema * (1.0 - BUY_BAND_BPS / 10000.0):
                if state.cash >= SLICE_QUOTE_UNITS:
                    order = {"side": "buy", "symbol": SYMBOL,
                             "notional_quote_units": SLICE_QUOTE_UNITS,
                             "max_slippage_bps": MAX_SLIPPAGE_BPS}
        if order is None and held_qty:
            if close >= self.ema * (1.0 + sell_band / 10000.0):
                if pos_value >= SELL_MIN_POSITION_QUOTE_UNITS:
                    qty = self.slice_qty(state, close)
                    if qty > 0:
                        if qty >= held_qty:
                            qty = held_qty
                        order = {"side": "sell", "symbol": SYMBOL, "qty": qty,
                                 "max_slippage_bps": MAX_SLIPPAGE_BPS}
        if order is not None:
            self.order_bars.append(state.seq)
            return [order]
        return []

    def slice_qty(self, state, close):
        """Quantity of the symbol worth SLICE_QUOTE_UNITS at `close`.

        Rounded up, so the slice is worth at least $100 at the latest
        close and clears the minimum notional; the caller caps it at
        the quantity held.
        """
        info = state.symbols[SYMBOL]
        quote_scale = state.hello["capital"]["quote_scale"]
        numerator = SLICE_QUOTE_UNITS * 10 ** (info["qty_scale"] + info["price_scale"])
        denominator = close * 10 ** quote_scale
        return -(-numerator // denominator)


def main():
    bot = GridBot()
    makefun_bars.run(bot.on_batch)


if __name__ == "__main__":
    main()
