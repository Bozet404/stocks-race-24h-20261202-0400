"""Drift Rider: a two-sleeve bot for tokenized US stocks.

Reads one JSON line per minute (agent-fun/bars-replay/v1) carrying the
1-minute bars of NVDAX, QQQX, SPYX and TSLAX, and answers with buy and
sell orders against USDC. Long only, no leverage, no network, no clock,
no randomness: the same bars always produce the same orders.

Why two sleeves
---------------
A full round trip costs about 42 bps (10 bps fee, 5 bps slippage, and
the order's own price impact), while a typical 1-minute move is only a
few bps, so a bot that chases every wiggle pays the spread and loses.
This bot therefore splits the book in two:

* The core sleeve rides slow drift. It buys an asset when its fast
  average of closes (60 bars) crosses above its slow average (180
  bars) while the asset is also up over the last 240 bars, holds up
  to 30% of equity per asset, and gets out when the fast average
  falls back below the slow one, when the price trails 80 bps off
  its peak since entry, or when the gain reaches 2%. Slow entries
  skip the flat first hours and only ride moves that already exist.

* The swing sleeve harvests the noise the core ignores. It buys a
  small 10% slice when the price dips 30 bps or more below its
  60-bar average while ticking back up, and sells it when the price
  recovers to that average, or at +80 bps over cost, or at -150 bps
  under cost. The slice is small because most dips are just noise,
  and the stop keeps one bad dip from eating the core's profit.

The two sleeves are tracked separately from the fills the harness
reports, so a swing sale never touches the core and a core sale never
touches the swing. No new position opens in the last hour of the
window, and after an exit the same sleeve waits before re-entering,
so one whipsaw cannot churn the account.
"""

import json
import sys

# --- tunables -------------------------------------------------------------
FAST_LEN = 60           # bars in the fast average of closes
SLOW_LEN = 180          # bars in the slow average of closes
TREND_LEN = 240         # bars for the drift filter
TREND_MIN_BPS = 10      # core entry needs +0.10% over TREND_LEN bars
CORE_BPS = 3000         # core sleeve: up to 30% of equity per asset
SWING_BPS = 1000        # swing sleeve: up to 10% of equity per asset
REF_LEN = 60            # bars in the swing reference average
DIP_BPS = 30            # swing entry: 0.30% below the reference average
SWING_PROFIT_BPS = 80   # swing exit at +0.80% over average cost
SWING_STOP_BPS = 150    # swing exit at -1.50% under average cost
TRAIL_BPS = 80          # core exit when 0.80% below the peak since entry
TAKE_PROFIT_BPS = 200   # core exit at +2.00% over average cost
CORE_COOLDOWN = 30      # bars to wait after a core exit before re-entering
SWING_COOLDOWN = 10     # bars to wait after a swing exit before re-entering
NO_NEW_BARS = 60        # do not open new positions in the last 60 bars
MIN_BUY_QUOTE = 10_000_000  # smallest buy: 10 USDC
MAX_SLIPPAGE_BPS = 200      # 2%: a 1-minute gap wider than this rejects


class AssetState:
    """Per-symbol closes and sleeve memory, all plain integers."""

    def __init__(self):
        self.closes = []          # close prices, oldest first
        self.fast_sum = 0         # sum of the last FAST_LEN closes
        self.slow_sum = 0         # sum of the last SLOW_LEN closes
        self.ref_sum = 0          # sum of the last REF_LEN closes
        self.prev_above = None    # fast-vs-slow relation on the last bar
        self.prev_close = 0
        self.peak = 0             # highest close seen while core is held
        self.core_cooldown = 0
        self.swing_cooldown = 0
        self.core_qty = 0         # raw units held by the core sleeve
        self.swing_qty = 0        # raw units held by the swing sleeve

    def push(self, close):
        self.closes.append(close)
        self.fast_sum += close
        self.slow_sum += close
        self.ref_sum += close
        if len(self.closes) > FAST_LEN:
            self.fast_sum -= self.closes[-FAST_LEN - 1]
        if len(self.closes) > SLOW_LEN:
            self.slow_sum -= self.closes[-SLOW_LEN - 1]
        if len(self.closes) > REF_LEN:
            self.ref_sum -= self.closes[-REF_LEN - 1]

    def ready(self):
        return len(self.closes) >= SLOW_LEN

    def fast_above_slow(self):
        # fast_sum / FAST_LEN > slow_sum / SLOW_LEN, cross-multiplied
        return self.fast_sum * SLOW_LEN > self.slow_sum * FAST_LEN

    def ref_average(self):
        return self.ref_sum // REF_LEN

    def drift_bps(self):
        """Return over TREND_LEN bars, in basis points (integer)."""
        if len(self.closes) <= TREND_LEN:
            return 0
        old = self.closes[-TREND_LEN - 1]
        new = self.closes[-1]
        if old <= 0:
            return 0
        return (new - old) * 10000 // old


class Bot:
    def __init__(self, hello):
        self.symbols = [s["symbol"] for s in hello["symbols"]]
        self.scale = {}
        for s in hello["symbols"]:
            # value in quote units of qty raw units at price p:
            # qty * p * 10**quote_scale // 10**(qty_scale + price_scale)
            self.scale[s["symbol"]] = (
                s["qty_scale"],
                s["price_scale"],
                hello["capital"]["quote_scale"],
            )
        self.capital = int(hello["capital"]["quote_units"])
        self.max_weight_bps = int(hello["caps"]["max_weight_bps"])
        self.min_notional = int(hello["fees"]["min_notional_quote_units"])
        self.state = {sym: AssetState() for sym in self.symbols}
        self.order_no = 0
        self.bars_seen = 0

    def value_quote(self, symbol, qty, price):
        qs, ps, qts = self.scale[symbol]
        return qty * price * (10 ** qts) // (10 ** (qs + ps))

    def avg_cost_price(self, symbol, qty, cost_quote):
        """Average cost per token, in the bar price's integer units."""
        qs, ps, qts = self.scale[symbol]
        if qty <= 0:
            return 0
        return cost_quote * (10 ** (qs + ps)) // (qty * (10 ** qts))

    def gain_bps(self, symbol, qty, cost_quote, close):
        cost_price = self.avg_cost_price(symbol, qty, cost_quote)
        if cost_price <= 0:
            return 0
        return (close - cost_price) * 10000 // cost_price

    def _buy(self, sleeve, symbol, notional):
        self.order_no += 1
        return {
            "side": "buy",
            "client_id": "%s%d-%s" % (sleeve, self.order_no, symbol),
            "symbol": symbol,
            "notional_quote_units": str(notional),
            "max_slippage_bps": MAX_SLIPPAGE_BPS,
        }

    def _sell(self, sleeve, symbol, qty):
        self.order_no += 1
        return {
            "side": "sell",
            "client_id": "%s%d-%s" % (sleeve, self.order_no, symbol),
            "symbol": symbol,
            "qty": str(qty),
            "max_slippage_bps": MAX_SLIPPAGE_BPS,
        }

    def _reconcile(self, fills):
        """Track each sleeve's quantity from the fills just reported."""
        for fill in fills:
            if fill["status"] != "filled":
                continue
            st = self.state[fill["symbol"]]
            qty = int(fill["qty"])
            if fill["client_id"].startswith("c"):
                if fill["side"] == "buy":
                    st.core_qty += qty
                else:
                    st.core_qty = max(0, st.core_qty - qty)
            elif fill["client_id"].startswith("w"):
                if fill["side"] == "buy":
                    st.swing_qty += qty
                else:
                    st.swing_qty = max(0, st.swing_qty - qty)

    def decide(self, batch):
        orders = []
        account = batch["account"]
        cash = int(account["cash_quote_units"])
        equity = int(account["equity_quote_units"])
        positions = {
            p["symbol"]: (int(p["qty"]), int(p["cost_quote_units"]))
            for p in account["positions"]
        }
        self._reconcile(batch["fills"])
        bars = {b["symbol"]: int(b["c"]) for b in batch["bars"]}
        self.bars_seen += 1
        bars_left = 1440 - self.bars_seen  # window is 1440 one-minute bars

        for symbol in self.symbols:
            st = self.state[symbol]
            if symbol not in bars:
                continue
            close = bars[symbol]
            rising = st.prev_close != 0 and close > st.prev_close
            st.prev_close = close
            st.push(close)
            qty, cost = positions.get(symbol, (0, 0))
            if st.core_qty > 0 and close > st.peak:
                st.peak = close
            if st.core_cooldown > 0:
                st.core_cooldown -= 1
            if st.swing_cooldown > 0:
                st.swing_cooldown -= 1
            if not st.ready():
                continue

            above = st.fast_above_slow()
            crossed_up = st.prev_above is False and above
            crossed_down = st.prev_above is True and not above
            st.prev_above = above

            # --- core exit: trend broken, trailing stop, or take profit ---
            if st.core_qty > 0:
                gain = self.gain_bps(symbol, qty, cost, close)
                trail_hit = st.peak > 0 and close * 10000 <= st.peak * (
                    10000 - TRAIL_BPS
                )
                if crossed_down or trail_hit or gain >= TAKE_PROFIT_BPS:
                    orders.append(self._sell("c", symbol, st.core_qty))
                    st.core_cooldown = CORE_COOLDOWN
                    st.peak = 0

            # --- swing exit: recovered to the average, profit, or stop ---
            if st.swing_qty > 0:
                gain = self.gain_bps(symbol, qty, cost, close)
                if (
                    close >= st.ref_average()
                    or gain >= SWING_PROFIT_BPS
                    or gain <= -SWING_STOP_BPS
                ):
                    orders.append(self._sell("w", symbol, st.swing_qty))
                    st.swing_cooldown = SWING_COOLDOWN

            if bars_left <= NO_NEW_BARS:
                continue

            # --- core entry: fresh cross up with the drift behind it ---
            if (
                st.core_qty == 0
                and st.core_cooldown == 0
                and crossed_up
                and st.drift_bps() >= TREND_MIN_BPS
            ):
                target = equity * CORE_BPS // 10000
                cap = equity * self.max_weight_bps // 10000
                if target > cap:
                    target = cap
                notional = target - self.value_quote(symbol, st.core_qty, close)
                if notional >= max(self.min_notional, MIN_BUY_QUOTE):
                    notional = min(notional, cash)
                    if notional >= max(self.min_notional, MIN_BUY_QUOTE):
                        orders.append(self._buy("c", symbol, notional))
                        st.peak = close

            # --- swing entry: a dip below the average, ticking back up ---
            if st.swing_qty == 0 and st.swing_cooldown == 0:
                ref = st.ref_average()
                dip = (ref - close) * 10000 // ref if ref > 0 else 0
                if dip >= DIP_BPS and rising:
                    target = equity * SWING_BPS // 10000
                    cap = equity * self.max_weight_bps // 10000
                    if target > cap:
                        target = cap
                    notional = target - self.value_quote(symbol, st.swing_qty, close)
                    if notional >= max(self.min_notional, MIN_BUY_QUOTE):
                        notional = min(notional, cash)
                        if notional >= max(self.min_notional, MIN_BUY_QUOTE):
                            orders.append(self._buy("w", symbol, notional))
        return orders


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
        elif kind == "batch":
            orders = bot.decide(msg) if bot is not None else []
            out.write(
                json.dumps(
                    {"type": "reply", "seq": msg["seq"], "orders": orders},
                    separators=(",", ":"),
                )
                + "\n"
            )
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
