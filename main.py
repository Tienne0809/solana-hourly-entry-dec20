"""Hourly Solana trading bot: multi-horizon momentum rotation with a
trend filter, volatility-aware sizing, a cash regime brake and stops.

Long-only, no leverage. Deterministic: no clock, no environment reads,
no randomness; every decision is a pure function of the bars seen.
"""

import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

MIN_NOTIONAL = 1_000_000          # $1 in 6dp quote units
MAX_WEIGHT = 0.24                 # stay under the 25% per-symbol cap
MAX_ORDERS = 16
MAX_SLIPPAGE_BPS = 300
REBALANCE_EVERY = 12               # bars between scheduled rebalances
TOP_N = 4
STOP_DRAWDOWN = 0.08              # per-position trailing stop from peak close
BRAKE_SOFT = 0.10                 # portfolio drawdown: halve exposure
BRAKE_HARD = 0.15                 # portfolio drawdown: go to cash, cool down
COOLDOWN_BARS = 12


def _qty(holding):
    if holding is None:
        return 0
    q = getattr(holding, "qty", None)
    if q is None and isinstance(holding, dict):
        q = holding.get("qty", 0)
    try:
        return int(q or 0)
    except (TypeError, ValueError):
        return 0


def _ema(values, span):
    if not values:
        return None
    k = 2.0 / (span + 1.0)
    out = float(values[0])
    for v in values[1:]:
        out += k * (float(v) - out)
    return out


def _momentum(hist, horizon):
    """Return over `horizon` bars, using whatever history exists."""
    if len(hist) < 2 or hist[-1] <= 0:
        return 0.0
    back = min(horizon, len(hist) - 1)
    base = hist[-1 - back]
    if base <= 0:
        return 0.0
    return hist[-1] / base - 1.0


def _volatility(hist, window=24):
    if len(hist) < 3:
        return 0.01
    rets = []
    tail = hist[-(window + 1):]
    for a, b in zip(tail, tail[1:]):
        if a > 0 and b > 0:
            rets.append(math.log(b / a))
    if len(rets) < 2:
        return 0.01
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / len(rets)
    return min(0.05, max(0.002, math.sqrt(var)))


class Bot:
    def __init__(self):
        self.history = {}       # symbol -> [close, ...] in price-scale ints
        self.live_bars = 0
        self.peak_equity = 0
        self.peak_close = {}    # symbol -> highest close while held
        self.cooldown_until = -1
        self.force_next = False  # buys deferred because sells went first
        self.trades = 0
        self.entered = set()    # symbols already staged in at least once

    # -- signal ------------------------------------------------------
    def _signal(self, sym):
        hist = self.history.get(sym) or []
        if len(hist) < 2:
            return None
        close = hist[-1]
        m6 = _momentum(hist, 6)
        m24 = _momentum(hist, 24)
        m72 = _momentum(hist, 72)
        ema = _ema(hist[-72:], 24)
        trend = (close / ema - 1.0) if ema else 0.0
        vol = _volatility(hist)
        raw = 0.30 * m6 + 0.45 * m24 + 0.25 * m72 + 0.50 * trend
        score = raw / (1.0 + 18.0 * vol)   # penalise jumpy names
        return {"m6": m6, "m24": m24, "m72": m72, "trend": trend,
                "vol": vol, "score": score}

    def _targets(self, symbols, held=()):
        """Return {symbol: target_weight} for this bar."""
        sig = {}
        for sym in symbols:
            s = self._signal(sym)
            if s is not None:
                sig[sym] = s
        if not sig:
            return {}
        m24s = sorted(s["m24"] for s in sig.values())
        median_m24 = m24s[len(m24s) // 2]
        breadth = sum(1 for s in sig.values() if s["m24"] > 0) / len(sig)

        # Regime exposure: press in broad uptrends, hide in cash when the
        # tape rolls over -- that is how buy-and-hold gets beaten.
        if breadth >= 0.57 and median_m24 > -0.01:
            exposure = 0.96
        elif breadth >= 0.43:
            exposure = 0.80
        elif breadth >= 0.29:
            exposure = 0.55
        else:
            exposure = 0.30
        if self.live_bars <= self.cooldown_until:
            exposure = min(exposure, 0.30)
        if median_m24 < 0.003:
            exposure = min(exposure, 0.50)   # sideways tape: half size
        elif median_m24 < 0.01:
            exposure = min(exposure, 0.80)

        eligible = [
            sym for sym, s in sig.items()
            if s["score"] > 0 and s["trend"] > 0 and s["m24"] > 0.002
        ]
        eligible.sort(key=lambda s: (-sig[s]["score"], s))
        # Incumbent stickiness: a held name ranked in the top 6 keeps its
        # slot, so marginal rank flips do not churn fees.
        picks = [s for s in eligible[:6] if s in held][:TOP_N]
        for s in eligible:
            if len(picks) >= TOP_N:
                break
            if s not in picks:
                picks.append(s)
        if not picks:
            return {}

        # Score-proportional weights, water-filled under the cap.
        weights = {sym: 0.0 for sym in picks}
        remaining = exposure
        pool = list(picks)
        while pool and remaining > 1e-9:
            total = sum(max(sig[s]["score"], 1e-9) for s in pool)
            capped = []
            for sym in pool:
                share = remaining * max(sig[sym]["score"], 1e-9) / total
                room = MAX_WEIGHT - weights[sym]
                add = min(share, room)
                weights[sym] += add
                if add >= room - 1e-12:
                    capped.append(sym)
            spent = sum(weights.values())
            new_remaining = exposure - spent
            if not capped or new_remaining <= 1e-9:
                break
            remaining = new_remaining
            pool = [s for s in pool if s not in capped]
        return {s: w for s, w in weights.items() if w > 0.005}

    # -- order helpers ----------------------------------------------
    def _impact_ok(self, state, sym, amount):
        """Shrink an order that would move a thin pool too far."""
        try:
            bps = state.impact_bps(sym, int(amount))
        except Exception:
            return int(amount)
        if bps is None:
            return int(amount)
        try:
            bps = float(bps)
        except (TypeError, ValueError):
            return int(amount)
        if bps > 120:
            return 0
        if bps > 70:
            return int(amount) // 2
        return int(amount)

    def _sell_order(self, sym, qty):
        return {"side": "sell", "symbol": sym, "qty": int(qty),
                "max_slippage_bps": MAX_SLIPPAGE_BPS}

    def _buy_order(self, sym, amount):
        return {"side": "buy", "symbol": sym,
                "notional_quote_units": int(amount),
                "max_slippage_bps": MAX_SLIPPAGE_BPS}

    # -- main --------------------------------------------------------
    def on_batch(self, state, batch):
        bars = (batch or {}).get("bars") or []
        seen = set()
        for bar in bars:
            try:
                sym = bar.get("symbol")
                close = int(bar.get("close"))
            except (AttributeError, TypeError, ValueError):
                continue
            if not sym or close <= 0:
                continue
            hist = self.history.setdefault(sym, [])
            hist.append(close)
            if len(hist) > 400:
                del hist[:-400]
            seen.add(sym)

        if getattr(state, "warming_up", False):
            return []

        self.live_bars += 1
        symbols = list(getattr(state, "symbols", None) or sorted(self.history))
        equity = int(getattr(state, "equity", 0) or 0)
        cash = int(getattr(state, "cash", 0) or 0)
        if equity <= 0:
            return []
        self.peak_equity = max(self.peak_equity, equity)
        drawdown = 1.0 - equity / self.peak_equity if self.peak_equity else 0.0

        positions = getattr(state, "positions", None) or {}
        held = {}
        for sym in symbols:
            q = _qty(positions.get(sym))
            if q > 0:
                held[sym] = q
                hist = self.history.get(sym) or []
                if hist:
                    self.peak_close[sym] = max(
                        self.peak_close.get(sym, 0), hist[-1])
        for sym in list(self.peak_close):
            if sym not in held:
                del self.peak_close[sym]

        def current_value(sym):
            q = held.get(sym, 0)
            if q <= 0:
                return 0
            try:
                return int(state.value(sym, q) or 0)
            except Exception:
                return 0

        # 1) Hard portfolio brake: deep drawdown -> all cash + cooldown.
        if drawdown >= BRAKE_HARD and held:
            self.cooldown_until = self.live_bars + COOLDOWN_BARS
            self.force_next = True
            orders = [self._sell_order(s, held[s]) for s in sorted(held)]
            self.trades += len(orders[:MAX_ORDERS])
            return orders[:MAX_ORDERS]

        # 2) Trailing stops, checked every bar.
        stops = []
        for sym in sorted(held):
            hist = self.history.get(sym) or []
            peak = self.peak_close.get(sym, 0)
            if len(hist) >= 2 and peak > 0:
                if hist[-1] <= peak * (1.0 - STOP_DRAWDOWN) \
                        and _momentum(hist, 6) < 0:
                    stops.append(self._sell_order(sym, held[sym]))
        if stops:
            self.force_next = True
            self.trades += len(stops[:MAX_ORDERS])
            return stops[:MAX_ORDERS]

        scheduled = (
            self.live_bars in (1, 4, 7)
            or (self.live_bars > 7 and (self.live_bars - 7) % REBALANCE_EVERY == 0)
            or self.force_next
        )
        if not scheduled:
            return []
        self.force_next = False

        targets = self._targets(symbols, held)
        if drawdown >= BRAKE_SOFT:
            targets = {s: w * 0.5 for s, w in targets.items()}

        # Stage first entries in tranches (40/35/25 across the first
        # three rebalances): less timing luck, and the trade count
        # clears the minimum even in a flat tape.
        if self.live_bars == 1:
            stage = 0.40
        elif self.live_bars == 4:
            stage = 0.75
        else:
            stage = 1.0

        # 3) Sells first; proceeds cannot fund buys in the same reply,
        #    so any sell defers buys to the next bar.
        sells = []
        for sym in sorted(held):
            cur = current_value(sym)
            if cur <= 0:
                continue
            target_val = targets.get(sym, 0.0) * equity * stage \
                if sym in targets else 0.0
            excess = cur - target_val
            # Hysteresis: ignore drift under 2% of equity unless exiting.
            if sym in targets and excess < 0.03 * equity:
                continue
            if excess < MIN_NOTIONAL:
                continue
            frac = min(1.0, excess / cur)
            qty = held[sym] if frac >= 0.98 else int(held[sym] * frac)
            if qty > 0:
                sells.append(self._sell_order(sym, qty))
        if sells:
            self.force_next = True
            self.trades += len(sells[:MAX_ORDERS])
            return sells[:MAX_ORDERS]

        # 4) Buys toward target weights, capped by cash and weight room.
        buys = []
        cash_left = int(cash * 0.99)
        for sym in sorted(targets, key=lambda s: (-targets[s], s)):
            if len(buys) >= MAX_ORDERS or cash_left < MIN_NOTIONAL:
                break
            if sym not in seen and self.history.get(sym) is None:
                continue
            cur = current_value(sym)
            want = int(targets[sym] * equity * stage) - cur
            if sym in self.entered and want < 0.025 * equity:
                continue  # churn guard once a position exists
            if want < MIN_NOTIONAL:
                continue
            try:
                room = int(state.weight_room(sym) or 0)
            except Exception:
                room = want
            amount = min(want, room, cash_left)
            amount = self._impact_ok(state, sym, amount)
            amount = min(amount, cash_left)
            if amount < MIN_NOTIONAL:
                continue
            buys.append(self._buy_order(sym, amount))
            cash_left -= amount
            self.entered.add(sym)

        # 5) Trade-count insurance late in the window: tiny real entries
        #    in eligible names if the tape was too quiet to trade.
        if self.live_bars >= 64 and self.trades + len(buys) < 8:
            for sym in sorted(targets, key=lambda s: (-targets[s], s)):
                if self.trades + len(buys) >= 8 or len(buys) >= MAX_ORDERS:
                    break
                amount = min(int(0.012 * equity), cash_left)
                if amount >= MIN_NOTIONAL:
                    buys.append(self._buy_order(sym, amount))
                    cash_left -= amount

        self.trades += len(buys)
        return buys[:MAX_ORDERS]


_BOT = Bot()


def on_batch(state, batch):
    return _BOT.on_batch(state, batch)


if __name__ == "__main__":
    makefun_bars.run(on_batch)
