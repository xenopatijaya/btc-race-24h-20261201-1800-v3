"""Vol-Guarded Slow Trend v3 for the 24h BTC race (bars-replay/v1).

The harness sends hello once, then one batch per 1-minute bar; this bot
answers every batch with its orders for the next bar's open.

Core (inherited from v1/v2): an EMA trend scale (fast 40 / slow 195 on
closes) with a volatility-scaled deadband and hold-in-neutral hysteresis,
so it rides multi-hour trends, sits flat through downtrends, and does not
churn in chop. Position moves toward its target in $300 steps, one order
per bar, which keeps constant-product impact tiny. A tiered drawdown
brake caps exposure while equity sits below its peak (2/3 beyond 1.5%
drawdown, 1/3 beyond that, flat beyond 2%), releasing as the drawdown
heals. All indicator math is fixed-point integer arithmetic, so every
execution makes bit-identical decisions.

v3 capture improvements (each validated on the dev window plus a
robustness suite of cold blocks, a sign-flipped mirror, sliding windows
and block bootstrap):
  - Trough entry: while the slow spread is still negative, a bounce of
    50-120 bps off the 120-bar low (low at least 5 bars old, short
    momentum up, price above the 10-bar EMA) opens a 60%-size position
    guarded by a tight 35 bps trailing stop. It scales to full size when
    the 60-bar return confirms while price is still near the low, and is
    promoted by the main trend signal. A second leg after a profitable
    exit enters at full size on the same bounce signal; after a losing
    exit it stays out.
  - Fade exit: once a trend position is up at least 4%, it exits when
    the EMA spread fades below 3.25x rolling volatility instead of
    waiting for a full inversion, selling into the plateau rather than
    the cliff.
  - Trailing stop with latch: a 100 bps trailing stop exits the main
    leg and stays out until the trend state flips down or a fresh
    trough entry fires, so one pullback cannot whipsaw the position.
  - Brake reset on confirmed re-entry: a momentum-confirmed trough
    entry starts a fresh risk regime (brake latch cleared, equity peak
    reset), so the brake does not throttle the second leg of a trend.
"""
import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYMBOL = "CBBTC"
BPS = 10000
SCALE = 1_000_000
MIN_NOTIONAL = 100_000_000  # $100 in raw quote units

# --- core trend parameters ---
FAST = 40
SLOW = 195
WARMUP = 181            # bars before the main trend state can flip
STEP = 300_000_000      # $300 per bar toward the target
TRADE_THRESH = 100_000_000
UP_DB_X100 = 400        # up deadband = 4.00 x rolling volatility
DOWN_DB_X100 = 85       # down deadband = 0.85 x rolling volatility
VOL_WIN = 120
VOL_CAP_BPS = 12        # no new up entries while realized vol exceeds this (chaos filter)
IMPACT_GUARD_BPS = 50
MAX_SLIP = 100
PACE_BAR = 1200         # guardrail insurance: one small buy if never traded by here
PACE_AMT = 100_000_000
START_CASH = 1_000_000_000

# --- drawdown brake (tiered release) ---
BRAKE_DD_BPS = 100      # brake engages beyond this equity drawdown
BRAKE_TIER1_DD = 75     # at or below this drawdown the brake fully releases
BRAKE_TIER2_DD = 150    # at or below this drawdown the cap is 2/3
BRAKE_TIER2_NUM = 2
BRAKE_TIER2_DEN = 3
BRAKE_CAP_NUM = 1       # deeper than tier2: cap 1/3
BRAKE_CAP_DEN = 3
BRAKE_DEEP_DD = 200     # beyond this drawdown: flat

# --- trailing stop ---
TRAIL_BPS = 100         # main-leg trailing stop below max close since entry
EARLY_TRAIL_BPS = 35    # trough-leg trailing stop

# --- fade exit ---
FADE_EXIT_X100 = 325    # exit when spread < 3.25 x volatility ...
FADE_PROFIT_BPS = 400   # ... once the position is up at least this much
FADE_SUSTAIN_BARS = 60  # ... sustained for this many consecutive bars (mature profit only)

# --- trough entry ---
FAST2 = 10              # confirmation EMA for trough entries
EARLY_START = 90        # first bar a trough entry may fire
EARLY_BOUNCE_BPS = 50   # bounce off the 120-bar low required
EARLY_MAX_BOUNCE_BPS = 120  # ... but not already extended beyond this
EARLY_LOW_WIN = 120
EARLY_LOW_AGE_MIN = 5   # the low must be at least this many bars old
EARLY_MIN_RATIO = -650  # slow spread / vol floor (x100) at entry
EARLY_MOM_BPS = 20      # 30-bar momentum required (first leg)
EARLY_MOM_WIN = 30
EARLY_MOM2_BPS = 10     # 15-bar momentum required (second leg)
EARLY_MOM2_WIN = 15
EARLY_FRAC = 600        # first-leg size (permille of equity)
EARLY_FRAC2 = 1000      # second-leg size after a profitable exit
EARLY_MAX = 2           # at most two trough legs per window
EARLY_COOLDOWN = 240    # bars to wait after a trough leg stops out
EARLY_SCALE_BPS = 40    # scale to full when the 60-bar return exceeds this ...
EARLY_SCALE_WIN = 60
EARLY_SCALE_MAXDIST_BPS = 90  # ... while price is still within this of the low


class Bot:
    def __init__(self):
        self.ema_f = None
        self.ema_s = None
        self.ema_f2 = None
        self.closes = []
        self.state = "neutral"  # 'up' | 'down' | 'neutral'
        self.prev_state = "neutral"
        self.k = -1
        self.eq_peak = 0
        self.braked = False
        self.ever_held = False
        self.max_close_since_entry = 0
        self.trail_exit = False
        self.early_leg = False
        self.early_enter = False
        self.early_count = 0
        self.early_frac_now = EARLY_FRAC
        self.early_scaled = False
        self.early_cool_until = -1
        self.last_exit_profitable = False
        self.fade_sustain = 0

    def _ema(self, ema, close_scaled, n):
        return ema + (close_scaled - ema) * 2 // (n + 1)

    def _vol_bps(self):
        cs = self.closes[-(VOL_WIN + 1):]
        if len(cs) < 3:
            return 0
        rets = [(cs[i] - cs[i - 1]) * BPS // cs[i - 1] for i in range(1, len(cs))]
        m = sum(rets) // len(rets)
        var = sum((r - m) ** 2 for r in rets) // len(rets)
        return math.isqrt(var)

    def on_batch(self, state, batch):
        self.k += 1
        close = state.close(SYMBOL)
        if close is None:
            return []
        cs = close * SCALE
        if self.ema_f is None:
            self.ema_f = cs
            self.ema_s = cs
            self.ema_f2 = cs
        else:
            self.ema_f = self._ema(self.ema_f, cs, FAST)
            self.ema_s = self._ema(self.ema_s, cs, SLOW)
            self.ema_f2 = self._ema(self.ema_f2, cs, FAST2)
        self.closes.append(close)
        if self.k < EARLY_START:
            return []

        holding = state.positions.get(SYMBOL)
        qty = holding.qty if holding else 0
        cost = holding.cost if holding else 0
        pos_val = state.value(SYMBOL, qty, close)
        equity = state.cash + pos_val

        spread_bps = (self.ema_f - self.ema_s) * BPS // self.ema_s
        vol = self._vol_bps()
        ratio_x100 = spread_bps * 100 // max(vol, 1)
        up_db = max(1, vol * UP_DB_X100 // 100)
        down_db = max(1, vol * DOWN_DB_X100 // 100)
        main_active = self.k >= WARMUP

        # trend state with hold-in-neutral hysteresis; new up entries
        # are blocked while realized volatility is extreme
        if main_active and spread_bps > up_db and vol <= VOL_CAP_BPS:
            self.state = "up"
        elif main_active and spread_bps < -down_db:
            self.state = "down"
        if self.state == "down" and self.prev_state != "down" and qty > 0 and cost > 0:
            self.last_exit_profitable = close * qty > cost * 10**7
        self.prev_state = self.state

        # trough entry: bounce off the recent low while the slow spread
        # is still negative; second leg only after a profitable exit
        self.early_enter = False
        if self.state == "up":
            self.early_leg = False
        mom_win = EARLY_MOM2_WIN if self.early_count >= 1 else EARLY_MOM_WIN
        mom_bps = EARLY_MOM2_BPS if self.early_count >= 1 else EARLY_MOM_BPS
        if (not self.early_leg and self.state != "up" and qty == 0
                and self.k > self.early_cool_until and self.early_count < EARLY_MAX
                and not (self.early_count >= 1 and not self.last_exit_profitable)
                and ratio_x100 > EARLY_MIN_RATIO and cs > self.ema_f2
                and len(self.closes) > mom_win
                and (self.closes[-1] - self.closes[-1 - mom_win]) * BPS // self.closes[-1 - mom_win] > mom_bps):
            window = self.closes[-EARLY_LOW_WIN:]
            low = min(window)
            bounce_now = (close - low) * BPS // low
            low_age_ok = window.index(low) <= len(window) - 1 - EARLY_LOW_AGE_MIN
            if low_age_ok and EARLY_BOUNCE_BPS <= bounce_now <= EARLY_MAX_BOUNCE_BPS:
                self.early_leg = True
                self.early_enter = True
                self.early_scaled = False
                self.early_frac_now = EARLY_FRAC2 if self.early_count >= 1 else EARLY_FRAC
                self.early_count += 1
                self.trail_exit = False
                self.braked = False
                self.eq_peak = equity

        # pace fallback: guarantee at least one filled trade (the guardrail)
        if qty > 0:
            self.ever_held = True
        traded = self.ever_held or cost > 0 or state.cash != START_CASH
        if self.k >= PACE_BAR and not traded:
            amt = min(PACE_AMT, state.cash)
            depth = state.depth_at(SYMBOL)
            if amt >= MIN_NOTIONAL and not (depth and amt * BPS // depth[0] > IMPACT_GUARD_BPS):
                return [{"side": "buy", "symbol": SYMBOL,
                         "notional_quote_units": amt, "max_slippage_bps": MAX_SLIP}]

        if self.state == "up":
            target = equity
        elif self.state == "down":
            target = 0
        else:
            target = pos_val

        if self.early_leg and self.state != "up":
            if len(self.closes) > EARLY_SCALE_WIN:
                ret = (self.closes[-1] - self.closes[-1 - EARLY_SCALE_WIN]) * BPS // self.closes[-1 - EARLY_SCALE_WIN]
                if ret > EARLY_SCALE_BPS:
                    low = min(self.closes[-EARLY_LOW_WIN:])
                    if (close - low) * BPS // low <= EARLY_SCALE_MAXDIST_BPS:
                        self.early_scaled = True
            target = equity if self.early_scaled else equity * self.early_frac_now // 1000

        # fade exit: leave a sufficiently profitable trend once its
        # spread fades, instead of waiting for a full inversion; the
        # profit must be mature (sustained) so mid-trend spread dips
        # cannot trigger it
        if self.state == "up":
            if qty > 0 and cost > 0 and close * qty * BPS >= cost * 10**7 * (BPS + FADE_PROFIT_BPS):
                self.fade_sustain += 1
            else:
                self.fade_sustain = 0
            if (qty > 0 and cost > 0 and self.fade_sustain >= FADE_SUSTAIN_BARS
                    and spread_bps * 100 < vol * FADE_EXIT_X100):
                self.last_exit_profitable = True
                target = 0
                self.state = "neutral"
                self.trail_exit = True

        # trailing stop with latch: exit fully below the max close since
        # entry; stay out until the state flips down or a trough entry
        trail_thr = EARLY_TRAIL_BPS if self.early_leg else TRAIL_BPS
        if qty > 0:
            if close > self.max_close_since_entry:
                self.max_close_since_entry = close
            if (self.max_close_since_entry > 0
                    and (self.max_close_since_entry - close) * BPS // self.max_close_since_entry > trail_thr):
                if not self.trail_exit and cost > 0:
                    self.last_exit_profitable = close * qty > cost * 10**7
                if not self.trail_exit and self.early_leg:
                    self.early_leg = False
                    self.early_cool_until = self.k + EARLY_COOLDOWN
                self.trail_exit = True
        else:
            self.max_close_since_entry = 0
        if self.trail_exit:
            if self.state == "down":
                self.trail_exit = False
            else:
                target = 0

        # tiered drawdown brake
        if equity > self.eq_peak:
            self.eq_peak = equity
            self.braked = False
        elif self.eq_peak > 0 and (self.eq_peak - equity) * BPS // self.eq_peak > BRAKE_DD_BPS:
            self.braked = True
        if self.braked:
            dd_bps = (self.eq_peak - equity) * BPS // self.eq_peak if self.eq_peak > 0 else 0
            if dd_bps > BRAKE_DEEP_DD:
                target = 0
            elif dd_bps <= BRAKE_TIER1_DD:
                self.braked = False
            elif dd_bps <= BRAKE_TIER2_DD:
                target = min(target, equity * BRAKE_TIER2_NUM // BRAKE_TIER2_DEN)
            else:
                target = min(target, equity * BRAKE_CAP_NUM // BRAKE_CAP_DEN)

        step = STEP
        if self.early_enter:
            step = max(step, equity * self.early_frac_now // 1000)

        diff = target - pos_val
        if diff >= TRADE_THRESH:
            amt = min(diff, step, state.cash)
            if amt < MIN_NOTIONAL:
                return []
            depth = state.depth_at(SYMBOL)
            if depth and amt * BPS // depth[0] > IMPACT_GUARD_BPS:
                return []
            return [{"side": "buy", "symbol": SYMBOL,
                     "notional_quote_units": amt, "max_slippage_bps": MAX_SLIP}]
        if diff <= -TRADE_THRESH or (target == 0 and pos_val > 0 and diff < 0):
            if qty <= 0:
                return []
            want = min(-diff, step) if diff <= -TRADE_THRESH else pos_val
            # ceiling sizing so the sell clears the $100 minimum notional
            q = (want * 10**7 + close - 1) // close + 10
            if q >= qty:
                q = qty
            else:
                val = (q * close * 1_000_000) // 10**13
                if val < MIN_NOTIONAL:
                    q = (MIN_NOTIONAL * 10**7 + close - 1) // close + 10
                    if q > qty:
                        q = qty
            return [{"side": "sell", "symbol": SYMBOL,
                     "qty": q, "max_slippage_bps": MAX_SLIP}]
        return []


_bot = Bot()
makefun_bars.run(_bot.on_batch)
