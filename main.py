"""Dec 15 pump.fun paper sprint: crowd-confirmed dip scalper.

Idea in one line: do not chase the first green candle of a brand-new
coin; wait until a real crowd has shown up, price has already proven it
can run, and then buy the first orderly dip instead of the top tick.

For each mint the bot keeps a small ledger of the opening tape: who
created it, the launch price, the highest price printed since, the set
of distinct non-creator buyers, total buy and sell volume, how much
the creator bought, and whether the creator has sold anything.  A
quality entry needs every gate green at once:

* at least nine distinct buyers besides the creator,
* an early peak at least 1.5x the launch price,
* current price between 85% and 92% of that peak (a dip, not a dump),
* current price still at least 1.05x launch,
* sell volume no more than 35% of buy volume,
* creator has not sold and bought at most 5 SOL,
* real quote reserves between 4 and 60 SOL,
* coin age between 3 and 70 slots.

Candidates are ranked by a simple score that rewards buyer breadth and
a shallow, healthy pullback, so when several coins qualify in one
batch the broadest crowd wins the limited position slots.  Stake grows
with breadth (0.16 SOL plus 0.004 SOL per distinct buyer) and is always
clipped by the harness cap of 1% of real reserves.  Each mint is tried
at most once.

Exits run before entries in every batch and are purely mechanical:
take profit at +45%, stop at -7%, a trailing exit that arms at +22%
and fires on an 8% give-back from the best ratio seen, a 90-slot
time stop, and an immediate exit if the creator sells.  Entries stop
for the rest of the window if paper equity drops under 8.5 SOL.

The guardrail asks for round trips of at least 0.01 SOL on at least 20
coins.  To stay safely clear of it, minimum-size filler buys (two or
more buyers, reserves of at least 1 SOL, sell share at most 60%, price
not below launch, creator not sold) are paced linearly toward 44
coins across the six-hour window whenever purchases trail that pace.
Fillers are guardrail insurance, not a profit engine.

Tuning notes from this kit's dev window (grade-local, process driver):
a looser first draft (eight buyers, 1.45x peak, 84-93% pullback,
+42% take profit) graded only +0.074 SOL over 66 round trips, so the
gates above were tightened; that set grades +0.335 SOL over 53 round
trips at a 24.5% win rate and 0.67% maximum drawdown, guardrails met.
Raising take profit to +60% graded worse (+0.197 SOL), so +45% stays.
The final is a fresh six hours, so this is a variance ticket with
disciplined exits, not a proven edge.

Deterministic, paper money only, no network, no randomness.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                "vendor"))
import makefun_bot  # noqa: E402

LAMPORTS = makefun_bot.LAMPORTS_PER_SOL
SLIPPAGE_BPS = 3_000
FLOOR_BUY = int(0.011 * LAMPORTS)  # clears the 0.01 SOL round-trip bar
WINDOW_SLOTS = 54_000              # roughly six hours of slots
PACE_TARGET = 44                   # coins to have bought by window end
EQUITY_HALT = int(8.5 * LAMPORTS)

# Entry gates.
MIN_BUYERS = 9
MIN_PEAK_RATIO = 1.5
PULLBACK_LO = 0.85
PULLBACK_HI = 0.92
MIN_VS_LAUNCH = 1.05
MAX_SELL_SHARE = 0.35
MIN_RESERVES = int(4 * LAMPORTS)
MAX_RESERVES = int(60 * LAMPORTS)
MAX_CREATOR_BUY = int(5 * LAMPORTS)
MIN_AGE = 3
MAX_AGE = 70

# Sizing.
BASE_STAKE = int(0.16 * LAMPORTS)
PER_BUYER = int(0.004 * LAMPORTS)

# Exit rules.
TAKE_PROFIT = 1.45
STOP_LOSS = 0.93
TRAIL_ARM = 1.22
TRAIL_GIVEBACK = 0.92
TIME_STOP_SLOTS = 90


def curve_price(curve):
    """Spot price of a bonding curve in SOL per token, 0 if unusable."""
    if curve is None or curve.virtual_token_reserves <= 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


class Ledger:
    """Opening-tape summary for one mint."""

    __slots__ = ("creator", "born_slot", "launch_px", "peak_px",
                 "buyers", "buy_vol", "sell_vol", "creator_buy",
                 "creator_sold", "spent")

    def __init__(self, creator, slot, price):
        self.creator = creator
        self.born_slot = slot
        self.launch_px = price
        self.peak_px = price
        self.buyers = set()
        self.buy_vol = 0
        self.sell_vol = 0
        self.creator_buy = 0
        self.creator_sold = False
        self.spent = False


class DipScalper:
    def __init__(self):
        self.ledgers = {}
        self.attempted = set()
        self.entry_slot = {}
        self.best_ratio = {}
        self.first_slot = None
        self.halted = False

    # -- tape intake ------------------------------------------------------
    def ingest(self, state, batch):
        slot = batch["slot"]
        for event in batch["events"]:
            mint = event["mint"]
            kind = event["event"]
            if kind == "CreateEvent":
                price = curve_price(state.curves.get(mint))
                self.ledgers[mint] = Ledger(event.get("creator"),
                                            slot, price)
            elif kind == "TradeEvent":
                book = self.ledgers.get(mint)
                if book is None:
                    continue
                amount = int(event.get("quote_amount")
                             or event.get("sol_amount") or 0)
                user = event.get("user")
                if event.get("is_buy"):
                    book.buy_vol += amount
                    if user == book.creator:
                        book.creator_buy += amount
                    elif user:
                        book.buyers.add(user)
                else:
                    book.sell_vol += amount
                    if user == book.creator:
                        book.creator_sold = True
                price = curve_price(state.curves.get(mint))
                if price > book.peak_px:
                    book.peak_px = price

    # -- exits ------------------------------------------------------------
    def exit_orders(self, state, slot, order_cap):
        selling = {pending.order["mint"]
                   for pending in state.pending.values()
                   if pending.order["side"] == "sell"}
        orders = []
        for mint in sorted(state.positions):
            if mint in selling or len(orders) >= order_cap:
                continue
            holding = state.positions[mint]
            curve = state.curves.get(mint)
            if curve is None or curve.complete \
                    or holding.token_amount <= 0:
                continue
            self.entry_slot.setdefault(mint, slot)
            self.best_ratio.setdefault(mint, 1.0)
            unit_cost = holding.cost_lamports / holding.token_amount
            ratio = curve_price(curve) / unit_cost if unit_cost > 0 \
                else 1.0
            if ratio > self.best_ratio[mint]:
                self.best_ratio[mint] = ratio
            book = self.ledgers.get(mint)
            trailing = (self.best_ratio[mint] >= TRAIL_ARM
                        and ratio <= self.best_ratio[mint]
                        * TRAIL_GIVEBACK)
            creator_exit = book is not None and book.creator_sold
            aged_out = slot - self.entry_slot[mint] >= TIME_STOP_SLOTS
            if trailing or creator_exit or aged_out \
                    or ratio >= TAKE_PROFIT or ratio <= STOP_LOSS:
                orders.append({"side": "sell", "mint": mint,
                               "token_amount": holding.token_amount,
                               "max_slippage_bps": SLIPPAGE_BPS})
        for mint in [m for m in self.entry_slot
                     if m not in state.positions]:
            del self.entry_slot[mint]
            self.best_ratio.pop(mint, None)
        return orders

    # -- candidate scan ---------------------------------------------------
    def scan(self, state, slot, behind_pace):
        quality = []
        filler = []
        for mint, book in self.ledgers.items():
            if book.spent or mint in self.attempted \
                    or mint in state.positions:
                continue
            age = slot - book.born_slot
            if age > MAX_AGE:
                book.spent = True
                continue
            if age < MIN_AGE:
                continue
            curve = state.curves.get(mint)
            if curve is None or curve.complete or book.launch_px <= 0:
                continue
            if book.creator_sold:
                book.spent = True
                continue
            price = curve_price(curve)
            breadth = len(book.buyers)
            sell_share = book.sell_vol / book.buy_vol \
                if book.buy_vol else 1.0
            pullback = price / book.peak_px if book.peak_px > 0 else 1.0
            reserves = curve.real_quote_reserves
            if (breadth >= MIN_BUYERS
                    and book.peak_px >= MIN_PEAK_RATIO * book.launch_px
                    and PULLBACK_LO <= pullback <= PULLBACK_HI
                    and price >= MIN_VS_LAUNCH * book.launch_px
                    and MIN_RESERVES <= reserves <= MAX_RESERVES
                    and sell_share <= MAX_SELL_SHARE
                    and book.creator_buy <= MAX_CREATOR_BUY):
                # Breadth dominates; a shallower dip breaks near-ties.
                score = breadth + pullback
                quality.append((-score, mint, breadth, False))
            elif (behind_pace and age <= 60 and breadth >= 2
                    and reserves >= LAMPORTS
                    and sell_share <= 0.60
                    and price >= book.launch_px):
                filler.append((0.0, mint, breadth, True))
        quality.sort()
        filler.sort()
        return quality + filler

    # -- batch handler ----------------------------------------------------
    def on_batch(self, state, batch):
        slot = batch["slot"]
        if self.first_slot is None:
            self.first_slot = slot
        caps = state.hello["caps"]
        tx_fee = state.tx_fee_lamports()
        cash = state.free_cash_lamports()
        self.ingest(state, batch)

        equity = cash + sum(h.cost_lamports
                            for h in state.positions.values())
        if equity < EQUITY_HALT:
            self.halted = True

        orders = self.exit_orders(state, slot,
                                  caps["max_orders_per_batch"])
        cash -= len(orders) * tx_fee
        if self.halted:
            return orders

        room = caps["max_open_positions"] \
            - state.committed_position_count()
        elapsed = max(0, slot - self.first_slot)
        pace = PACE_TARGET * min(1.0, elapsed / WINDOW_SLOTS)
        behind_pace = len(self.attempted) < pace

        for _score, mint, breadth, is_filler in self.scan(
                state, slot, behind_pace):
            if room <= 0 \
                    or len(orders) >= caps["max_orders_per_batch"]:
                break
            cap = state.max_buy_lamports(mint)
            if is_filler:
                stake = min(cap, FLOOR_BUY)
            else:
                stake = min(cap, BASE_STAKE + breadth * PER_BUYER)
            if stake < FLOOR_BUY or cash < stake + tx_fee:
                continue
            orders.append({"side": "buy", "mint": mint,
                           "quote_lamports": stake,
                           "max_slippage_bps": SLIPPAGE_BPS})
            self.ledgers[mint].spent = True
            self.attempted.add(mint)
            cash -= stake + tx_fee
            room -= 1

        if len(self.ledgers) > 4000:
            stale = [m for m, b in self.ledgers.items()
                     if slot - b.born_slot > 300
                     and m not in state.positions]
            for mint in stale:
                del self.ledgers[mint]
        return orders


if __name__ == "__main__":
    makefun_bot.run(DipScalper().on_batch)
