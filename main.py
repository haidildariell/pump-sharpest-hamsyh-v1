"""Sharpest paper-sprint bot for the make.fun pump.fun replay.

Protocol (agent-fun/replay/v2), implemented directly here: the harness sends
one JSON line per message on stdin -- first a hello with capital, caps and
fees, then batch messages carrying events, marks, fills and the account for
that slot -- and this bot answers every batch with exactly one reply line
echoing the batch seq and listing its orders (buy by quote_lamports, sell by
token_amount, each with max_slippage_bps). Orders decided on a slot fill
after the harness latency, so sizing respects the hello caps up front.

Strategy in one breath: buy young coins only while fresh buy flow is still
arriving from several distinct wallets, size small against the real reserve,
then leave quickly -- a tight stop, a trailing stop once in profit, and a
hard time stop -- because round-trip fees near 125 bps a side punish both
overtrading and holding through a dump. A pace guardrail relaxes the entry
bar when distinct round trips fall behind the pace the minimum bar needs,
and tightens it again once plenty of coins are banked. Fully deterministic:
no clock, no environment, no chance element; ties break on mint order
of first sight.
"""

import json
import sys

LAMPORTS = 1_000_000_000
BPS = 10_000

# --- sizing -------------------------------------------------------------
STAKE_LAMPORTS = 250_000_000          # 0.25 SOL target stake
MIN_BUY_LAMPORTS = 60_000_000         # never bother below 0.06 SOL
SLIPPAGE_BPS = 900                    # room for 2-slot latency, not a blank cheque

# --- entry window -------------------------------------------------------
MIN_AGE_SLOTS = 15                    # let the first prints land
MAX_AGE_SLOTS = 1_800                 # ~12 minutes: still young
MIN_REAL_SOL = 6.0                    # curve must hold real SOL (cap >= 0.06)
MAX_REAL_SOL = 42.0                   # already deep = move mostly done
MIN_TRADES = 18
MIN_BUYERS = 11
MIN_PRICE_RATIO = 1.12                # above the create print, demand proven
MAX_PRICE_RATIO = 3.2                 # not chasing a vertical
FLOW_WINDOW = 300                     # slots of recent flow that must be net long
MIN_RECENT_NET_SOL = 0.75
MIN_RECENT_BUYS = 5
MAX_RECENT_SELL_SHARE = 0.30
MOM_WINDOW = 200                      # slots for the momentum check
MIN_MOMENTUM = 0.04
MAX_MOMENTUM = 0.90

# --- exits --------------------------------------------------------------
STOP_LOSS = -0.07                     # cut very fast; dumps rarely recover
TRAIL_ARM = 0.06                      # trailing stop arms at +6%
TRAIL_GIVEBACK = 0.25                 # bank most of the peak gain
TAKE_PROFIT = 0.35                    # bank a strong pop, do not get greedy
TIME_STOP_SLOTS = 1_500               # ~10 minutes maximum hold
STALE_SLOTS = 300                     # no trades for ~2 min while held = leave

# --- pace guardrail -----------------------------------------------------
PACE_SLOTS_PER_COIN = 1_500           # one round trip per ~10 min keeps the bar
RELAX_AFTER = 1.0                     # behind pace by this factor -> tier 2
BANKED_TIGHTEN = 30                   # after this many coins, demand more
MAX_TOTAL_BUYS = 56


class Coin:
    """Everything remembered about one mint, updated from events and marks."""

    __slots__ = (
        "mint", "created_slot", "first_slot", "complete", "trades",
        "buy_sol", "sell_sol", "buyers", "last_trade_slot",
        "virtual_quote", "virtual_token", "real_quote",
        "create_price", "history", "recent", "creator", "creator_sold",
        "last_buy_slot",
    )

    def __init__(self, mint, slot):
        self.mint = mint
        self.created_slot = None
        self.first_slot = slot
        self.complete = False
        self.trades = 0
        self.buy_sol = 0.0
        self.sell_sol = 0.0
        self.buyers = set()
        self.last_trade_slot = slot
        self.virtual_quote = 0
        self.virtual_token = 0
        self.real_quote = 0
        self.create_price = 0.0
        self.history = []   # (slot, price) prints, trimmed to a window
        self.recent = []    # (slot, signed_sol, is_buy) flow, trimmed likewise
        self.creator = None
        self.creator_sold = 0.0
        self.last_buy_slot = -10**9

    def price(self):
        if self.virtual_token > 0 and self.virtual_quote > 0:
            return self.virtual_quote / self.virtual_token
        return 0.0

    def note_print(self, slot):
        p = self.price()
        if p <= 0:
            return
        if self.create_price <= 0:
            self.create_price = p
        if self.history and self.history[-1][0] == slot:
            self.history[-1] = (slot, p)
        else:
            self.history.append((slot, p))
        cutoff = slot - 4_000
        while self.history and self.history[0][0] < cutoff:
            self.history.pop(0)
        while self.recent and self.recent[0][0] < slot - FLOW_WINDOW:
            self.recent.pop(0)

    def price_ago(self, slot, window):
        """Last print at or before slot-window; earliest print if none that old."""
        target = slot - window
        chosen = 0.0
        for s, p in self.history:
            if s <= target:
                chosen = p
            else:
                break
        if chosen <= 0 and self.history:
            chosen = self.history[0][1]
        return chosen


class Bot:
    """State folded from hello + every batch; decides orders per slot."""

    def __init__(self, hello):
        self.hello = hello
        caps = hello["caps"]
        self.max_open = int(caps["max_open_positions"])
        self.max_order_bps = int(caps["max_order_bps_of_real_reserve"])
        self.max_orders = int(caps["max_orders_per_batch"])
        fees = hello["fees"]
        self.tx_fee = int(fees["base_fee_lamports"]) + int(fees["priority_fee_lamports"])
        self.cash = int(hello["capital"]["lamports"])
        self.coins = {}          # mint -> Coin, first-seen order
        self.positions = {}      # mint -> {tokens, cost, entry_slot, peak}
        self.pending = {}        # client_id -> order dict we sent
        self.pending_mints = set()
        self.traded = set()      # mints ever bought (one shot per coin)
        self.round_trips = set() # mints with a filled buy and a filled sell
        self.bought_filled = set()
        self.total_buys = 0
        self.next_id = 1
        self.first_slot = None
        self.slot = -1

    # -- folding ---------------------------------------------------------
    def coin(self, mint, slot):
        c = self.coins.get(mint)
        if c is None:
            c = Coin(mint, slot)
            self.coins[mint] = c
        return c

    def apply_batch(self, batch):
        slot = int(batch["slot"])
        self.slot = slot
        if self.first_slot is None:
            self.first_slot = slot
        for fill in batch.get("fills", []):
            self.apply_fill(fill)
        account = batch.get("account") or {}
        if "cash_lamports" in account:
            self.cash = int(account["cash_lamports"])
        held = {}
        for p in account.get("positions", []):
            tokens = int(p["token_amount"])
            if tokens > 0:
                held[p["mint"]] = (tokens, int(p["cost_lamports"]))
        for mint in list(self.positions):
            if mint not in held:
                del self.positions[mint]
        for mint, (tokens, cost) in held.items():
            pos = self.positions.get(mint)
            if pos is None:
                self.positions[mint] = {
                    "tokens": tokens, "cost": cost,
                    "entry_slot": slot, "peak": 0.0, "entry_price": 0.0,
                }
            else:
                pos["tokens"] = tokens
                pos["cost"] = cost
        for mark in batch.get("marks", []):
            c = self.coin(mark["mint"], int(mark["slot"]))
            c.virtual_quote = int(mark["virtual_quote_reserves"])
            c.virtual_token = int(mark["virtual_token_reserves"])
            c.real_quote = int(mark["real_quote_reserves"])
            c.note_print(int(mark["slot"]))
        touched = []
        for event in batch.get("events", []):
            mint = event["mint"]
            eslot = int(event["slot"])
            c = self.coin(mint, eslot)
            kind = event["event"]
            if kind == "CreateEvent":
                c.created_slot = eslot
                c.creator = event.get("creator")
                c.virtual_quote = int(event["virtual_quote_reserves"])
                c.virtual_token = int(event["virtual_token_reserves"])
                c.real_quote = int(event.get("real_quote_reserves", 0))
                c.note_print(eslot)
            elif kind == "TradeEvent":
                c.virtual_quote = int(event["virtual_quote_reserves"])
                c.virtual_token = int(event["virtual_token_reserves"])
                c.real_quote = int(event["real_quote_reserves"])
                sol = int(event["sol_amount"]) / LAMPORTS
                c.trades += 1
                c.last_trade_slot = eslot
                if c.creator is None:
                    c.creator = event.get("creator")
                if event["is_buy"]:
                    c.buy_sol += sol
                    c.buyers.add(event["user"])
                    c.last_buy_slot = eslot
                    c.recent.append((eslot, sol, True))
                else:
                    c.sell_sol += sol
                    if event["user"] == c.creator:
                        c.creator_sold += sol
                    c.recent.append((eslot, -sol, False))
                c.note_print(eslot)
                touched.append(mint)
            else:  # CompleteEvent: curve done, no more orders on it
                c.complete = True
        return touched

    def apply_fill(self, fill):
        cid = fill["client_id"]
        sent = self.pending.pop(cid, None)
        if sent is not None:
            self.pending_mints.discard(sent["mint"])
        if fill["status"] != "filled":
            return
        mint = fill["mint"]
        if fill["side"] == "buy":
            self.bought_filled.add(mint)
            quote = int(fill["quote_lamports"])
            tokens = int(fill["token_amount"])
            pos = self.positions.get(mint)
            if pos is None:
                pos = {"tokens": tokens, "cost": quote,
                       "entry_slot": int(fill["slot"]), "peak": 0.0,
                       "entry_price": 0.0}
                self.positions[mint] = pos
            if tokens > 0 and quote > 0:
                pos["entry_price"] = quote / tokens
                pos["entry_slot"] = int(fill["slot"])
        else:
            if mint in self.bought_filled:
                self.round_trips.add(mint)

    # -- helpers ---------------------------------------------------------
    def free_cash(self):
        free = self.cash
        for order in self.pending.values():
            free -= self.tx_fee
            if order["side"] == "buy":
                free -= int(order["quote_lamports"])
        return free

    def committed(self):
        mints = set(self.positions)
        for order in self.pending.values():
            if order["side"] == "buy":
                mints.add(order["mint"])
        return len(mints)

    def max_buy(self, coin):
        if coin.complete or coin.real_quote <= 0:
            return 0
        return coin.real_quote * self.max_order_bps // BPS

    def make_order(self, side, mint, amount):
        cid = "o%d" % self.next_id
        self.next_id += 1
        key = "quote_lamports" if side == "buy" else "token_amount"
        return {"side": side, "client_id": cid, "mint": mint,
                key: str(int(amount)), "max_slippage_bps": SLIPPAGE_BPS}


    # -- entry -----------------------------------------------------------
    def pace_tier(self):
        """0 = normal bar, 1 = relaxed (behind pace), 2 = tightened (banked)."""
        done = len(self.round_trips | set(self.positions) | self.bought_filled)
        if done >= BANKED_TIGHTEN:
            return 2
        if done >= 26:
            return 0
        if self.first_slot is None:
            return 0
        elapsed = max(0, self.slot - self.first_slot)
        expected = min(elapsed / PACE_SLOTS_PER_COIN, 30.0)
        behind = expected - done
        if behind >= 10.0 and elapsed > PACE_SLOTS_PER_COIN:
            return 3
        if behind >= RELAX_AFTER and elapsed > PACE_SLOTS_PER_COIN:
            return 1
        return 0

    def entry_score(self, coin):
        """None when the coin fails a hard gate, else a rank score."""
        slot = self.slot
        if coin.complete or coin.mint in self.traded:
            return None
        born = coin.created_slot if coin.created_slot is not None else coin.first_slot
        age = slot - born
        if age < MIN_AGE_SLOTS or age > MAX_AGE_SLOTS:
            return None
        real_sol = coin.real_quote / LAMPORTS
        if real_sol < MIN_REAL_SOL or real_sol > MAX_REAL_SOL:
            return None
        price = coin.price()
        if price <= 0 or coin.create_price <= 0:
            return None
        ratio = price / coin.create_price
        tier = self.pace_tier()
        min_trades = MIN_TRADES - (4 if tier == 1 else 8 if tier == 3 else 0) + (6 if tier == 2 else 0)
        min_buyers = MIN_BUYERS - (3 if tier == 1 else 6 if tier == 3 else 0) + (4 if tier == 2 else 0)
        if coin.trades < min_trades or len(coin.buyers) < min_buyers:
            return None
        lo = MIN_PRICE_RATIO - (0.05 if tier == 1 else 0.08 if tier == 3 else 0.0)
        if ratio < lo or ratio > MAX_PRICE_RATIO:
            return None
        # Recent flow must still be arriving, not just history.
        net = 0.0
        buys = 0
        gross = 0.0
        sell_gross = 0.0
        for s, signed, is_buy in coin.recent:
            if s < slot - FLOW_WINDOW:
                continue
            net += signed
            gross += abs(signed)
            if is_buy:
                buys += 1
            else:
                sell_gross += abs(signed)
        min_net = MIN_RECENT_NET_SOL * (0.55 if tier == 1 else 0.35 if tier == 3 else 1.4 if tier == 2 else 1.0)
        if net < min_net or buys < MIN_RECENT_BUYS - (2 if tier == 1 else 3 if tier == 3 else 0):
            return None
        if gross > 0 and sell_gross / gross > MAX_RECENT_SELL_SHARE + (0.08 if tier == 1 else 0.14 if tier == 3 else 0.0):
            return None
        # Whole-life flow: buyers must clearly outweigh sellers so far.
        if coin.buy_sol < coin.sell_sol * 1.6 + 0.8:
            return None
        # Demand must be fresh this minute, not a memory from earlier.
        if slot - coin.last_buy_slot > 60:
            return None
        old = coin.price_ago(slot, MOM_WINDOW)
        if old <= 0:
            return None
        momentum = price / old - 1.0
        if momentum < MIN_MOMENTUM - (0.04 if tier == 1 else 0.08 if tier == 3 else 0.0):
            return None
        if momentum > MAX_MOMENTUM:
            return None
        # Rank: fresh net flow per real SOL, breadth of buyers, calm momentum.
        score = net / max(real_sol, 1.0)
        score += 0.012 * min(len(coin.buyers), 40)
        score += 0.25 * min(momentum, 0.40)
        score -= 0.05 * max(0.0, ratio - 2.5)
        # Only the strongest setups earn a slot; passing the gates is not enough.
        bar = 0.34
        if tier == 3:
            bar = 0.22
        elif tier == 1:
            bar = 0.27
        elif tier == 2:
            bar = 0.40
        if score < bar:
            return None
        return score

    # -- exits -----------------------------------------------------------
    def exit_reason(self, mint, pos):
        coin = self.coins.get(mint)
        if coin is None or coin.complete:
            return "complete"
        price = coin.price()
        entry = pos["entry_price"]
        if entry <= 0 and pos["tokens"] > 0 and pos["cost"] > 0:
            entry = pos["cost"] / pos["tokens"]
            pos["entry_price"] = entry
        age = self.slot - pos["entry_slot"]
        if age >= TIME_STOP_SLOTS:
            return "time"
        if self.slot - coin.last_trade_slot >= STALE_SLOTS and age >= STALE_SLOTS:
            return "stale"
        if price <= 0 or entry <= 0:
            return None
        gain = price / entry - 1.0
        if gain > pos["peak"]:
            pos["peak"] = gain
        if gain <= STOP_LOSS:
            return "stop"
        if gain >= TAKE_PROFIT:
            return "take"
        if pos["peak"] >= TRAIL_ARM:
            floor = pos["peak"] * (1.0 - TRAIL_GIVEBACK)
            if gain <= floor:
                return "trail"
        # Flow flipped hard against us while underwater: leave early.
        if gain < 0.0:
            net = sum(signed for s, signed, _ in coin.recent
                      if s >= self.slot - 150)
            if net < -0.9:
                return "flow"
        return None

    # -- decision --------------------------------------------------------
    def decide(self, touched):
        orders = []
        # Exits first: freeing a slot matters more than a fresh entry.
        for mint in sorted(self.positions):
            if len(orders) >= self.max_orders:
                break
            if mint in self.pending_mints:
                continue
            pos = self.positions[mint]
            if self.exit_reason(mint, pos) is not None and pos["tokens"] > 0:
                orders.append(self.make_order("sell", mint, pos["tokens"]))
        # Entries: only coins that printed this batch, best score first.
        if self.total_buys < MAX_TOTAL_BUYS:
            seen = set()
            ranked = []
            for mint in touched:
                if mint in seen or mint in self.positions or mint in self.pending_mints:
                    continue
                seen.add(mint)
                coin = self.coins.get(mint)
                if coin is None:
                    continue
                score = self.entry_score(coin)
                if score is not None:
                    ranked.append((score, mint))
            ranked.sort(key=lambda item: (-item[0], item[1]))
            free = self.free_cash()
            slots = self.max_open - self.committed()
            for _score, mint in ranked:
                if len(orders) >= self.max_orders or slots <= 0:
                    break
                coin = self.coins[mint]
                cap = self.max_buy(coin)
                amount = min(STAKE_LAMPORTS, cap * 98 // 100)
                if amount < MIN_BUY_LAMPORTS:
                    continue
                if free < amount + self.tx_fee:
                    continue
                orders.append(self.make_order("buy", mint, amount))
                self.traded.add(mint)
                self.total_buys += 1
                free -= amount + self.tx_fee
                slots -= 1
        for order in orders:
            self.pending[order["client_id"]] = order
            self.pending_mints.add(order["mint"])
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
            if bot is None:
                raise SystemExit("batch before hello")
            touched = bot.apply_batch(msg)
            orders = bot.decide(touched)
            reply = {"type": "reply", "seq": int(msg["seq"]), "orders": orders}
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
