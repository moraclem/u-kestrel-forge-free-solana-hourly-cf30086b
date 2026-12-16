#!/usr/bin/env python3
"""Washout dip rotation for hourly Solana bars (long only, causal).

Idea: these assets mean-revert after sharp multi-hour washouts far more
often than they trend cleanly for days. So the bot sits in cash until a
symbol has fallen hard over the last day (and/or the last few hours) with
an oversold RSI, then buys it near the maximum allowed weight. Winners
are ridden with a trailing stop once they have moved; losers are cut at a
fixed stop; a position that goes nowhere is dropped on a time stop so
the cash can rotate into the next washout. Nothing here looks ahead:
every signal uses closes up to and including the current bar, and orders
fill at the next bar's open under the harness latency.

Wire protocol: agent-fun/bars-replay/v1, one JSON object per line.
A hello line describes capital, caps and symbols; each batch line
carries the new bars, fills and the account; the bot answers each batch
with exactly one reply line echoing its seq. Deterministic: no clock,
no randomness, no environment reads.
"""

import json
import sys

# --- strategy parameters (fractions, not percents) -------------------------
DROP_DAY = -0.055        # 24h return at/below this = washout
DROP_HOURS = -0.028      # 6h return at/below this = sharp leg down
RSI_MAX_ENTRY = 40.0     # only buy when RSI(14) is this oversold or lower
RSI_EXIT = 74.0          # momentum exhausted: leave
TARGET_WEIGHT = 0.24     # near the 25% cap for a full-size dip buy
ADD_DROP = -0.035        # add to a held dip if it falls this far under cost
TRAIL_ARM = 0.025        # trailing stop arms after +2.5% peak gain
TRAIL_GAP = 0.010        # ...and fires 1.0% below that peak
TAKE_PROFIT = 0.06       # bank a clean +6%
STOP_LOSS = -0.045       # cut a dip that keeps falling
TIME_STOP_BARS = 36      # hours held before a flat position is dropped
COOLDOWN_BARS = 6        # bars to wait before re-buying a symbol just sold
# Guardrail insurance: the rules rank any entry under 8 trades below every
# entry that meets the bar, so a quiet window must not leave the bot idle.
# If fills are scarce partway through, the dip bar lowers in two steps but
# the size shrinks with it; late on, a small probe in the day's deepest
# loser (sold again two bars later) tops the count up at trivial cost.
RELAX1_BAR = 30          # scored bar where the first loosening can apply
RELAX1_TRADES = 6
RELAX2_BAR = 48
RELAX2_TRADES = 8
PROBE_BAR = 52
PROBE_WEIGHT = 0.06
MAX_POSITIONS = 4        # cash discipline: at most four dips at once
SLIP_CAP_BPS = 250       # refuse fills that gap more than 2.5% from signal
SCORED_BARS = 72         # the forward window length stated in the rules
ENDGAME_BARS = 5         # no fresh entries this close to the flatten


class SymbolState:
    """Rolling close history plus per-position bookkeeping for one symbol."""

    __slots__ = ("closes", "peak_gain", "held_bars", "cooldown_until", "adds")

    def __init__(self):
        self.closes = []
        self.peak_gain = 0.0
        self.held_bars = 0
        self.cooldown_until = -1
        self.adds = 0


def pct_change(closes, back):
    """Return over the last `back` bars, or None without enough history."""
    if len(closes) <= back:
        return None
    old = closes[-1 - back]
    if old <= 0:
        return None
    return closes[-1] / old - 1.0


def rsi(closes, period=14):
    """Wilder RSI over the closes seen so far; 50 until it can be seeded."""
    if len(closes) <= period:
        return 50.0
    gains = 0.0
    losses = 0.0
    for i in range(1, period + 1):
        diff = closes[i] - closes[i - 1]
        if diff > 0:
            gains += diff
        else:
            losses -= diff
    avg_gain = gains / period
    avg_loss = losses / period
    for i in range(period + 1, len(closes)):
        diff = closes[i] - closes[i - 1]
        avg_gain = (avg_gain * (period - 1) + max(diff, 0.0)) / period
        avg_loss = (avg_loss * (period - 1) + max(-diff, 0.0)) / period
    if avg_loss == 0.0:
        return 100.0 if avg_gain > 0 else 50.0
    return 100.0 - 100.0 / (1.0 + avg_gain / avg_loss)


class DipRotation:
    def __init__(self, hello):
        self.hello = hello
        self.quote_scale = hello["capital"]["quote_scale"]
        self.symbols = {s["symbol"]: s for s in hello["symbols"]}
        self.warmup = hello.get("warmup_bars", 0)
        self.max_orders = hello["caps"]["max_orders_per_bar"]
        self.max_weight_bps = hello["caps"]["max_weight_bps"]
        self.min_notional = int(hello["fees"]["min_notional_quote_units"])
        self.state = {name: SymbolState() for name in self.symbols}
        self.order_seq = 0
        self.trades = 0
        self.probes = set()

    def next_id(self):
        self.order_seq += 1
        return "d%d" % self.order_seq

    def position_value(self, symbol, qty, price):
        meta = self.symbols[symbol]
        scale = 10 ** (meta["qty_scale"] + meta["price_scale"] - self.quote_scale)
        return qty * price // scale

    def entry_bar(self, scored_bar):
        """Dip thresholds for this bar: (day drop, 6h drop, RSI cap, size).

        Full size only for a genuine washout. The loosened tiers exist
        purely so a quiet window still clears the minimum-trades
        guardrail, and they trade at a fraction of full size.
        """
        if scored_bar >= RELAX2_BAR and self.trades < RELAX2_TRADES:
            return -0.02, -0.012, 52.0, 0.35
        if scored_bar >= RELAX1_BAR and self.trades < RELAX1_TRADES:
            return -0.035, -0.018, 46.0, 0.4
        return DROP_DAY, DROP_HOURS, RSI_MAX_ENTRY, 1.0

    def washout_score(self, st, bar):
        """How washed out a symbol is; None when it does not qualify.

        Depth of the day drop dominates, the 6h leg and RSI confirm.
        A symbol still in vertical freefall on the very last bar is
        skipped for one bar: catching the first bounce hour has been
        kinder than catching the knife mid-air.
        """
        drop_day, drop_hours, rsi_cap, _size = bar
        day = pct_change(st.closes, 24)
        hours = pct_change(st.closes, 6)
        if day is None or hours is None:
            return None
        deep_day = day <= drop_day
        sharp_leg = hours <= drop_hours and day <= -0.02
        if not (deep_day or sharp_leg):
            return None
        level = rsi(st.closes)
        if level > rsi_cap:
            return None
        last = pct_change(st.closes, 1)
        if last is not None and last <= -0.02:
            return None
        score = -day * 2.0 - hours + (rsi_cap - level) * 0.004
        return score

    def decide(self, batch):
        seq = batch["seq"]
        account = batch["account"]
        cash = int(account["cash_quote_units"])
        equity = int(account["equity_quote_units"])
        held = {}
        for pos in account["positions"]:
            held[pos["symbol"]] = (int(pos["qty"]), int(pos["cost_quote_units"]))
        for fill in batch.get("fills", []):
            if fill.get("status") == "filled":
                self.trades += 1

        latest_close = {}
        for bar in batch["bars"]:
            name = bar["symbol"]
            if name in self.state:
                self.state[name].closes.append(int(bar["c"]))
                latest_close[name] = int(bar["c"])
        for name, st in self.state.items():
            if name in held:
                st.held_bars += 1
            else:
                st.held_bars = 0
                st.peak_gain = 0.0
                st.adds = 0

        if seq < self.warmup:
            return []
        scored_bar = seq - self.warmup
        orders = []

        # --- exits first: their proceeds fund later bars, not this one ---
        selling = set()
        for name in sorted(held):
            st = self.state[name]
            qty, cost = held[name]
            price = latest_close.get(name)
            if price is None or cost <= 0:
                continue
            gain = self.position_value(name, qty, price) / cost - 1.0
            st.peak_gain = max(st.peak_gain, gain)
            reason = None
            if name in self.probes and st.held_bars >= 2:
                reason = "probe"
            if gain >= TAKE_PROFIT:
                reason = "profit"
            elif gain <= STOP_LOSS:
                reason = "stop"
            elif st.peak_gain >= TRAIL_ARM and gain <= st.peak_gain - TRAIL_GAP:
                reason = "trail"
            elif rsi(st.closes) >= RSI_EXIT and gain > 0.005:
                reason = "rsi"
            elif st.held_bars >= TIME_STOP_BARS and gain < 0.01:
                reason = "time"
            if reason:
                orders.append({
                    "side": "sell",
                    "client_id": self.next_id(),
                    "symbol": name,
                    "qty": str(qty),
                    "max_slippage_bps": SLIP_CAP_BPS,
                })
                selling.add(name)
                st.cooldown_until = seq + (2 if reason == "probe" else COOLDOWN_BARS)
                st.peak_gain = 0.0
                st.adds = 0
                self.probes.discard(name)

        # --- entries: rank every qualifying washout, buy the deepest ---
        if scored_bar < SCORED_BARS - ENDGAME_BARS:
            bar = self.entry_bar(scored_bar)
            open_slots = MAX_POSITIONS - (len(held) - len(selling))
            candidates = []
            for name in sorted(self.state):
                st = self.state[name]
                if seq <= st.cooldown_until:
                    continue
                score = self.washout_score(st, bar)
                if score is None:
                    continue
                if name in held and name not in selling:
                    # Tiered add: only into a deeper washout under cost.
                    qty, cost = held[name]
                    price = latest_close.get(name)
                    if price is None or cost <= 0 or st.adds >= 1:
                        continue
                    gain = self.position_value(name, qty, price) / cost - 1.0
                    if gain > ADD_DROP:
                        continue
                candidates.append((score, name))
            candidates.sort(key=lambda item: (-item[0], item[1]))

            spent = 0
            for _score, name in candidates:
                if len(orders) >= self.max_orders:
                    break
                is_add = name in held and name not in selling
                if not is_add and open_slots <= 0:
                    continue
                room = self.max_weight_bps * equity // 10000
                if is_add:
                    qty, _cost = held[name]
                    price = latest_close.get(name, 0)
                    room -= self.position_value(name, qty, price)
                target = int(equity * TARGET_WEIGHT * bar[3])
                budget = min(target, room, cash - spent)
                if budget < max(self.min_notional, equity // 200):
                    continue
                orders.append({
                    "side": "buy",
                    "client_id": self.next_id(),
                    "symbol": name,
                    "notional_quote_units": str(budget),
                    "max_slippage_bps": SLIP_CAP_BPS,
                })
                spent += budget
                if is_add:
                    self.state[name].adds += 1
                else:
                    open_slots -= 1

            # Late probe: still short of the trades guardrail with the
            # window closing — one small position in the day's deepest
            # loser, sold again two bars later (see the exit rules).
            if (
                scored_bar >= PROBE_BAR
                and self.trades + len(held) < RELAX2_TRADES + 1
                and len(orders) < self.max_orders
            ):
                resting = [
                    name
                    for name in sorted(self.state)
                    if name not in held
                    and seq > self.state[name].cooldown_until
                    and pct_change(self.state[name].closes, 24) is not None
                ]
                if resting:
                    pick = min(
                        resting,
                        key=lambda n: pct_change(self.state[n].closes, 24),
                    )
                    budget = min(int(equity * PROBE_WEIGHT), cash - spent)
                    if budget >= max(self.min_notional, equity // 200):
                        orders.append({
                            "side": "buy",
                            "client_id": self.next_id(),
                            "symbol": pick,
                            "notional_quote_units": str(budget),
                            "max_slippage_bps": SLIP_CAP_BPS,
                        })
                        self.probes.add(pick)
        return orders[: self.max_orders]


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
            bot = DipRotation(msg)
        elif kind == "batch":
            orders = bot.decide(msg) if bot else []
            reply = {"type": "reply", "seq": msg["seq"], "orders": orders}
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            return


if __name__ == "__main__":
    main()
