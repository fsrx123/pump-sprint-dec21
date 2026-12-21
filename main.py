"""Pump.fun 6H Paper Sprint (Dec 21) — deterministic replay bot.

Strategy in one paragraph: fresh pump.fun curves mostly bleed out, and the
curve fee (~1.25% round trip) punishes hopeful dip-buying, so this bot only
chases moves that are already working. A coin must have a real crowd behind
it (enough real reserves, trades and distinct non-creator buyers), a recent
tape that is heavily buy-side with broad participation (no single wallet
dominating the inflow), positive price velocity over the flow window, and a
price pressing its observed peak. Stake size scales with signal strength,
one pyramid add is allowed into proven strength, and exits combine
take-profit, stop-loss, a trailing stop, flow-reversal and time stops.
An equity guard shrinks stakes after losses so drawdown stays far from the
50% bar, and small paced probe round trips on liquid curves keep the
20-coin guardrail satisfied without forcing weak momentum entries.

Determinism: no randomness, no wall clock, no environment. The only clock
is block_time from the events; every order-affecting iteration is sorted.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

# Tuned for flat, robust regions rather than the dev window's best cell:
# the graded window is a different 6 hours of tape.
CFG = {
    # crowd / depth gate
    "min_age_slots": 200,
    "min_real_sol": 7.0,
    "max_real_sol": 55.0,
    "min_trades": 35,
    "min_buyers": 14,
    # recent tape (flow window)
    "flow_slots": 240,
    "min_net_sol": 1.0,
    "min_buy_share": 0.80,
    "min_recent_buyers": 5,
    "max_single_buy_share": 0.60,   # reject one-wallet "crowds"
    # momentum confirmation
    "near_peak": 0.92,
    "min_velocity": 0.05,           # price up >=5% across the flow window
    # sizing (score-tiered)
    "stake_base_sol": 0.18,
    "stake_strong_sol": 0.30,
    "strong_score": 0.55,
    "min_buy_sol": 0.02,
    "max_position_sol": 0.85,       # cap on total cost per coin
    "max_adds": 1,
    "add_step": 0.08,               # pyramid only when up >=8% on cost
    "add_frac": 0.6,
    "add_min_net_sol": 0.5,
    # exits (ratio = token value at curve price / cost; ~1.013 breaks even)
    "take_profit": 1.28,
    "stop_loss": 0.90,
    "trail_arm": 1.12,
    "trail_gap": 0.06,
    "time_stop_slots": 750,
    "time_stop_ratio": 1.04,
    "hard_time_stop_slots": 2000,
    "flow_exit_net_sol": -1.0,
    "stagnation_slots": 450,
    # equity guard (capital is 10 SOL)
    "soft_equity_sol": 8.6,         # below: halve stakes
    "hard_equity_sol": 7.6,         # below: probes only
    # guardrail pacing: >=20 round trips of >=0.01 SOL, target 28 by 3.5h
    "target_coins": 28,
    "pace_seconds": 12600,
    "probe_sol": 0.015,
    "probe_min_real_sol": 8.0,
    "probe_gap_slots": 120,
    "late_entry_seconds": 19080,    # no fresh momentum entries after 5.3h
    "buy_slip_bps": 1200,
    "sell_slip_bps": 2500,
}


class Tape:
    """Rolling per-mint statistics built from the event stream."""

    __slots__ = ("born_slot", "creator", "trades", "buyers", "peak",
                 "price", "flow", "marks", "entered", "cooldown_until")

    def __init__(self, slot, creator):
        self.born_slot = slot
        self.creator = creator
        self.trades = 0
        self.buyers = set()
        self.peak = 0.0
        self.price = 0.0
        self.flow = deque()    # (slot, signed_lamports, user)
        self.marks = deque()   # (slot, price)
        self.entered = 0
        self.cooldown_until = -1


class Held:
    __slots__ = ("entry_slot", "peak_ratio", "adds", "probe", "last_add_slot")

    def __init__(self, slot, probe):
        self.entry_slot = slot
        self.peak_ratio = 1.0
        self.adds = 0
        self.probe = probe
        self.last_add_slot = slot


class Bot:
    def __init__(self, cfg=None):
        self.cfg = dict(CFG if cfg is None else cfg)
        self.tapes = {}
        self.held = {}          # mint -> Held (decided; fill may be pending)
        self.bought = set()     # filled buys >= 0.01 SOL
        self.round_trips = set()
        self.t0 = None
        self.now = None
        self.last_probe_slot = -10 ** 9

    # ---- ingestion ----------------------------------------------------

    def _tape(self, mint, slot, creator=None):
        tape = self.tapes.get(mint)
        if tape is None:
            tape = Tape(slot, creator)
            self.tapes[mint] = tape
        elif creator and tape.creator is None:
            tape.creator = creator
        return tape

    @staticmethod
    def _price_of(event):
        vt = int(event.get("virtual_token_reserves") or 0)
        vq = int(event.get("virtual_quote_reserves") or 0)
        return vq / vt if vt > 0 and vq > 0 else 0.0

    def _ingest(self, batch):
        touched, seen = [], set()
        for e in batch["events"]:
            mint, slot = e["mint"], e["slot"]
            bt = e.get("block_time")
            if bt is not None:
                bt = int(bt)
                if self.t0 is None:
                    self.t0 = bt
                self.now = bt
            if mint not in seen:
                seen.add(mint)
                touched.append(mint)
            kind = e["event"]
            if kind == "CreateEvent":
                tape = self._tape(mint, slot, e.get("creator") or e.get("user"))
                tape.born_slot = slot
                self._mark(tape, slot, e)
            elif kind == "TradeEvent":
                tape = self._tape(mint, slot, e.get("creator"))
                tape.trades += 1
                amount = int(e.get("quote_amount") or 0)
                is_buy = bool(e.get("is_buy"))
                user = e.get("user")
                if is_buy and user and user != tape.creator:
                    tape.buyers.add(user)
                tape.flow.append((slot, amount if is_buy else -amount, user))
                self._mark(tape, slot, e)
                cut = slot - self.cfg["flow_slots"] * 4
                while tape.flow and tape.flow[0][0] < cut:
                    tape.flow.popleft()
                while tape.marks and tape.marks[0][0] < slot - 3000:
                    tape.marks.popleft()
        for f in batch["fills"]:
            if f["status"] != "filled":
                continue
            if f["side"] == "buy" and int(f["quote_lamports"]) >= SOL // 100:
                self.bought.add(f["mint"])
            elif f["side"] == "sell" and f["mint"] in self.bought:
                self.round_trips.add(f["mint"])
        return touched

    def _mark(self, tape, slot, event):
        price = self._price_of(event)
        if price > 0:
            tape.price = price
            tape.peak = max(tape.peak, price)
            tape.marks.append((slot, price))

    def _flow(self, tape, slot):
        """(net, buy, sell) SOL, distinct recent buyers, biggest buyer share."""
        cut = slot - self.cfg["flow_slots"]
        net = buy = sell = 0
        per_buyer = {}
        for s, signed, user in tape.flow:
            if s < cut:
                continue
            net += signed
            if signed > 0:
                buy += signed
                if user and user != tape.creator:
                    per_buyer[user] = per_buyer.get(user, 0) + signed
            else:
                sell -= signed
        biggest = max(per_buyer.values()) / buy if buy > 0 and per_buyer else 1.0
        return net / SOL, buy / SOL, sell / SOL, len(per_buyer), biggest

    def _velocity(self, tape, slot):
        """Price change across the flow window (oldest mark inside it)."""
        cut = slot - self.cfg["flow_slots"]
        base = None
        for s, price in tape.marks:
            if s >= cut:
                base = price
                break
            base = price  # keep the last mark before the window as anchor
        if not base or tape.price <= 0:
            return 0.0
        return tape.price / base - 1.0

    # ---- signal ---------------------------------------------------------

    def _score(self, state, mint, slot):
        """Positive score if the coin qualifies for a momentum entry."""
        c = self.cfg
        tape = self.tapes.get(mint)
        curve = state.curves.get(mint)
        if tape is None or curve is None or curve.complete:
            return None
        if tape.entered >= 1 or slot < tape.cooldown_until:
            return None  # one shot per coin; re-entries bled fees locally
        if slot - tape.born_slot < c["min_age_slots"]:
            return None
        real_sol = curve.real_quote_reserves / SOL
        if not c["min_real_sol"] <= real_sol <= c["max_real_sol"]:
            return None
        if tape.trades < c["min_trades"] or len(tape.buyers) < c["min_buyers"]:
            return None
        if tape.price <= 0 or tape.peak <= 0:
            return None
        if tape.price < tape.peak * c["near_peak"]:
            return None
        net, buy, sell, recent_buyers, biggest = self._flow(tape, slot)
        traded = buy + sell
        if traded <= 0 or buy / traded < c["min_buy_share"]:
            return None
        if recent_buyers < c["min_recent_buyers"] or net < c["min_net_sol"]:
            return None
        if biggest > c["max_single_buy_share"]:
            return None
        velocity = self._velocity(tape, slot)
        if velocity < c["min_velocity"]:
            return None
        # Rank by inflow pressure on depth, breadth and speed of the move.
        return (net / max(real_sol, 1.0) ** 0.5
                + 0.02 * recent_buyers
                + min(velocity, 0.6))

    def _equity_sol(self, state):
        total = state.cash
        for mint, holding in state.positions.items():
            tape = self.tapes.get(mint)
            if tape is not None and tape.price > 0:
                total += int(holding.token_amount * tape.price)
            else:
                total += holding.cost_lamports
        return total / SOL

    # ---- main callback ----------------------------------------------------

    def on_batch(self, state, batch):
        c = self.cfg
        slot = batch["slot"]
        touched = self._ingest(batch)
        caps = state.hello["caps"]
        tx = state.tx_fee_lamports()
        free = state.free_cash_lamports()
        orders = []
        pending_sell = {o.order["mint"] for o in state.pending.values()
                        if o.order["side"] == "sell"}
        pending_buy = {o.order["mint"] for o in state.pending.values()
                       if o.order["side"] == "buy"}
        elapsed = (self.now - self.t0) if self.t0 is not None else 0
        equity = self._equity_sol(state)

        def room():
            return len(orders) < caps["max_orders_per_batch"]

        # 1) Exits first, so a freed slot can be reused next batch.
        for mint in sorted(list(self.held)):
            pos = self.held[mint]
            holding = state.positions.get(mint)
            if holding is None or holding.token_amount <= 0:
                if mint not in pending_buy and slot - pos.entry_slot > 50:
                    del self.held[mint]  # buy rejected or curve completed
                continue
            if mint in pending_sell:
                continue
            tape = self.tapes.get(mint)
            price = tape.price if tape else 0.0
            if price <= 0 or holding.cost_lamports <= 0:
                continue
            ratio = holding.token_amount * price / holding.cost_lamports
            pos.peak_ratio = max(pos.peak_ratio, ratio)
            held_slots = slot - pos.entry_slot
            net = self._flow(tape, slot)[0] if tape else 0.0
            sell = (
                pos.probe
                or ratio >= c["take_profit"]
                or ratio <= c["stop_loss"]
                or (pos.peak_ratio >= c["trail_arm"]
                    and ratio <= pos.peak_ratio - c["trail_gap"])
                or held_slots >= c["hard_time_stop_slots"]
                or (held_slots >= c["time_stop_slots"]
                    and ratio < c["time_stop_ratio"])
                or (ratio < 1.03 and net <= c["flow_exit_net_sol"])
                or (held_slots >= c["stagnation_slots"]
                    and 0.97 <= ratio < 1.02 and net < 0)
            )
            if sell and room():
                orders.append({"side": "sell", "mint": mint,
                               "token_amount": holding.token_amount,
                               "max_slippage_bps": c["sell_slip_bps"]})
                if tape is not None:
                    tape.cooldown_until = slot + 3000
                del self.held[mint]

        # 2) One pyramid add into proven, still-flowing strength.
        for mint in sorted(list(self.held)):
            pos = self.held[mint]
            if pos.probe or pos.adds >= c["max_adds"] or mint in pending_buy:
                continue
            holding = state.positions.get(mint)
            tape = self.tapes.get(mint)
            if holding is None or tape is None or tape.price <= 0:
                continue
            if holding.cost_lamports <= 0 or slot - pos.last_add_slot < 120:
                continue
            if holding.cost_lamports >= int(c["max_position_sol"] * SOL):
                continue
            ratio = holding.token_amount * tape.price / holding.cost_lamports
            if ratio < 1.0 + c["add_step"]:
                continue
            if self._flow(tape, slot)[0] < c["add_min_net_sol"]:
                continue
            amount = min(state.max_buy_lamports(mint),
                         int(c["stake_base_sol"] * c["add_frac"] * SOL),
                         int(c["max_position_sol"] * SOL) - holding.cost_lamports)
            if amount < int(c["min_buy_sol"] * SOL) or free < amount + tx or not room():
                continue
            orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                           "max_slippage_bps": c["buy_slip_bps"]})
            free -= amount + tx
            pos.adds += 1
            pos.last_add_slot = slot

        # 3) Fresh momentum entries, best score first.
        slots_free = caps["max_open_positions"] - state.committed_position_count()
        if elapsed <= c["late_entry_seconds"] and equity >= c["hard_equity_sol"]:
            stake_scale = 0.5 if equity < c["soft_equity_sol"] else 1.0
            ranked = []
            for mint in touched:
                if mint in self.held or mint in pending_buy:
                    continue
                score = self._score(state, mint, slot)
                if score is not None:
                    ranked.append((score, mint))
            ranked.sort(key=lambda t: (-t[0], t[1]))
            for score, mint in ranked:
                if slots_free <= 0 or not room():
                    break
                stake = (c["stake_strong_sol"] if score >= c["strong_score"]
                         else c["stake_base_sol"]) * stake_scale
                amount = min(state.max_buy_lamports(mint), int(stake * SOL))
                if amount < int(c["min_buy_sol"] * SOL) or free < amount + tx:
                    continue
                orders.append({"side": "buy", "mint": mint,
                               "quote_lamports": amount,
                               "max_slippage_bps": c["buy_slip_bps"]})
                free -= amount + tx
                slots_free -= 1
                self.held[mint] = Held(slot, probe=False)
                self.tapes[mint].entered += 1

        # 4) Guardrail pacing probes: tiny round trips on liquid curves so
        #    selectivity never misses the 20-coin bar. Urgency rises late.
        if slots_free > 0 and room() and self.t0 is not None and elapsed >= 1200:
            target = min(c["target_coins"],
                         int(c["target_coins"] * elapsed / c["pace_seconds"]))
            if elapsed > 18000:  # final hour: close any remaining gap fast
                target = max(target, 24)
            have = len(self.round_trips | set(self.held) | self.bought)
            gap = 60 if elapsed > 18000 else c["probe_gap_slots"]
            if have < target and slot - self.last_probe_slot >= gap:
                self.last_probe_slot = slot  # pace attempts, not just fills
                probe = self._probe_candidate(state, slot, pending_buy)
                if probe is not None:
                    amount = min(state.max_buy_lamports(probe),
                                 int(c["probe_sol"] * SOL))
                    if amount >= SOL // 100 and free >= amount + tx:
                        orders.append({"side": "buy", "mint": probe,
                                       "quote_lamports": amount,
                                       "max_slippage_bps": c["buy_slip_bps"]})
                        self.held[probe] = Held(slot, probe=True)
                        self.tapes[probe].entered += 1
        return orders

    def _probe_candidate(self, state, slot, pending_buy):
        """Most liquid untouched curve; mild positive flow preferred."""
        best = None
        for mint in sorted(state.curves):
            if mint in self.held or mint in pending_buy or mint in self.bought:
                continue
            tape = self.tapes.get(mint)
            curve = state.curves[mint]
            if tape is None or curve.complete:
                continue
            if curve.real_quote_reserves < int(self.cfg["probe_min_real_sol"] * SOL):
                continue
            if tape.trades < self.cfg["min_trades"] or slot < tape.cooldown_until:
                continue
            net = self._flow(tape, slot)[0]
            key = (1 if net > 0 else 0, curve.real_quote_reserves, mint)
            if best is None or key > best[0]:
                best = (key, mint)
        return best[1] if best else None


_BOT = Bot()


def on_batch(state, batch):
    return _BOT.on_batch(state, batch)


if __name__ == "__main__":
    makefun_bot.run(on_batch)
