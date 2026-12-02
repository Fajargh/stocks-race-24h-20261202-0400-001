"""Four-asset trend bot for make.fun stocks-race-24h-20261202-0400.

Trades NVDAX, QQQX, SPYX and TSLAX (tokenized US stocks/ETFs on Solana, priced
in USDC) on 1-minute bars, long only, starting from $1,000 paper money.

Strategy (two independent sleeves per asset, both price-only and fully
deterministic -- no clock, no network, no randomness):

TREND sleeve -- rides multi-hour moves, which are the only moves large enough
to pay the ~42 bps round-trip cost (10 bps fee + 5 bps slippage + pool
impact). It buys a first tranche when the close breaks above its 120-minute
high AND the 120-minute log return clears a per-asset threshold, adds a second
tranche while the 60-minute return stays strong, banks half the position at a
take-profit, and exits everything on a trailing stop from the peak close or
when the 120-minute return turns negative.

PULLBACK sleeve -- buys sharp 30-minute dips that land inside a 240-minute
uptrend (a dip is a cheaper entry into the same trend, not a bet against it),
and exits on a short trailing stop from the peak close.

Position sizing is volatility-aware through per-asset thresholds (the quiet
index tokens QQQX/SPYX need smaller moves to qualify than volatile NVDAX/
TSLAX), capped at 50% of equity per asset by the harness, and every order
carries max_slippage_bps 300 so a gap open beyond 3% from the last close
rejects the order instead of chasing it.

Speaks agent-fun/bars-replay/v1 through the kit's Python shim (vendored
unchanged under vendor/).
"""

import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

# ---------------------------------------------------------------------------
# Per-asset parameters. Thresholds are log returns (fractions of price).
# NVDAX/TSLAX move roughly 2-4x as much per minute as QQQX/SPYX, so their
# entry/take-profit/trailing-stop levels are set wider in proportion.
# ---------------------------------------------------------------------------
PARAMS = {
    "NVDAX": dict(thr120=0.010, thr60=0.006, s1=0.25, s2=0.25,
                  tp=0.020, trail=0.015, exit_ret=-0.005),
    "TSLAX": dict(thr120=0.008, thr60=0.005, s1=0.25, s2=0.25,
                  tp=0.020, trail=0.015, exit_ret=-0.005),
    "QQQX": dict(thr120=0.004, thr60=0.003, s1=0.15, s2=0.10,
                 tp=0.010, trail=0.009, exit_ret=-0.003),
    "SPYX": dict(thr120=0.003, thr60=0.002, s1=0.15, s2=0.10,
                tp=0.010, trail=0.009, exit_ret=-0.002),
}

# Pullback sleeve: buy a dip of at least dip_thr over dip_w minutes while the
# trend_w-minute return stays above trend_thr; exit on a trailing stop.
PULLBACK = dict(trend_w=240, trend_thr=0.010, dip_w=30, dip_thr=0.006,
                size=0.15, trail=0.008, symbols=("NVDAX", "TSLAX"))

ENTRY_W = 120          # breakout lookback, minutes
MAX_SLIP_BPS = 300     # reject a fill more than 3% from the last close
MIN_NOTIONAL = 1_000_000  # $1 in quote units (1e-6 USDC)
COOLDOWN = 0           # bars to wait after a full exit before re-entering

SYMBOLS = ("NVDAX", "QQQX", "SPYX", "TSLAX")


def logret(new, old):
    """Log return of new over old (both positive ints); 0.0 when unavailable."""
    if not old or not new or old <= 0 or new <= 0:
        return 0.0
    return math.log(new / old)


class Sleeve:
    """One sleeve's open trade in one asset: entry/peak closes and its qty."""

    __slots__ = ("entry", "peak", "stage2", "half", "qty")

    def __init__(self, entry):
        self.entry = entry      # close at which the first tranche filled (decided)
        self.peak = entry       # highest close seen while holding
        self.stage2 = False     # second tranche already bought
        self.half = False       # take-profit half already sold
        self.qty = 0            # raw units currently held by this sleeve


class Bot:
    """Holds bar history and sleeve state; decides orders one batch at a time."""

    def __init__(self):
        self.closes = {s: [] for s in SYMBOLS}   # closes, oldest first
        self.highs = {s: [] for s in SYMBOLS}    # bar highs, oldest first
        self.trend = {}                          # symbol -> Sleeve
        self.pullback = {}                       # symbol -> Sleeve
        self.last_exit = {}                      # symbol -> bar index of full exit
        self.n = 0                               # bars seen so far
        self.cid = 0                             # client-id counter

    def next_id(self, prefix, symbol):
        self.cid += 1
        return "%s-%s-%d" % (prefix, symbol, self.cid)

    def close_at(self, symbol, back):
        """Close `back` bars ago (back=0 is the latest); None when not enough."""
        hist = self.closes[symbol]
        if back >= len(hist):
            return None
        return hist[len(hist) - 1 - back]

    def record_fills(self, batch):
        """Fold this batch's fills into the sleeves' quantities.

        Client ids carry the sleeve prefix ('t' trend, 'p' pullback) and the
        symbol, so each fill lands on exactly the sleeve that ordered it.
        """
        for fill in batch.get("fills", []):
            if fill.get("status") != "filled":
                continue
            cid = fill.get("client_id", "")
            parts = cid.split("-")
            if len(parts) < 3:
                continue
            prefix, symbol = parts[0], parts[1]
            sleeve = self.trend.get(symbol) if prefix == "t" else \
                self.pullback.get(symbol) if prefix == "p" else None
            if sleeve is None:
                continue
            qty = int(fill.get("qty", "0"))
            if fill.get("side") == "buy":
                sleeve.qty += qty
            else:
                sleeve.qty = max(0, sleeve.qty - qty)

    def note_bars(self, batch):
        """Append this batch's bars to the history (a missing asset simply
        keeps its last close: no bar is invented for it)."""
        for bar in batch.get("bars", []):
            symbol = bar.get("symbol")
            if symbol in self.closes:
                self.closes[symbol].append(int(bar["c"]))
                self.highs[symbol].append(int(bar["h"]))
        self.n += 1


    def decide_trend(self, state, orders, cash_left):
        """Trend sleeve: breakout entries, staged adds, TP, trailing exit.

        `orders` is extended in place; `cash_left` is the cash still free for
        buys this reply (sells never fund buys of the same reply). Returns the
        cash left after the buys this sleeve planned.
        """
        for symbol in SYMBOLS:
            p = PARAMS[symbol]
            close = state.close(symbol)
            if close is None:
                continue
            sleeve = self.trend.get(symbol)
            if sleeve is None:
                if len(self.closes[symbol]) < ENTRY_W + 1:
                    continue
                if self.n - self.last_exit.get(symbol, -10 ** 9) <= COOLDOWN:
                    continue
                # Breakout vs the 120 bars BEFORE this one: the current bar's
                # own high is in the history already, and a close can never
                # beat a window that includes itself.
                high120 = max(self.highs[symbol][-ENTRY_W - 1:-1])
                r120 = logret(close, self.close_at(symbol, ENTRY_W))
                if close > high120 and r120 > p["thr120"]:
                    notional = int(state.equity * p["s1"])
                    notional = min(notional, cash_left, state.weight_room(symbol))
                    if notional >= MIN_NOTIONAL:
                        orders.append({"side": "buy", "symbol": symbol,
                                       "client_id": self.next_id("t", symbol),
                                       "notional_quote_units": notional,
                                       "max_slippage_bps": MAX_SLIP_BPS})
                        cash_left -= notional
                        self.trend[symbol] = Sleeve(close)
                continue
            # Holding: update the peak, then work the exit ladder.
            sleeve.peak = max(sleeve.peak, close)
            r120 = logret(close, self.close_at(symbol, ENTRY_W))
            r60 = logret(close, self.close_at(symbol, 60))
            if not sleeve.stage2 and r60 > p["thr60"]:
                notional = int(state.equity * p["s2"])
                notional = min(notional, cash_left, state.weight_room(symbol))
                if notional >= MIN_NOTIONAL:
                    orders.append({"side": "buy", "symbol": symbol,
                                   "client_id": self.next_id("t", symbol),
                                   "notional_quote_units": notional,
                                   "max_slippage_bps": MAX_SLIP_BPS})
                    cash_left -= notional
                    sleeve.stage2 = True
            if (not sleeve.half and sleeve.qty > 0
                    and close >= sleeve.entry * (1 + p["tp"])):
                qty = sleeve.qty // 2
                if state.value(symbol, qty) >= MIN_NOTIONAL:
                    orders.append({"side": "sell", "symbol": symbol,
                                   "client_id": self.next_id("t", symbol),
                                   "qty": qty, "max_slippage_bps": MAX_SLIP_BPS})
                    sleeve.half = True
            elif close <= sleeve.peak * (1 - p["trail"]) or r120 < p["exit_ret"]:
                if sleeve.qty > 0:
                    orders.append({"side": "sell", "symbol": symbol,
                                   "client_id": self.next_id("t", symbol),
                                   "qty": sleeve.qty,
                                   "max_slippage_bps": MAX_SLIP_BPS})
                del self.trend[symbol]
                self.last_exit[symbol] = self.n
        return cash_left

    def decide_pullback(self, state, orders, cash_left):
        """Pullback sleeve: buy dips inside a 240-minute uptrend, exit on a
        short trailing stop. Only the volatile names (NVDAX, TSLAX) qualify:
        the index tokens' dips are too small to pay the round-trip cost."""
        pb = PULLBACK
        for symbol in pb["symbols"]:
            close = state.close(symbol)
            if close is None:
                continue
            sleeve = self.pullback.get(symbol)
            if sleeve is None:
                if len(self.closes[symbol]) < pb["trend_w"]:
                    continue
                r_trend = logret(close, self.close_at(symbol, pb["trend_w"]))
                r_dip = logret(close, self.close_at(symbol, pb["dip_w"]))
                if r_trend > pb["trend_thr"] and r_dip < -pb["dip_thr"]:
                    notional = int(state.equity * pb["size"])
                    notional = min(notional, cash_left, state.weight_room(symbol))
                    if notional >= MIN_NOTIONAL:
                        orders.append({"side": "buy", "symbol": symbol,
                                       "client_id": self.next_id("p", symbol),
                                       "notional_quote_units": notional,
                                       "max_slippage_bps": MAX_SLIP_BPS})
                        cash_left -= notional
                        self.pullback[symbol] = Sleeve(close)
                continue
            sleeve.peak = max(sleeve.peak, close)
            if close <= sleeve.peak * (1 - pb["trail"]):
                if sleeve.qty > 0:
                    orders.append({"side": "sell", "symbol": symbol,
                                   "client_id": self.next_id("p", symbol),
                                   "qty": sleeve.qty,
                                   "max_slippage_bps": MAX_SLIP_BPS})
                del self.pullback[symbol]
        return cash_left

    def on_batch(self, state, batch):
        """One reply per batch: reconcile fills, record bars, decide orders."""
        self.record_fills(batch)
        self.note_bars(batch)
        if state.warming_up:
            return []
        orders = []
        cash_left = state.cash
        cash_left = self.decide_trend(state, orders, cash_left)
        cash_left = self.decide_pullback(state, orders, cash_left)
        return orders


BOT = Bot()


def on_batch(state, batch):
    return BOT.on_batch(state, batch)


makefun_bars.run(on_batch)
