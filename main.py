"""Survivor-press paper bot for the Clean Pump.fun 6H replay.

Idea in one line: buy the launch crowd, not the launch. A coin qualifies
only in its first minutes, with distinct buyers, buy flow dominating sell
flow, no creator dump and no single wallet posing as the crowd; the scout
is cap-sized (1% of real reserve), so early downside is floored near the
launch price while graduation upside stays open. Then press only into
positions already winning, stake compounding with the reserve, harvest the
whole leg at 2.2x and re-enter a proven runner for another leg. Cut losers
at -15%, leave stalls, and never exit just because flow turned negative:
in local replay that exit killed the runners that pay for everything.

Costs it respects: about 1.25% protocol+creator fee on every fill, a fixed
transaction fee per order, two slots of latency, a buy cap of 1% of the
curve's real reserve per batch, at most five open positions, and a guardrail
of twenty round trips of at least 0.01 SOL with drawdown under 50%.
Everything is deterministic: no clock, no randomness, sorted iteration.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL
FEE_BPS = 125  # 95 protocol + 30 creator fallback from the kit
TX_LAMPORTS = 105_000  # base + priority fee per order

# --- entry gate (scout) ---------------------------------------------------
MIN_AGE_SLOTS = 0             # the launch crowd itself is the signal
MAX_AGE_SLOTS = 400           # ~6 minutes: after that it is stale news
MIN_BUYERS = 7               # distinct buyers, not one wallet wash-trading
MIN_REAL_SOL = 0.4            # real reserve floor so the cap allows a stake
MAX_REAL_SOL = 6.0           # past this the easy multiple is gone
MIN_FLOW_RATIO = 3.0          # lifetime buy SOL / sell SOL
MAX_CREATOR_SELL_SOL = 0.05   # creator dumping is a rug tell
MAX_TOP_BUYER_SHARE = 0.45    # one wallet must not be the whole crowd
RECENT_SLOTS = 160            # flow window, about a minute
MIN_RECENT_NET_SOL = 0.25     # net buy flow inside that window
MIN_RECENT_BUYERS = 5
DIP_MAX_OF_PEAK = 0.94        # either a shallow dip, or clean ignition
IGNITION_MIN_BUYERS = 9
IGNITION_MIN_NET_SOL = 0.4
SCOUT_SOL = 0.10              # cap-sized scout, up to this
SCOUT_MIN_SOL = 0.015
BUY_SLIPPAGE_BPS = 3000
SELL_SLIPPAGE_BPS = 4000

# --- pressing winners -----------------------------------------------------
ADD_MIN_GAP_SLOTS = 20        # cap-sized adds as the reserve grows
ADD_MIN_RATIO = 1.25          # press while the curve holds our entry price
# (value/cost needed, cumulative stake ceiling in SOL) ladder rungs: small
# until the coin proves itself, then stake compounds with the reserve.
PRESS_RUNGS = (
    (1.25, 0.80),
    (1.60, 2.00),
    (1.90, 4.50),
)
MAX_STAKE_SOL = 6.50          # one coin never takes more than this per leg
CASH_FLOOR_SOL = 0.35        # keep a little cash for exits and fees

# --- exits ----------------------------------------------------------------
STOP_RATIO = 0.85             # cut a leg down 20% from its cost
TRAIL_DROP = 0.30             # after banking, exit 30% under the peak price
BANK1_RATIO = 2.2             # harvest the whole leg at 2x, then re-enter
BANK1_FRACTION = 1.0
BANK2_RATIO = 99.0            # unused while harvest sells the full leg
BANK2_FRACTION = 0.50
MAX_HARVESTS = 3              # re-enter a harvested runner at most this often
FLOW_EXIT_NET_SOL = -999.0    # disabled: net-selling exits killed runners
                              # in local replay; stop/stall/harvest govern
FLOW_EXIT_PEAK_SHARE = 0.86   # ...while price is already off its peak
STALL_SLOTS = 1200             # ~5 minutes going nowhere: leave
STALL_MAX_RATIO = 1.05
MAX_HOLD_SLOTS = 3600         # ~16 minutes hard cap unless near graduation
GRADUATION_REAL_SOL = 72.0    # curve nearly complete: let it close us out

# --- portfolio / guardrail pacing ----------------------------------------
TARGET_ROUND_TRIPS = 24       # guardrail needs 20; aim a little past it
PACE_SLOTS_PER_TRIP = 1700    # loosen the gate if entries fall behind
DRAWDOWN_SOFTEN = 0.32        # past this equity drawdown, halve scouts


class Coin:
    """What the bot remembers about one mint, from events only (no lookahead)."""

    __slots__ = (
        "mint", "creator", "created_slot", "buyers", "buyer_sol", "buy_sol",
        "sell_sol", "creator_sell_sol", "trades", "peak_price", "flow",
        "last_trade_slot", "complete",
    )

    def __init__(self, mint, creator, slot):
        self.mint = mint
        self.creator = creator
        self.created_slot = slot
        self.buyers = set()
        self.buyer_sol = {}
        self.buy_sol = 0
        self.sell_sol = 0
        self.creator_sell_sol = 0
        self.trades = 0
        self.peak_price = 0.0
        self.flow = deque()  # (slot, signed lamports, user, is_buy)
        self.last_trade_slot = slot
        self.complete = False

    def note_trade(self, slot, user, is_buy, lamports):
        self.trades += 1
        self.last_trade_slot = slot
        if is_buy:
            self.buyers.add(user)
            self.buyer_sol[user] = self.buyer_sol.get(user, 0) + lamports
            self.buy_sol += lamports
            self.flow.append((slot, lamports, user, True))
        else:
            self.sell_sol += lamports
            if user == self.creator:
                self.creator_sell_sol += lamports
            self.flow.append((slot, -lamports, user, False))
        while self.flow and self.flow[0][0] < slot - RECENT_SLOTS:
            self.flow.popleft()

    def recent_net(self):
        return sum(item[1] for item in self.flow)

    def recent_buyers(self):
        return len({item[2] for item in self.flow if item[3]})

    def top_buyer_share(self):
        if self.buy_sol <= 0 or not self.buyer_sol:
            return 1.0
        return max(self.buyer_sol.values()) / self.buy_sol

    def flow_ratio(self):
        return self.buy_sol / max(1, self.sell_sol)


class Position:
    """Our stake in one coin: what we paid, what we banked, where it peaked."""

    __slots__ = (
        "mint", "entry_slot", "spent", "banked", "peak_price", "last_add_slot",
        "bank_stage", "adds", "exit_sent_slot",
    )

    def __init__(self, mint, slot, spent):
        self.mint = mint
        self.entry_slot = slot
        self.spent = spent          # lamports of buys we have sent
        self.banked = 0             # lamports of sells we have sent (est.)
        self.peak_price = 0.0
        self.last_add_slot = slot
        self.bank_stage = 0
        self.adds = 0
        self.exit_sent_slot = -10**9


coins = {}          # mint -> Coin, insertion ordered
positions = {}      # mint -> Position, ours (may lead the account by latency)
traded_mints = set()   # distinct mints we have bought >= 0.01 SOL
harvests = {}          # mint -> legs harvested at 2x (re-entry budget)
first_slot = None
equity_peak = 0
orders_sent = 0


def curve_price(curve):
    """SOL per token from virtual reserves; 0 when the curve is unknown."""
    if curve is None or curve.virtual_token_reserves <= 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def sell_value(curve, tokens):
    """Lamports a sell of `tokens` would net after the curve fee, roughly.

    Constant-product against the virtual reserves, fee taken off the gross.
    Our own size moves the price, so this is deliberately the exit value,
    not the mark value: a position is only worth what the curve pays back.
    """
    if curve is None or tokens <= 0:
        return 0
    vt = curve.virtual_token_reserves
    vq = curve.virtual_quote_reserves
    if vt <= 0 or vq <= 0:
        return 0
    gross = vq - (vt * vq) // (vt + tokens)
    return gross * (10000 - FEE_BPS) // 10000


def pending_mints(state, side):
    return {p.order["mint"] for p in state.pending.values() if p.order["side"] == side}


def ingest(state, batch):
    """Fold this batch's events into our coin memory, in event order."""
    for event in batch["events"]:
        mint = event["mint"]
        kind = event["event"]
        if kind == "CreateEvent":
            if mint not in coins:
                coins[mint] = Coin(mint, event.get("creator") or event.get("user"), event["slot"])
            continue
        coin = coins.get(mint)
        if coin is None:
            # First seen through a trade: age is unknown, treat as just born
            # so the age gate still makes us watch it before buying.
            coin = Coin(mint, event.get("creator"), event["slot"])
            coins[mint] = coin
        if kind == "TradeEvent":
            lamports = int(event.get("quote_amount") or event.get("sol_amount") or 0)
            coin.note_trade(event["slot"], event.get("user"), bool(event.get("is_buy")), lamports)
            price = curve_price(state.curves.get(mint))
            if price > coin.peak_price:
                coin.peak_price = price
        elif kind == "CompleteEvent":
            coin.complete = True


def reconcile(state, batch):
    """Match our book to the account: fills confirm, rejects undo, flats drop."""
    for fill in batch["fills"]:
        pos = positions.get(fill["mint"])
        if pos is None:
            continue
        quote = int(fill.get("quote_lamports") or 0)
        if fill["side"] == "buy" and fill["status"] != "filled":
            pos.spent = max(0, pos.spent - quote)
        elif fill["side"] == "sell" and fill["status"] == "filled":
            pos.banked += quote
    pending_buys = pending_mints(state, "buy")
    for mint in sorted(positions):
        pos = positions[mint]
        held = mint in state.positions
        if not held and mint not in pending_buys and state.slot > pos.entry_slot + 4:
            # Fully sold, completed, flattened, or the scout never filled.
            del positions[mint]
        elif held:
            price = curve_price(state.curves.get(mint))
            if price > pos.peak_price:
                pos.peak_price = price


def equity(state):
    """Cash plus exit value of holdings: the number drawdown is measured on."""
    total = state.cash
    for mint, holding in state.positions.items():
        total += sell_value(state.curves.get(mint), holding.token_amount)
    return total


def scout_signal(state, coin, slot, loosen):
    """True when a coin has earned a scout: broad crowd, real SOL, live flow.

    Two shapes qualify. Ignition: price at its peak with a bigger crowd and
    heavy recent net buying. Dip: price pulled back from the peak while the
    crowd is still buying on balance. `loosen` (guardrail pacing) relaxes
    the crowd and flow bars, never the rug tells.
    """
    curve = state.curves.get(coin.mint)
    if curve is None or curve.complete or coin.complete:
        return False
    age = slot - coin.created_slot
    # A coin we already harvested at 2x may be re-entered for another leg
    # while its curve is still filling: it has proven demand once, and the
    # bigger reserve now allows a bigger cap-sized stake per leg.
    reentry = 0 < harvests.get(coin.mint, 0) <= MAX_HARVESTS
    if age < MIN_AGE_SLOTS or age > (MAX_AGE_SLOTS * 8 if reentry else MAX_AGE_SLOTS):
        return False
    real_sol = curve.real_quote_reserves / SOL
    if real_sol < MIN_REAL_SOL or real_sol > (65.0 if reentry else MAX_REAL_SOL):
        return False
    if coin.creator_sell_sol > MAX_CREATOR_SELL_SOL * SOL:
        return False
    if coin.top_buyer_share() > MAX_TOP_BUYER_SHARE:
        return False
    if coin.flow_ratio() < MIN_FLOW_RATIO * (0.5 if loosen else 1.0):
        return False
    if slot - coin.last_trade_slot > 90:
        return False  # flow has gone quiet; the moment passed
    buyers_needed = MIN_BUYERS - (4 if loosen else 0)
    if len(coin.buyers) < buyers_needed:
        return False
    recent_net = coin.recent_net() / SOL
    net_needed = MIN_RECENT_NET_SOL * (0.55 if loosen else 1.0)
    if recent_net < net_needed or coin.recent_buyers() < MIN_RECENT_BUYERS:
        return False
    price = curve_price(curve)
    if coin.peak_price <= 0 or price <= 0:
        return False
    of_peak = price / coin.peak_price
    if of_peak <= DIP_MAX_OF_PEAK and of_peak >= 0.45:
        return True
    ignition = (
        of_peak > DIP_MAX_OF_PEAK
        and len(coin.buyers) >= IGNITION_MIN_BUYERS - (5 if loosen else 0)
        and recent_net >= IGNITION_MIN_NET_SOL * (0.6 if loosen else 1.0)
    )
    return ignition


def exit_order(state, coin, pos, slot):
    """A sell order for this position, or None to keep holding.

    Order of checks: graduation first (let the harness close it), then the
    mechanical banks, then the stop / trail / flow / stall exits. Ratio is
    (banked + exit value of the rest) / spent, so banking never makes a
    winner look like a loser to the stop.
    """
    holding = state.positions.get(pos.mint)
    if holding is None or holding.token_amount <= 0:
        return None
    if pos.mint in pending_mints(state, "sell"):
        return None
    curve = state.curves.get(pos.mint)
    if curve is None or curve.complete:
        return None
    if curve.real_quote_reserves >= GRADUATION_REAL_SOL * SOL:
        return None
    value = sell_value(curve, holding.token_amount)
    spent = max(1, pos.spent)
    ratio = (pos.banked + value) / spent
    price = curve_price(curve)

    def sell(fraction):
        tokens = int(holding.token_amount * fraction)
        if tokens <= 0:
            return None
        return {"side": "sell", "mint": pos.mint, "token_amount": tokens,
                "max_slippage_bps": SELL_SLIPPAGE_BPS}

    if pos.bank_stage == 0 and ratio >= BANK1_RATIO:
        pos.bank_stage = 1
        if BANK1_FRACTION >= 1.0:
            harvests[pos.mint] = harvests.get(pos.mint, 0) + 1
        return sell(BANK1_FRACTION)
    if pos.bank_stage == 1 and ratio >= BANK2_RATIO:
        pos.bank_stage = 2
        return sell(BANK2_FRACTION)
    if ratio <= STOP_RATIO and pos.bank_stage == 0:
        return sell(1.0)
    if pos.bank_stage > 0 and pos.peak_price > 0 and price < pos.peak_price * (1 - TRAIL_DROP):
        return sell(1.0)
    if coin is not None and coin.recent_net() <= FLOW_EXIT_NET_SOL * SOL:
        if coin.peak_price > 0 and price <= coin.peak_price * FLOW_EXIT_PEAK_SHARE:
            return sell(1.0)
    age = slot - pos.entry_slot
    if age > STALL_SLOTS and ratio < STALL_MAX_RATIO and curve.real_quote_reserves < 40 * SOL:
        return sell(1.0)
    if age > MAX_HOLD_SLOTS:
        return sell(1.0)
    return None


def press_order(state, coin, pos, slot, free_cash):
    """An add-on buy for a winning position, sized by the press ladder.

    The rung for the current profit ratio caps cumulative stake; each add
    also respects the 1%-of-real-reserve batch cap, the cash floor, and a
    minimum gap so we never chase one candle with two orders. Flow must
    still be coming in: pressing into net selling is how ladders die.
    """
    holding = state.positions.get(pos.mint)
    if holding is None:
        return None
    if slot - pos.last_add_slot < ADD_MIN_GAP_SLOTS:
        return None
    if pos.mint in pending_mints(state, "buy"):
        return None
    curve = state.curves.get(pos.mint)
    if curve is None or curve.complete:
        return None
    if curve.real_quote_reserves >= GRADUATION_REAL_SOL * SOL:
        return None
    if coin is not None and coin.recent_net() < 0:
        return None
    value = sell_value(curve, holding.token_amount)
    ratio = (pos.banked + value) / max(1, pos.spent)
    if ratio < ADD_MIN_RATIO:
        return None
    ceiling = 0.0
    for rung_ratio, rung_sol in PRESS_RUNGS:
        if ratio >= rung_ratio:
            ceiling = rung_sol
    ceiling = min(ceiling, MAX_STAKE_SOL)
    room = int(ceiling * SOL) - pos.spent
    if room < int(0.02 * SOL):
        return None
    cap = state.max_buy_lamports(pos.mint)
    amount = min(room, cap, free_cash - int(CASH_FLOOR_SOL * SOL))
    if amount < int(0.02 * SOL):
        return None
    pos.spent += amount
    pos.last_add_slot = slot
    pos.adds += 1
    return {"side": "buy", "mint": pos.mint, "quote_lamports": amount,
            "max_slippage_bps": BUY_SLIPPAGE_BPS}


def on_batch(state, batch):
    global first_slot, equity_peak, orders_sent
    slot = batch["slot"]
    if first_slot is None:
        first_slot = slot
    ingest(state, batch)
    reconcile(state, batch)
    eq = equity(state)
    if eq > equity_peak:
        equity_peak = eq
    drawdown = 0.0 if equity_peak <= 0 else 1.0 - eq / equity_peak

    caps = state.hello["caps"]
    max_orders = caps["max_orders_per_batch"]
    orders = []
    free_cash = state.free_cash_lamports()

    # 1) Exits first: freeing a slot and banking beats any new scout.
    for mint in sorted(positions):
        if len(orders) >= max_orders:
            break
        order = exit_order(state, coins.get(mint), positions[mint], slot)
        if order is not None:
            orders.append(order)
            orders_sent += 1

    # 2) Press winners next: capital follows proof, not hope.
    for mint in sorted(positions):
        if len(orders) >= max_orders:
            break
        order = press_order(state, coins.get(mint), positions[mint], slot, free_cash)
        if order is not None:
            orders.append(order)
            free_cash -= order["quote_lamports"] + TX_LAMPORTS
            orders_sent += 1

    # 3) Scouts last, best crowd first, while a position slot is free.
    elapsed = slot - first_slot
    pace_needed = min(TARGET_ROUND_TRIPS, elapsed // PACE_SLOTS_PER_TRIP)
    loosen = len(traded_mints) < pace_needed
    slots_free = caps["max_open_positions"] - state.committed_position_count()
    scout_sol = SCOUT_SOL * (0.5 if drawdown > DRAWDOWN_SOFTEN else 1.0)
    if slots_free > 0 and len(orders) < max_orders:
        ranked = []
        # Only coins that traded in this batch can newly qualify; scanning
        # every mint ever seen each slot would waste the whole time budget.
        seen_now = {event["mint"] for event in batch["events"]}
        for mint in sorted(seen_now):
            coin = coins.get(mint)
            if coin is None or mint in positions:
                continue
            if scout_signal(state, coin, slot, loosen):
                ranked.append((len(coin.buyers), coin.recent_net(), mint))
        ranked.sort(reverse=True)
        for _buyers, _net, mint in ranked:
            if slots_free <= 0 or len(orders) >= max_orders:
                break
            if mint in positions:
                continue
            cap = state.max_buy_lamports(mint)
            leg_cap = scout_sol * (3.0 if harvests.get(mint, 0) else 1.0)
            amount = min(int(leg_cap * SOL), cap)
            if amount < int(SCOUT_MIN_SOL * SOL):
                continue
            if free_cash - amount - TX_LAMPORTS < int(CASH_FLOOR_SOL * SOL):
                break
            orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                           "max_slippage_bps": BUY_SLIPPAGE_BPS})
            positions[mint] = Position(mint, slot, amount)
            if amount >= int(0.01 * SOL):
                traded_mints.add(mint)
            free_cash -= amount + TX_LAMPORTS
            slots_free -= 1
            orders_sent += 1
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
