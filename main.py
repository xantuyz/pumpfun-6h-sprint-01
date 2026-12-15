"""Deterministic pump.fun paper-trading bot for agent-fun/replay/v2.

Strategy in one paragraph: buy broad, fresh momentum on the bonding curve
only after several distinct buyers have pushed real reserves into a liquid
range, size by the harness order cap (never by hope), and leave mechanically
-- take-profit, trailing stop, hard stop, time stop, or flow reversal.
A late-window guardrail mode loosens entry quality (smaller probes) only
when the 20-coin round-trip minimum is at risk. No clock, no randomness,
no network: identical batches always produce identical orders.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bot  # noqa: E402

SOL = 1_000_000_000

# --- entry gates -----------------------------------------------------------
MIN_REAL_SOL = 9.0          # below this the 1%-of-reserve cap starves size
MAX_REAL_SOL = 60.0         # near graduation the remaining curve upside thins
FLOW_SLOTS = 160            # recent-flow lookback, in slots
MIN_BUYS = 7                # trades, not just one whale
MIN_BUYERS = 5              # distinct wallets behind those buys
MIN_BUY_SOL = 1.5           # aggregate recent buy pressure
MAX_SELL_RATIO = 0.30       # recent sell SOL / recent buy SOL ceiling
MIN_RISE = 0.03             # price must already be moving up over the window
MAX_RISE = 0.50             # but not parabolic (chasing tops pays the exit)
MAX_FROM_FIRST = 6.0        # price vs first seen: skip already-ran coins
BIG_SELL_SOL = 1.4          # a single recent dump vetoes entry
CREATOR_SELL_VETO = True

# --- sizing / risk ---------------------------------------------------------
TARGET_SOL = 0.55           # nominal ticket when the cap allows it
MIN_TICKET_SOL = 0.035      # below this fees and impact eat the trade
MAX_BUYS_PER_BATCH = 2
MAX_ENTRIES_PER_MINT = 1
COOLDOWN_SLOTS = 700
SLIPPAGE_BPS = 900

# --- exits -----------------------------------------------------------------
TAKE_PROFIT = 0.11
TRAIL_ARM = 0.07            # trailing stop arms after this gain
TRAIL_GAP = 0.045           # ...and exits this far below the peak mark
STOP_LOSS = -0.06
TIME_STOP_SLOTS = 220
REVERSAL_DROP = 0.07        # from peak, with sell flow dominant

# --- window / guardrail ----------------------------------------------------
STOP_NEW_AFTER = 88_000     # slots from first batch (~6h window, dev-calibrated)
FLATTEN_AFTER = 97_000
GUARDRAIL_COINS = 24        # aim above the 20-coin minimum bar
GUARDRAIL_START = 34_000    # elapsed slots after which probes may loosen


class Coin:
    """Per-mint rolling state: price marks and recent trade flow."""

    __slots__ = (
        "first_price", "marks", "flow", "creator", "creator_sold",
        "last_big_sell_slot", "entries", "cooldown_until", "blacklisted",
    )

    def __init__(self, price):
        self.first_price = price
        self.marks = deque()          # (slot, price), pruned to FLOW_SLOTS+
        self.flow = deque()           # (slot, is_buy, sol, user)
        self.creator = None
        self.creator_sold = False
        self.last_big_sell_slot = -10**9
        self.entries = 0
        self.cooldown_until = -1
        self.blacklisted = False


class Held:
    __slots__ = ("entry_slot", "entry_price", "peak_price", "cost", "selling")

    def __init__(self, slot, price, cost):
        self.entry_slot = slot
        self.entry_price = price
        self.peak_price = price
        self.cost = cost
        self.selling = False


coins = {}
held = {}
pending_buy = {}      # mint -> (slot, price, quote_lamports)
round_tripped = set()
first_slot = None
order_seq = 0


def price_of(curve):
    if curve.virtual_token_reserves <= 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def prune(coin, slot):
    horizon = slot - FLOW_SLOTS - 40
    while coin.marks and coin.marks[0][0] < horizon:
        coin.marks.popleft()
    while coin.flow and coin.flow[0][0] < slot - FLOW_SLOTS:
        coin.flow.popleft()


def flow_stats(coin, slot):
    buys = sells = 0
    buy_sol = sell_sol = 0.0
    buyers = set()
    recent_sell_sol = 0.0
    for fslot, is_buy, sol, user in coin.flow:
        if is_buy:
            buys += 1
            buy_sol += sol
            buyers.add(user)
        else:
            sells += 1
            sell_sol += sol
            if fslot >= slot - 60:
                recent_sell_sol += sol
    return buys, sells, buy_sol, sell_sol, len(buyers), recent_sell_sol


def window_rise(coin, price):
    if not coin.marks:
        return 0.0
    base = coin.marks[0][1]
    if base <= 0:
        return 0.0
    return price / base - 1.0


def entry_score(state, mint, slot, loosen):
    """Return (score, ticket_lamports) or None when the coin is not buyable."""
    curve = state.curves.get(mint)
    coin = coins.get(mint)
    if curve is None or coin is None or curve.complete:
        return None
    if coin.blacklisted or coin.entries >= MAX_ENTRIES_PER_MINT:
        return None
    if slot < coin.cooldown_until or mint in held or mint in pending_buy:
        return None
    if CREATOR_SELL_VETO and coin.creator_sold:
        return None
    if slot - coin.last_big_sell_slot < 90:
        return None
    real_sol = curve.real_quote_reserves / SOL
    min_real = 4.5 if loosen else MIN_REAL_SOL
    if not (min_real <= real_sol <= MAX_REAL_SOL):
        return None
    price = price_of(curve)
    if price <= 0 or coin.first_price <= 0:
        return None
    if price / coin.first_price > MAX_FROM_FIRST:
        return None
    buys, _sells, buy_sol, sell_sol, buyers, _recent = flow_stats(coin, slot)
    need_buys = 6 if loosen else MIN_BUYS
    need_buyers = 4 if loosen else MIN_BUYERS
    need_flow = 1.2 if loosen else MIN_BUY_SOL
    if buys < need_buys or buyers < need_buyers or buy_sol < need_flow:
        return None
    if buy_sol > 0 and sell_sol / buy_sol > (0.45 if loosen else MAX_SELL_RATIO):
        return None
    rise = window_rise(coin, price)
    if not ((0.02 if loosen else MIN_RISE) <= rise <= MAX_RISE):
        return None
    cap = state.max_buy_lamports(mint)
    # Flat fractional-cap sizing: a near-cap ticket pays its own price
    # impact twice (in and out), which dev grading showed erases the edge.
    ticket = min(int(TARGET_SOL * SOL), int(cap * 0.62))
    if ticket < int(MIN_TICKET_SOL * SOL):
        return None
    # Prefer broad flow, strong-but-not-extreme rise, deeper reserves.
    score = (
        min(buyers, 20) * 1.0
        + min(buy_sol, 12.0) * 0.8
        + min(rise, 0.6) * 14.0
        + min(real_sol, 60.0) * 0.08
        - (sell_sol / buy_sol if buy_sol else 0.0) * 6.0
    )
    return score, ticket, price


def exit_reason(state, mint, slot, elapsed):
    pos = held[mint]
    curve = state.curves.get(mint)
    if curve is None:
        return None
    price = price_of(curve)
    if price <= 0 or pos.entry_price <= 0:
        return None
    pos.peak_price = max(pos.peak_price, price)
    gain = price / pos.entry_price - 1.0
    peak_gain = pos.peak_price / pos.entry_price - 1.0
    from_peak = price / pos.peak_price - 1.0 if pos.peak_price > 0 else 0.0
    if elapsed >= FLATTEN_AFTER:
        return "flatten"
    if gain >= TAKE_PROFIT:
        return "take_profit"
    if gain <= STOP_LOSS:
        return "stop_loss"
    if peak_gain >= TRAIL_ARM and from_peak <= -TRAIL_GAP:
        return "trailing"
    if slot - pos.entry_slot >= TIME_STOP_SLOTS:
        return "time_stop"
    coin = coins.get(mint)
    if coin is not None and from_peak <= -REVERSAL_DROP:
        _b, _s, buy_sol, sell_sol, _buyers, recent_sell = flow_stats(coin, slot)
        if recent_sell > 0.8 and sell_sol > buy_sol * 0.8:
            return "reversal"
    return None


def absorb_events(batch):
    slot = batch["slot"]
    for event in batch["events"]:
        kind = event["event"]
        mint = event["mint"]
        if kind == "CreateEvent":
            vq = int(event["virtual_quote_reserves"])
            vt = int(event["virtual_token_reserves"])
            coin = coins.setdefault(mint, Coin(vq / vt if vt else 0.0))
            coin.creator = event.get("creator") or event.get("user")
        elif kind == "TradeEvent":
            vq = int(event["virtual_quote_reserves"])
            vt = int(event["virtual_token_reserves"])
            price = vq / vt if vt else 0.0
            coin = coins.setdefault(mint, Coin(price))
            if coin.creator is None:
                coin.creator = event.get("creator")
            sol = int(event["sol_amount"]) / SOL
            is_buy = bool(event["is_buy"])
            coin.flow.append((event["slot"], is_buy, sol, event["user"]))
            if not coin.marks or coin.marks[-1][0] != event["slot"]:
                coin.marks.append((event["slot"], price))
            else:
                coin.marks[-1] = (event["slot"], price)
            if not is_buy:
                if sol >= BIG_SELL_SOL:
                    coin.last_big_sell_slot = event["slot"]
                if coin.creator and event["user"] == coin.creator:
                    coin.creator_sold = True
            prune(coin, slot)


def absorb_fills(state, batch):
    for fill in batch["fills"]:
        mint = fill["mint"]
        if fill["side"] == "buy":
            pending = pending_buy.pop(mint, None)
            if fill["status"] == "filled" and pending is not None:
                slot, price, _quote = pending
                cost = int(fill["quote_lamports"]) + int(fill["fee_lamports"])
                held[mint] = Held(slot, price, cost)
                if mint in coins:
                    coins[mint].entries += 1
            elif mint in coins:
                coins[mint].cooldown_until = batch["slot"] + 250
        else:
            if fill["status"] == "filled":
                pos = held.pop(mint, None)
                round_tripped.add(mint)
                if mint in coins:
                    coins[mint].cooldown_until = batch["slot"] + COOLDOWN_SLOTS
                    if pos is not None and pos.cost > 0:
                        proceeds = int(fill["quote_lamports"]) - int(fill["fee_lamports"])
                        if proceeds < pos.cost * 0.88:
                            coins[mint].blacklisted = True
            elif mint in held:
                held[mint].selling = False


def on_batch(state, batch):
    global first_slot, order_seq
    slot = batch["slot"]
    if first_slot is None:
        first_slot = slot
    elapsed = slot - first_slot
    absorb_events(batch)
    absorb_fills(state, batch)
    # Positions the harness closed itself (complete/flatten) leave `held`.
    for mint in list(held):
        if mint not in state.positions and mint not in pending_buy:
            held.pop(mint, None)
            round_tripped.add(mint)

    orders = []
    # Exits first: freeing a slot is worth more than a fresh entry.
    for mint in sorted(held):
        pos = held[mint]
        if pos.selling or mint not in state.positions:
            continue
        reason = exit_reason(state, mint, slot, elapsed)
        if reason is None:
            continue
        pos.selling = True
        orders.append({
            "side": "sell",
            "mint": mint,
            "token_amount": state.positions[mint].token_amount,
            "max_slippage_bps": SLIPPAGE_BPS,
        })

    if elapsed < STOP_NEW_AFTER and len(orders) < 8:
        committed = state.committed_position_count()
        room = state.hello["caps"]["max_open_positions"] - committed
        loosen = (
            elapsed >= GUARDRAIL_START
            and len(round_tripped) + len(held) < GUARDRAIL_COINS
        )
        if room > 0:
            touched = {e["mint"] for e in batch["events"] if e["event"] == "TradeEvent"}
            candidates = []
            for mint in touched:
                got = entry_score(state, mint, slot, loosen)
                if got is not None:
                    candidates.append((got[0], mint, got[1], got[2]))
            candidates.sort(key=lambda c: (-c[0], c[1]))
            free_cash = state.free_cash_lamports()
            buys = 0
            for _score, mint, ticket, price in candidates:
                if buys >= min(MAX_BUYS_PER_BATCH, room):
                    break
                ticket = min(ticket, int(free_cash * 0.45))
                if ticket < int(MIN_TICKET_SOL * SOL):
                    continue
                free_cash -= ticket + state.tx_fee_lamports()
                pending_buy[mint] = (slot, price, ticket)
                orders.append({
                    "side": "buy",
                    "mint": mint,
                    "quote_lamports": ticket,
                    "max_slippage_bps": SLIPPAGE_BPS,
                })
                buys += 1
    order_seq += len(orders)
    return orders[: state.hello["caps"]["max_orders_per_batch"]]


if __name__ == "__main__":
    makefun_bot.run(on_batch)
