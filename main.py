"""Second-Wave Migration: deterministic pump.fun paper-trading bot.

Thesis: slot-0 bundles are mostly exit liquidity for insiders. This bot
waits for ignition instead: the first batch in which a young curve's real
SOL reserve crosses 26 SOL, with net buying still positive over the last
30 slots, at least three distinct buyers, and no creator selling. Crossing
that level that early takes broad demand, not one wallet; buying the cross
(rather than any later moment above the level) avoids chasing exhausted
curves. Adds accumulate only near the entry price while flow stays
positive, never averaging down and never chasing a vertical.

Risk shape (tournament, top-10 paid):
- first clip 0.25 SOL, adds of 0.35 up to 2.2 SOL per coin, 9.5 SOL total
  exposure on 10 SOL paper capital;
- hard stop at -15%, trailing stop armed at +15% exiting on a 22%
  give-back, creator-dump exit, and a 1500-slot time stop;
- at most 4 momentum positions (the 5th slot is kept for guardrail probes),
  bounded total exposure, bounded per-coin cost;
- tiny probe round trips paced by elapsed block time guarantee the
  >=20-coin / >=0.01 SOL round-trip guardrail even in a quiet final window
  where few curves pass the momentum filter.

Deterministic: no clock, no randomness, insertion-ordered iteration only.
Paper money only, inside the make.fun replay harness.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

# --- entry filter -----------------------------------------------------------
MIN_AGE_SLOTS = 15            # let the slot-0 bundle reveal itself first
MAX_AGE_SLOTS = 120           # ignition must be early; stale curves rarely leg
CROSS_RESERVE_SOL = 26.0      # first cross of this real-SOL level = ignition
MAX_RESERVE_SOL = 40.0        # beyond this the easy multiple is gone
FLOW_WINDOW = 30              # slots of tape used for net-flow / breadth
MIN_NET_FLOW_SOL = 0.5        # net buys minus sells inside the window
MIN_BUYERS = 3                # distinct buying wallets in the window
MAX_BUYER_SHARE = 0.85        # one wallet must not be the whole "wave"
MIN_PRICE_UP = 0.02           # rising, but ...
MAX_PRICE_UP = 2.00           # ... not already vertical inside one window
CREATOR_SELL_SOL = 1.0        # any creator sell this big in-window vetoes

# --- sizing -----------------------------------------------------------------
INITIAL_SOL = 0.25
ADD_SOL = 0.35
MAX_COIN_SOL = 2.20
MAX_EXPOSURE_SOL = 9.5
MAX_MAIN_POSITIONS = 4
ADD_BAND = 1.10               # accumulate near entry, never chase a vertical
BUY_SLIPPAGE_BPS = 1500

# --- exits ------------------------------------------------------------------
STOP_LOSS = 0.85              # sell whole position at -15% vs cost
TRAIL_ARM = 1.15              # trailing stop arms at +15%
TRAIL_KEEP = 0.78             # then exit on a 22% give-back from the peak
MAX_HOLD_SLOTS = 1500
REENTRY_COOLDOWN = 300
MAX_ENTRIES_PER_COIN = 2

# --- guardrail probes -------------------------------------------------------
PROBE_SOL = 0.011             # just above the 0.01 SOL round-trip minimum
PROBE_TARGET = 34             # coins to have round-tripped by ~6h
PROBE_PACE_SECS = 6 * 3600
PROBE_MIN_RESERVE_SOL = 5.0


class Tape:
    """Rolling per-curve tape: recent trades plus identity facts."""

    __slots__ = ("creator", "created_slot", "trades", "entries", "cooldown_until",
                 "peak_value", "entry_slot", "last_buy_price", "is_probe",
                 "creator_dumped", "prev_reserve", "first_price")

    def __init__(self, creator, created_slot):
        self.creator = creator
        self.created_slot = created_slot
        self.trades = deque()          # (slot, is_buy, sol, user, price)
        self.entries = 0
        self.cooldown_until = -1
        self.peak_value = 0
        self.entry_slot = None
        self.last_buy_price = 0.0
        self.is_probe = False
        self.creator_dumped = False
        self.prev_reserve = 0.0
        self.first_price = 0.0


tapes = {}                # mint -> Tape, insertion ordered
first_block_time = None
round_tripped = set()     # mints with a completed buy+sell of >=0.01 SOL
bought_mints = {}         # mint -> largest buy lamports seen filled/sent
probe_pending = set()


def price_of(curve):
    if curve is None or curve.virtual_token_reserves <= 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def window_stats(tape, slot):
    """Net flow, breadth and price move over the trailing FLOW_WINDOW slots."""
    net = 0.0
    buyers = {}
    creator_sold = 0.0
    first_price = None
    last_price = None
    cutoff = slot - FLOW_WINDOW
    for (s, is_buy, sol, user, price) in tape.trades:
        if s < cutoff:
            continue
        if first_price is None:
            first_price = price
        last_price = price
        if is_buy:
            net += sol
            buyers[user] = buyers.get(user, 0.0) + sol
        else:
            net -= sol
            if user == tape.creator:
                creator_sold += sol
    return net, buyers, creator_sold, first_price, last_price


def entry_signal(state, mint, tape, slot):
    curve = state.curves.get(mint)
    if curve is None or curve.complete or tape.created_slot is None:
        return False
    age = slot - tape.created_slot
    if age < MIN_AGE_SLOTS or age > MAX_AGE_SLOTS:
        return False
    reserve = curve.real_quote_reserves / SOL
    # Ignition, not altitude: only the batch that first crosses the level.
    if not (tape.prev_reserve < CROSS_RESERVE_SOL <= reserve):
        return False
    if reserve > MAX_RESERVE_SOL:
        return False
    if tape.entries >= MAX_ENTRIES_PER_COIN or slot < tape.cooldown_until:
        return False
    net, buyers, creator_sold, first_price, last_price = window_stats(tape, slot)
    if net < MIN_NET_FLOW_SOL or len(buyers) < MIN_BUYERS:
        return False
    if creator_sold >= CREATOR_SELL_SOL:
        return False
    total_buy = sum(buyers.values())
    if total_buy <= 0 or max(buyers.values()) / total_buy > MAX_BUYER_SHARE:
        return False
    if not first_price or not last_price:
        return False
    move = last_price / first_price - 1.0
    return MIN_PRICE_UP <= move <= MAX_PRICE_UP


def on_batch(state, batch):
    global first_block_time
    slot = batch["slot"]
    orders = []
    caps = state.hello["caps"]
    max_orders = caps["max_orders_per_batch"]
    tx = state.tx_fee_lamports()

    # --- ingest events into tapes -------------------------------------------
    touched = []
    for e in batch["events"]:
        mint = e["mint"]
        bt = e.get("block_time")
        if bt is not None:
            bt = int(bt)
            if first_block_time is None:
                first_block_time = bt
        if e["event"] == "CreateEvent":
            if mint not in tapes:
                tapes[mint] = Tape(e.get("creator") or e.get("user"), e["slot"])
            continue
        tape = tapes.get(mint)
        if tape is None:
            tape = Tape(e.get("creator"), None)
            tapes[mint] = tape
        if e["event"] == "TradeEvent":
            curve = state.curves.get(mint)
            sol = int(e.get("sol_amount") or e.get("quote_amount") or 0) / SOL
            tape.trades.append((e["slot"], bool(e["is_buy"]), sol,
                                e.get("user"), price_of(curve)))
            while tape.trades and tape.trades[0][0] < slot - FLOW_WINDOW - 5:
                tape.trades.popleft()
            if not e["is_buy"]:
                if e.get("user") == tape.creator and sol >= CREATOR_SELL_SOL:
                    tape.creator_dumped = True
            touched.append(mint)

    # --- fills: track completed round trips ---------------------------------
    for f in batch.get("fills", []):
        mint = f["mint"]
        if f.get("status") != "filled":
            probe_pending.discard(mint)
            continue
        if f["side"] == "buy":
            amt = int(f.get("quote_lamports") or 0)
            if amt > bought_mints.get(mint, 0):
                bought_mints[mint] = amt
        elif f["side"] == "sell":
            if bought_mints.get(mint, 0) >= SOL // 100:
                round_tripped.add(mint)
            probe_pending.discard(mint)

    pending_sells = {p.order["mint"] for p in state.pending.values()
                     if p.order["side"] == "sell"}
    pending_buys = {p.order["mint"] for p in state.pending.values()
                    if p.order["side"] == "buy"}

    # --- exits first: they free slots and stop the bleeding ------------------
    for mint, holding in list(state.positions.items()):
        if len(orders) >= max_orders or mint in pending_sells:
            continue
        tape = tapes.get(mint)
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        value = holding.token_amount * price_of(curve)
        cost = holding.cost_lamports
        if tape is not None:
            tape.peak_value = max(tape.peak_value, value)
        reason = False
        if tape is not None and tape.is_probe:
            reason = True                      # probes sell as soon as landed
        elif cost > 0 and value <= cost * STOP_LOSS:
            reason = True
        elif tape is not None and tape.creator_dumped:
            reason = True
        elif (tape is not None and tape.peak_value >= cost * TRAIL_ARM
              and value <= tape.peak_value * TRAIL_KEEP):
            reason = True
        elif (tape is not None and tape.entry_slot is not None
              and slot - tape.entry_slot >= MAX_HOLD_SLOTS):
            reason = True
        if reason:
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": holding.token_amount,
                           "max_slippage_bps": 10000})
            if tape is not None:
                tape.cooldown_until = slot + REENTRY_COOLDOWN
                tape.creator_dumped = False
                tape.peak_value = 0
                tape.entry_slot = None
                tape.is_probe = False

    # --- exposure / slot accounting ------------------------------------------
    exposure = sum(h.cost_lamports for h in state.positions.values()) / SOL
    for p in state.pending.values():
        if p.order["side"] == "buy":
            exposure += int(p.order["quote_lamports"]) / SOL
    main_open = sum(1 for m in state.positions
                    if not (tapes.get(m) and tapes[m].is_probe))
    main_open += sum(1 for m in pending_buys
                     if m not in state.positions
                     and not (tapes.get(m) and tapes[m].is_probe))
    free = state.free_cash_lamports()

    def try_buy(mint, want_sol, is_probe):
        nonlocal free, exposure
        if len(orders) >= max_orders:
            return False
        cap = state.max_buy_lamports(mint)
        amount = min(int(want_sol * SOL), cap)
        if amount < SOL // 200:                # below 0.005 SOL: not worth fees
            return False
        if free < amount + tx:
            return False
        orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                       "max_slippage_bps": BUY_SLIPPAGE_BPS})
        free -= amount + tx
        exposure += amount / SOL
        tape = tapes[mint]
        tape.is_probe = is_probe
        if not is_probe:
            tape.last_buy_price = price_of(state.curves.get(mint))
            if tape.entry_slot is None:
                tape.entry_slot = slot
                tape.entries += 1
                tape.peak_value = 0
                tape.first_price = tape.last_buy_price
                # Dump flags from before we held it must not exit us instantly.
                tape.creator_dumped = False
        else:
            probe_pending.add(mint)
        return True

    # --- pyramid into strength ----------------------------------------------
    for mint, holding in list(state.positions.items()):
        tape = tapes.get(mint)
        if tape is None or tape.is_probe or mint in pending_buys:
            continue
        if holding.cost_lamports / SOL >= MAX_COIN_SOL:
            continue
        if exposure >= MAX_EXPOSURE_SOL:
            break
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        value = holding.token_amount * price_of(curve)
        if value < holding.cost_lamports * 0.98:
            continue                           # never average down
        if not (tape.first_price * 0.95 <= price_of(curve)
                <= tape.first_price * ADD_BAND):
            continue                           # accumulate near entry only
        net, _, creator_sold, _, _ = window_stats(tape, slot)
        if net <= 0 or creator_sold >= CREATOR_SELL_SOL:
            continue
        want = min(ADD_SOL, MAX_COIN_SOL - holding.cost_lamports / SOL,
                   MAX_EXPOSURE_SOL - exposure)
        if want > 0:
            try_buy(mint, want, False)

    # --- fresh entries, strongest net flow first ------------------------------
    if main_open < MAX_MAIN_POSITIONS and exposure < MAX_EXPOSURE_SOL:
        cands = []
        seen = set()
        for mint in touched:
            if mint in seen or mint in state.positions or mint in pending_buys:
                continue
            seen.add(mint)
            tape = tapes[mint]
            if entry_signal(state, mint, tape, slot):
                net, _, _, _, _ = window_stats(tape, slot)
                cands.append((-net, mint))
        cands.sort()
        for _, mint in cands:
            if main_open >= MAX_MAIN_POSITIONS or exposure >= MAX_EXPOSURE_SOL:
                break
            want = min(INITIAL_SOL, MAX_EXPOSURE_SOL - exposure)
            if try_buy(mint, want, False):
                main_open += 1

    # --- guardrail probes, paced by elapsed block time -----------------------
    if first_block_time is not None and batch["events"]:
        last_bt = None
        for e in reversed(batch["events"]):
            if e.get("block_time") is not None:
                last_bt = int(e["block_time"])
                break
        if last_bt is not None:
            elapsed = max(0, last_bt - first_block_time)
            due = min(PROBE_TARGET,
                      int(PROBE_TARGET * elapsed / PROBE_PACE_SECS) + 2)
            done = len(round_tripped) + len(probe_pending)
            committed = state.committed_position_count() + len(
                [o for o in orders if o["side"] == "buy"
                 and o["mint"] not in state.positions])
            if done < due and committed < caps["max_open_positions"]:
                # most liquid untouched curve first (deterministic order)
                best = None
                for mint, curve in state.curves.items():
                    if curve.complete or mint in state.positions:
                        continue
                    if mint in pending_buys or mint in round_tripped:
                        continue
                    reserve = curve.real_quote_reserves / SOL
                    if reserve < PROBE_MIN_RESERVE_SOL:
                        continue
                    if best is None or reserve > best[0]:
                        best = (reserve, mint)
                if best is not None and best[1] in tapes:
                    try_buy(best[1], PROBE_SOL, True)

    for mint in set(touched):
        curve = state.curves.get(mint)
        if curve is not None:
            tapes[mint].prev_reserve = curve.real_quote_reserves / SOL
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
