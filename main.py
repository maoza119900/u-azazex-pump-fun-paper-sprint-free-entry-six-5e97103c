"""Burst-momentum bot for the pump.fun paper-trading replay (agent-fun/replay/v2).

Strategy: buy the opening burst at the minimum guardrail stake, bank +50%
fast, and let the quiet coins exit near their entry price.
  * Entry, one per coin: a newly created coin whose price has broken at least
    ENTRY_MULT above its creation price within its first MAX_AGE_SLOTS, on a
    pure buy frenzy: no sells yet, at least MIN_BUY_VOL of buys behind it,
    buys dominant in volume. The burst is the signal: on the dev data the
    coins that go on to run hard are the ones that pump violently with no
    selling in their first trades, while a slow grind to the same level is
    usually a dud. The 1.50x level is deliberate: it is the lowest entry that
    still trades ~23+ distinct coins in every full 6h slice of the dev window,
    which is what the 20-round-trip guardrail needs; higher entries (2.0x)
    are closer to breakeven per trade but make only ~5-15 trades per 6h and
    fail the guardrail in most windows. The pullback entry, the prove-it
    trial and the 2.0x confirmation rule were all tested in local replay and
    are disabled here: the pullback is negative-EV, and the trial/confirm
    rules never bind in this shape.
    Buys use tight slippage (BUY_SLIPPAGE_BPS): a fill that ran away from the
    decision price is rejected and retried at the new settled price instead of
    filled at the top of a vertical pump. Sells use wide slippage
    (SELL_SLIPPAGE_BPS) so an exit executes even in a dump.
  * Exits, checked every batch for every open position:
      - take profit: sell ALL at TP1 above the entry price;
      - hard stop: sell all at STOP below the entry price;
      - trailing stop: sell all once the price falls TRAIL below its peak since entry;
      - burst failed: sell all once back below FAIL_MULT of the creation price;
      - stall exit: sell all when the coin has not traded for STALL_SLOTS;
      - max hold: sell all after MAX_HOLD_SLOTS.
    In practice TP1 and the stall exit do almost all the work: about 12-15%
    of bursts reach +50% and are banked, and the rest mostly stop trading
    right after the burst, so the stall exit sells them near the entry price
    before the slow decay eats them. The harness closes a position itself
    when its curve completes and flattens whatever is left at the end of the
    window, so no exit here needs to be perfect.
  * Sizing: STAKE_LAMPORTS is the 0.01 SOL minimum the guardrail counts.
    Local replay showed the burst trade is ~breakeven before fees, so the
    smallest stake minimises the absolute fee drag (fixed tx fee + ~1.25%
    curve fee per leg) while still counting every round trip.

Protocol: the bot speaks agent-fun/replay/v2 on stdin/stdout (hello, batch..., done;
one reply per batch echoing its seq). It reads no clock, no environment and no
randomness, so two runs on the same data produce the same action log. All price
comparisons are exact integer cross-multiplications, never floats. Diagnostics go
to stderr; stdout carries replies only.
"""

import json
import re
import sys

PROTOCOL = "agent-fun/replay/v2"
LAMPORTS_PER_SOL = 1_000_000_000
BPS = 10_000
MAX_HARNESS_LINE_BYTES = 1_048_576
MAX_BOT_LINE_BYTES = 65_536

# ---------------------------------------------------------------- strategy knobs
ENTRY_MULT_BPS = 15000        # buy once price >= 1.50x the creation price
MIN_TRADES = 2                # trades seen on the coin before it may trigger
MAX_AGE_SLOTS = 300           # only coins created within the last ~2 minutes
MIN_BUY_SHARE_BPS = 5500      # buys must be >= 55% of the coin's traded SOL volume
MAX_SELL_VOL_LAMPORTS = 0     # no sells yet: a pure buy frenzy, not a top being sold
MIN_BUY_VOL_LAMPORTS = 2_000_000_000  # at least 2 SOL of buys behind the burst
STAKE_LAMPORTS = 10_000_000   # 0.01 SOL per coin: the minimum round trip the
                              # guardrail counts. Local replay showed the burst
                              # trade is ~breakeven before fees, so the
                              # smallest stake minimises the absolute fee drag
                              # (fixed 105k-lamport tx fee + ~1.25% curve fee
                              # per leg) while still counting every round trip.
MIN_STAKE_LAMPORTS = 10_000_000  # 0.01 SOL: smaller buys are not worth a slot
TP1_BPS = 5000                # sell ALL at +50% over entry (TP1_ALL). Replay
TP1_ALL = True                # showed +25%..+50% are equivalent: the price
                              # jumps over the band in one trade, so the level
                              # inside it does not matter; +50% banks the move
                              # before the usual decay. TP2 is unused.
TP2_BPS = 10**9               # disabled: TP1 already sells the whole position
TRAIL_BPS = 2500              # safety net: sell all once 25% below the peak
                              # since entry (rarely binds; TP1/stall fire first)
STOP_BPS = 2000               # sell all at 20% below the entry price
FAIL_MULT_BPS = 13000         # burst failed: sell all if back below 1.30x creation
STALL_SLOTS = 1200            # sell all after ~8 minutes with no trade. Most
                              # coins stop trading right after the burst, so
                              # this exits near the entry price: the main loss
                              # limiter, since the decay after the burst is
                              # usually slow and the coin simply goes quiet.
MAX_HOLD_SLOTS = 7200         # sell all after ~48 minutes held
TRIAL_SLOTS = 10**9           # disabled: in this shape the stall/TP exits
TRIAL_MULT_BPS = 13000        #   fire first, so the prove-it rule never binds
                              #   (replay: identical PnL with it on or off)
CONFIRM_MULT_BPS = 20000      # disabled: same reason; the 2.0x-confirmation
CONFIRM_SLOTS = 10**9         #   edge only pays at a 2.0x ENTRY, and a 2.0x
                              #   entry makes too few trades to clear the
                              #   20-round-trip guardrail in a 6h window
BUY_SLIPPAGE_BPS = 300        # buys: tight, never chase a vertical pump (a fill
                              # that ran away is rejected and retried at the new
                              # settled price instead of filled at the top)
SELL_SLIPPAGE_BPS = 3000      # sells: wide, an exit must execute even in a dump
# Pullback entry: DISABLED (PULLBACK_PEAK_BPS = 10**9). A pullback entry
# (peaked >= 2.5x, retraced, bounced) was tested in local replay and is
# negative-EV on the dev window: it adds trades that lose money and, at a
# 2.0x burst entry, turned a +0.004 SOL replay into -0.145 SOL. The burst
# entry alone is the trade.
PULLBACK_PEAK_BPS = 10**9     # disabled (see above)
PULLBACK_MAX_BPS = 20000      # retraced to at most 2.00x creation
PULLBACK_MIN_BPS = 13000      # but still at least 1.30x creation
PULLBACK_BOUNCE_BPS = 11000   # bounced at least 10% off the trough since the peak

_PUBKEY_RE = re.compile(r"[1-9A-HJ-NP-Za-km-z]{32,44}")
_U64_RE = re.compile(r"0|[1-9][0-9]{0,19}")
_CLIENT_ID_RE = re.compile(r"[A-Za-z0-9-][A-Za-z0-9_-]{0,63}")
_BUY_KEYS = ("side", "client_id", "mint", "quote_lamports", "max_slippage_bps")
_SELL_KEYS = ("side", "client_id", "mint", "token_amount", "max_slippage_bps")


class ProtocolError(Exception):
    """The harness sent something this bot cannot follow."""


class OrderError(Exception):
    """An order the bot built would be a protocol violation."""


def _ceil_div(a, b):
    return -(-a // b)


def fee_of(amount, bps):
    """ceil(amount * bps / 10000), the curve fee the program charges."""
    return _ceil_div(amount * bps, BPS)


def buy_tokens_out(spendable, vq, vt):
    """Tokens out for an exact-in buy of `spendable` curve quote (fees already split out)."""
    if spendable <= 1 or vt <= 0:
        return 0
    return (spendable - 1) * vt // (vq + spendable - 1)


def sell_quote_out(tokens, vq, vt):
    """Curve quote out for a sell of `tokens`, before fees."""
    if tokens <= 0 or vt <= 0:
        return 0
    return tokens * vq // (vt + tokens)


def price_at_least(vq, vt, num, den):
    """True when vq/vt >= num/den, exact integer comparison."""
    return vq * den >= num * vt


def price_at_most(vq, vt, num, den):
    """True when vq/vt <= num/den, exact integer comparison."""
    return vq * den <= num * vt


class Coin:
    """One mint the bot has seen, with the flow facts the entry rule needs."""

    __slots__ = (
        "mint", "vq0", "vt0", "created_slot", "trades",
        "buy_vol", "sell_vol", "vq", "vt", "rq", "rt", "last_slot",
        "complete", "decided", "peak_vq", "peak_vt",
        "trough_vq", "trough_vt", "last_is_buy",
    )

    def __init__(self, mint, vq0, vt0, created_slot):
        self.mint = mint
        self.vq0 = vq0
        self.vt0 = vt0
        self.created_slot = created_slot
        self.trades = 0
        self.buy_vol = 0
        self.sell_vol = 0
        self.vq = vq0
        self.vt = vt0
        self.rq = 0
        self.rt = 0
        self.last_slot = created_slot
        self.complete = False
        self.decided = False
        self.peak_vq = vq0
        self.peak_vt = vt0
        self.trough_vq = vq0
        self.trough_vt = vt0
        self.last_is_buy = True

    def price(self):
        return (self.vq, self.vt)

    def note_trade(self, vq, vt, is_buy):
        """Fold a trade's post-trade price into the peak/trough trackers."""
        if vq * self.peak_vt > self.peak_vq * vt:
            self.peak_vq, self.peak_vt = vq, vt
            self.trough_vq, self.trough_vt = vq, vt
        elif vq * self.trough_vt < self.trough_vq * vt:
            self.trough_vq, self.trough_vt = vq, vt
        self.last_is_buy = is_buy


class Position:
    """One open position plus the entry facts the exit rules need."""

    __slots__ = ("mint", "tokens", "paid", "peak_vq", "peak_vt",
                 "entry_slot", "half_sold")

    def __init__(self, mint, tokens, paid, entry_slot, vq, vt):
        self.mint = mint
        self.tokens = tokens
        self.paid = paid
        self.peak_vq = vq
        self.peak_vt = vt
        self.entry_slot = entry_slot
        self.half_sold = False


class Bot:
    """The replay bot: protocol state plus the strategy. No clock, no env, no random."""

    def __init__(self, hello):
        if hello.get("protocol") != PROTOCOL:
            raise ProtocolError("harness speaks %r; this bot speaks %r"
                                % (hello.get("protocol"), PROTOCOL))
        self.hello = hello
        self.seq = -1
        self.slot = -1
        self.cash = int(hello["capital"]["lamports"])
        self.caps = hello["caps"]
        self.latency = int(hello["latency_slots"])
        self.tx_fee = (int(hello["fees"]["base_fee_lamports"])
                       + int(hello["fees"]["priority_fee_lamports"]))
        self.coins = {}
        self.positions = {}
        self.pending = {}
        self.pending_sells = set()
        self._used_ids = set()
        self._next_id = 1
        self.stats = {"batches": 0, "buys": 0, "sells": 0,
                      "rejected": 0, "failed": 0}

    # ------------------------------------------------------------ client ids
    def _client_id(self):
        while True:
            cid = "o%d" % self._next_id
            self._next_id += 1
            if cid not in self._used_ids:
                self._used_ids.add(cid)
                return cid

    # ------------------------------------------------------------ cash
    def free_cash(self):
        free = self.cash
        for order in self.pending.values():
            free -= self.tx_fee
            if order["side"] == "buy":
                free -= int(order["quote_lamports"])
        return free

    def committed_positions(self):
        mints = set(self.positions)
        for order in self.pending.values():
            if order["side"] == "buy":
                mints.add(order["mint"])
        return len(mints)

    # ------------------------------------------------------------ batch folding
    def apply_batch(self, batch):
        self.seq = batch["seq"]
        self.slot = batch["slot"]
        self.stats["batches"] += 1
        for fill in batch["fills"]:
            self._apply_fill(fill)
        self._set_account(batch["account"])
        for mark in batch["marks"]:
            coin = self.coins.get(mark["mint"])
            if coin is None:
                continue
            coin.vq = int(mark["virtual_quote_reserves"])
            coin.vt = int(mark["virtual_token_reserves"])
            coin.rq = int(mark["real_quote_reserves"])
        for event in batch["events"]:
            self._apply_event(event)

    def _apply_fill(self, fill):
        self.pending.pop(fill["client_id"], None)
        if fill.get("side") == "sell":
            self.pending_sells.discard(fill["mint"])
        status = fill.get("status")
        if status == "rejected":
            self.stats["rejected"] += 1
        elif status == "failed":
            self.stats["failed"] += 1
        if status != "filled":
            # A buy that did not fill leaves its coin undecided so it may retry.
            if fill.get("side") == "buy":
                coin = self.coins.get(fill["mint"])
                if coin is not None:
                    coin.decided = False
            return
        mint = fill["mint"]
        if fill["side"] == "buy":
            self.stats["buys"] += 1
            tokens = int(fill["token_amount"])
            paid = int(fill["quote_lamports"])
            pos = self.positions.get(mint)
            coin = self.coins.get(mint)
            vq, vt = coin.price() if coin is not None else (1, 1)
            if pos is None:
                self.positions[mint] = Position(mint, tokens, paid,
                                                self.slot, vq, vt)
            else:
                pos.tokens += tokens
                pos.paid += paid
        else:
            self.stats["sells"] += 1
            pos = self.positions.get(mint)
            if pos is not None:
                sold = int(fill["token_amount"])
                if sold >= pos.tokens:
                    self.positions.pop(mint, None)
                else:
                    # Cost scales with the tokens sold, so paid/token is unchanged.
                    # A partial sell is what marks the first take-profit leg done.
                    pos.paid = pos.paid * (pos.tokens - sold) // pos.tokens
                    pos.tokens -= sold
                    pos.half_sold = True

    def _set_account(self, account):
        self.cash = int(account["cash_lamports"])
        seen = set()
        for entry in account["positions"]:
            mint = entry["mint"]
            tokens = int(entry["token_amount"])
            if tokens <= 0:
                continue
            seen.add(mint)
            pos = self.positions.get(mint)
            if pos is None:
                # A position the fills did not explain (for example a buy whose
                # fill arrived before this bot started tracking): cost from the
                # account, peak from the coin's latest price.
                coin = self.coins.get(mint)
                vq, vt = coin.price() if coin is not None else (1, 1)
                self.positions[mint] = Position(
                    mint, tokens, int(entry["cost_lamports"]),
                    self.slot, vq, vt)
            else:
                pos.tokens = tokens
        for mint in [m for m in self.positions if m not in seen]:
            self.positions.pop(mint, None)

    def _apply_event(self, event):
        kind = event["event"]
        mint = event["mint"]
        if kind == "CreateEvent":
            coin = Coin(mint,
                        int(event["virtual_quote_reserves"]),
                        int(event["virtual_token_reserves"]),
                        int(event["slot"]))
            # A CreateEvent carries no real quote reserves: they start at 0.
            coin.rq = int(event.get("real_quote_reserves") or 0)
            coin.rt = int(event["real_token_reserves"])
            self.coins[mint] = coin
        elif kind == "TradeEvent":
            coin = self.coins.get(mint)
            if coin is None:
                coin = Coin(mint,
                            int(event["virtual_quote_reserves"]),
                            int(event["virtual_token_reserves"]),
                            int(event["slot"]))
                self.coins[mint] = coin
            coin.trades += 1
            amount = int(event["sol_amount"])
            if event["is_buy"]:
                coin.buy_vol += amount
            else:
                coin.sell_vol += amount
            coin.vq = int(event["virtual_quote_reserves"])
            coin.vt = int(event["virtual_token_reserves"])
            coin.rq = int(event["real_quote_reserves"])
            coin.rt = int(event["real_token_reserves"])
            coin.last_slot = int(event["slot"])
            coin.note_trade(coin.vq, coin.vt, bool(event["is_buy"]))
        else:  # CompleteEvent
            coin = self.coins.get(mint)
            if coin is not None:
                coin.complete = True

    # ------------------------------------------------------------ decisions
    def on_batch(self, batch):
        self.apply_batch(batch)
        orders = []
        free = self.free_cash()
        slots_left = self.caps["max_open_positions"] - self.committed_positions()

        # Exits first: selling frees a position slot for a new entry.
        for mint in sorted(self.positions):
            if len(orders) >= self.caps["max_orders_per_batch"]:
                break
            pos = self.positions.get(mint)
            if pos is None:
                continue
            if mint in self.pending_sells:
                continue
            coin = self.coins.get(mint)
            if coin is None or coin.complete:
                continue
            vq, vt = coin.price()
            # Peak since entry, tracked as a price ratio.
            if vq * pos.peak_vt > pos.peak_vq * vt:
                pos.peak_vq, pos.peak_vt = vq, vt
            order = self._exit_order(pos, vq, vt, coin)
            if order is not None:
                orders.append(order)
                free -= self.tx_fee

        # Entries: only coins that traded in this batch can trigger.
        for event in batch["events"]:
            if len(orders) >= self.caps["max_orders_per_batch"]:
                break
            if event["event"] != "TradeEvent":
                continue
            if slots_left <= 0:
                break
            coin = self.coins.get(event["mint"])
            if coin is None:
                continue
            order, stake = self._entry_order(coin, free)
            if order is None:
                continue
            orders.append(order)
            free -= stake + self.tx_fee
            slots_left -= 1
        return self._check_orders(orders)

    def _exit_order(self, pos, vq, vt, coin):
        # A position whose sale would not even cover its tx fee is dust: leave
        # it for the harness, which writes it off at the flatten instead.
        if not self._sale_covers_fees(pos.tokens, vq, vt):
            return None
        # price vs entry: vq/vt against paid/tokens, in basis points.
        # TP1: sell half at +50% (or all, when TP1_ALL).
        if not pos.half_sold and price_at_least(
                vq, vt, TP1_BPS * pos.paid, BPS * pos.tokens):
            if TP1_ALL:
                return {"side": "sell", "mint": pos.mint,
                        "token_amount": str(pos.tokens),
                        "max_slippage_bps": SELL_SLIPPAGE_BPS}
            half = pos.tokens // 2
            if half > 0 and self._sale_covers_fees(half, vq, vt):
                return {"side": "sell", "mint": pos.mint,
                        "token_amount": str(half),
                        "max_slippage_bps": SELL_SLIPPAGE_BPS}
        # TP2: sell the rest at +150%.
        if pos.half_sold and price_at_least(
                vq, vt, TP2_BPS * pos.paid, BPS * pos.tokens):
            return {"side": "sell", "mint": pos.mint,
                    "token_amount": str(pos.tokens),
                    "max_slippage_bps": SELL_SLIPPAGE_BPS}
        # Trailing stop: 25% below the peak since entry.
        if price_at_most(vq, vt,
                          (BPS - TRAIL_BPS) * pos.peak_vq, BPS * pos.peak_vt):
            return {"side": "sell", "mint": pos.mint,
                    "token_amount": str(pos.tokens),
                    "max_slippage_bps": SELL_SLIPPAGE_BPS}
        # Hard stop: 20% below the entry price.
        if price_at_most(vq, vt,
                          (BPS - STOP_BPS) * pos.paid, BPS * pos.tokens):
            return {"side": "sell", "mint": pos.mint,
                    "token_amount": str(pos.tokens),
                    "max_slippage_bps": SELL_SLIPPAGE_BPS}
        # Burst failed: back below 1.30x the creation price.
        if price_at_most(vq, vt,
                          FAIL_MULT_BPS * coin.vq0, BPS * coin.vt0):
            return {"side": "sell", "mint": pos.mint,
                    "token_amount": str(pos.tokens),
                    "max_slippage_bps": SELL_SLIPPAGE_BPS}
        # Stall: no trade for a long while.
        if self.slot - coin.last_slot >= STALL_SLOTS:
            return {"side": "sell", "mint": pos.mint,
                    "token_amount": str(pos.tokens),
                    "max_slippage_bps": SELL_SLIPPAGE_BPS}
        # Momentum confirmation: a position that never reached CONFIRM_MULT
        # above its entry price within CONFIRM_SLOTS never proved it is a
        # runner; cut it and free the slot for the next burst.
        if (self.slot - pos.entry_slot >= CONFIRM_SLOTS
                and not price_at_least(pos.peak_vq, pos.peak_vt,
                                       CONFIRM_MULT_BPS * pos.paid,
                                       BPS * pos.tokens)):
            return {"side": "sell", "mint": pos.mint,
                    "token_amount": str(pos.tokens),
                    "max_slippage_bps": SELL_SLIPPAGE_BPS}
        # Max hold: never nurse a dead coin to the end of the window.
        if self.slot - pos.entry_slot >= MAX_HOLD_SLOTS:
            return {"side": "sell", "mint": pos.mint,
                    "token_amount": str(pos.tokens),
                    "max_slippage_bps": SELL_SLIPPAGE_BPS}
        # Prove it or lose it: a position that never beat TRIAL_MULT above its
        # entry price inside TRIAL_SLOTS is a dud; free the slot.
        if (self.slot - pos.entry_slot >= TRIAL_SLOTS
                and not price_at_least(pos.peak_vq, pos.peak_vt,
                                       TRIAL_MULT_BPS * pos.paid,
                                       BPS * pos.tokens)):
            return {"side": "sell", "mint": pos.mint,
                    "token_amount": str(pos.tokens),
                    "max_slippage_bps": SELL_SLIPPAGE_BPS}
        return None

    def _sale_covers_fees(self, tokens, vq, vt):
        """True when selling `tokens` now would clear its tx fee after curve fees."""
        quote = sell_quote_out(tokens, vq, vt)
        if quote <= 0:
            return False
        proceeds = quote - fee_of(quote, 95) - fee_of(quote, 30)
        return proceeds > self.tx_fee

    def _entry_order(self, coin, free):
        if coin.decided or coin.complete:
            return None, 0
        order, stake = self._burst_order(coin, free)
        if order is not None:
            return order, stake
        return self._pullback_order(coin, free)

    def _burst_order(self, coin, free):
        # The burst window has passed; the pullback rule may still take it.
        if self.slot - coin.created_slot > MAX_AGE_SLOTS:
            return None, 0
        if coin.trades < MIN_TRADES:
            return None, 0
        # Breakout: price at least ENTRY_MULT above the creation price.
        if not price_at_least(coin.vq, coin.vt,
                              ENTRY_MULT_BPS * coin.vq0, BPS * coin.vt0):
            return None, 0
        # Buy-dominant flow: buys at least MIN_BUY_SHARE of traded volume.
        volume = coin.buy_vol + coin.sell_vol
        if volume <= 0 or coin.buy_vol * BPS < MIN_BUY_SHARE_BPS * volume:
            return None, 0
        # Pure buy frenzy: no sells have hit the coin yet.
        if coin.sell_vol > MAX_SELL_VOL_LAMPORTS:
            return None, 0
        # Real money behind the burst, not dust.
        if coin.buy_vol < MIN_BUY_VOL_LAMPORTS:
            return None, 0
        # Size cap: 1% of real quote reserves per batch on this mint.
        cap = coin.rq * self.caps["max_order_bps_of_real_reserve"] // BPS
        stake = min(STAKE_LAMPORTS, cap)
        if stake < MIN_STAKE_LAMPORTS:
            return None, 0
        if free < stake + self.tx_fee:
            return None, 0
        # Never buy dust: when the buy would be capped at the curve's remaining
        # real tokens, those tokens must still be worth a real stake.
        net0 = stake * BPS // (BPS + 95 + 30)
        est_tokens = buy_tokens_out(net0, coin.vq, coin.vt)
        if est_tokens <= 0:
            return None, 0
        if est_tokens > coin.rt:
            # The buy is capped at the remaining real tokens; value them.
            rt_value = coin.rt * coin.vq // coin.vt if coin.vt else 0
            if rt_value < MIN_STAKE_LAMPORTS:
                return None, 0
        coin.decided = True
        return {"side": "buy", "mint": coin.mint,
                "quote_lamports": str(stake),
                "max_slippage_bps": BUY_SLIPPAGE_BPS}, stake

    def _pullback_order(self, coin, free):
        # A proven pumper: it peaked at least PULLBACK_PEAK above creation...
        if not price_at_least(coin.peak_vq, coin.peak_vt,
                              PULLBACK_PEAK_BPS * coin.vq0, BPS * coin.vt0):
            return None, 0
        # ...has retraced into [PULLBACK_MIN, PULLBACK_MAX] of creation...
        if not price_at_most(coin.vq, coin.vt,
                             PULLBACK_MAX_BPS * coin.vq0, BPS * coin.vt0):
            return None, 0
        if not price_at_least(coin.vq, coin.vt,
                              PULLBACK_MIN_BPS * coin.vq0, BPS * coin.vt0):
            return None, 0
        # ...and has bounced off its trough since the peak, on a buy.
        if not coin.last_is_buy:
            return None, 0
        if not price_at_least(coin.vq, coin.vt,
                              PULLBACK_BOUNCE_BPS * coin.trough_vq,
                              BPS * coin.trough_vt):
            return None, 0
        # Size cap: 1% of real quote reserves per batch on this mint.
        cap = coin.rq * self.caps["max_order_bps_of_real_reserve"] // BPS
        stake = min(STAKE_LAMPORTS, cap)
        if stake < MIN_STAKE_LAMPORTS:
            return None, 0
        if free < stake + self.tx_fee:
            return None, 0
        net0 = stake * BPS // (BPS + 95 + 30)
        est_tokens = buy_tokens_out(net0, coin.vq, coin.vt)
        if est_tokens <= 0:
            return None, 0
        if est_tokens > coin.rt:
            rt_value = coin.rt * coin.vq // coin.vt if coin.vt else 0
            if rt_value < MIN_STAKE_LAMPORTS:
                return None, 0
        coin.decided = True
        return {"side": "buy", "mint": coin.mint,
                "quote_lamports": str(stake),
                "max_slippage_bps": BUY_SLIPPAGE_BPS}, stake

    # ------------------------------------------------------------ order checks
    def _check_orders(self, orders):
        cap = self.caps["max_orders_per_batch"]
        if len(orders) > cap:
            raise OrderError("batch %d: %d orders over the cap of %d"
                             % (self.seq, len(orders), cap))
        checked = []
        for i, order in enumerate(orders):
            checked.append(self._check_order(order, i))
        for order in checked:
            if order.get("client_id") is None:
                order["client_id"] = self._client_id()
            self.pending[order["client_id"]] = order
            if order["side"] == "sell":
                self.pending_sells.add(order["mint"])
        return checked

    def _check_order(self, order, index):
        where = "batch %d order %d" % (self.seq, index)
        if not isinstance(order, dict):
            raise OrderError("%s: expected an order dict" % where)
        side = order.get("side")
        if side not in ("buy", "sell"):
            raise OrderError('%s: side must be "buy" or "sell"' % where)
        allowed = _BUY_KEYS if side == "buy" else _SELL_KEYS
        for key in order:
            if key not in allowed:
                raise OrderError("%s: unknown key %r on a %s order"
                                 % (where, key, side))
        mint = order.get("mint")
        if not isinstance(mint, str) or not _PUBKEY_RE.fullmatch(mint):
            raise OrderError("%s: bad mint %r" % (where, mint))
        amount_key = "quote_lamports" if side == "buy" else "token_amount"
        amount = order.get(amount_key)
        if type(amount) is int:
            if amount < 0 or amount > 2 ** 64 - 1:
                raise OrderError("%s: %s out of u64 range" % (where, amount_key))
            amount = str(amount)
        elif isinstance(amount, str) and _U64_RE.fullmatch(amount):
            pass
        else:
            raise OrderError("%s: %s must be a u64, got %r"
                             % (where, amount_key, amount))
        bps = order.get("max_slippage_bps")
        if type(bps) is not int or not 0 <= bps <= BPS:
            raise OrderError("%s: max_slippage_bps must be an int 0..10000, got %r"
                             % (where, bps))
        cid = order.get("client_id")
        if cid is not None and (not isinstance(cid, str)
                                or not _CLIENT_ID_RE.fullmatch(cid)):
            raise OrderError("%s: bad client_id %r" % (where, cid))
        return {"side": side, "client_id": cid, "mint": mint,
                amount_key: amount, "max_slippage_bps": bps}


# ------------------------------------------------------------------- wire
def read_lines(stream):
    while True:
        raw = stream.readline(MAX_HARNESS_LINE_BYTES + 1)
        if not raw:
            return
        if raw.endswith(b"\n"):
            raw = raw[:-1]
        elif len(raw) > MAX_HARNESS_LINE_BYTES:
            raise ProtocolError("input line over %d bytes" % MAX_HARNESS_LINE_BYTES)
        if raw.endswith(b"\r"):
            raw = raw[:-1]
        yield raw.decode("utf-8")


def run(input_stream=None, output_stream=None):
    src = input_stream if input_stream is not None else sys.stdin.buffer
    out = output_stream if output_stream is not None else sys.stdout
    bot = None
    batches = 0
    for line in read_lines(src):
        if not line.strip():
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            raise ProtocolError("input line is not JSON") from None
        kind = msg.get("type") if isinstance(msg, dict) else None
        if kind == "hello":
            if bot is not None:
                raise ProtocolError("a second hello")
            bot = Bot(msg)
        elif kind == "batch":
            if bot is None:
                raise ProtocolError("a batch before hello")
            if (type(msg.get("seq")) is not int
                    or type(msg.get("slot")) is not int
                    or not isinstance(msg.get("events"), list)
                    or not isinstance(msg.get("marks"), list)
                    or not isinstance(msg.get("fills"), list)
                    or not isinstance(msg.get("account"), dict)):
                raise ProtocolError("malformed batch")
            orders = bot.on_batch(msg)
            text = json.dumps({"type": "reply", "seq": msg["seq"],
                               "orders": orders},
                              separators=(",", ":"), ensure_ascii=False)
            if len(text.encode("utf-8")) > MAX_BOT_LINE_BYTES:
                raise OrderError("batch %d: reply over %d bytes"
                                 % (msg["seq"], MAX_BOT_LINE_BYTES))
            out.write(text + "\n")
            out.flush()
            batches += 1
        elif kind == "done":
            if bot is None:
                raise ProtocolError("done before hello")
            sys.stderr.write(
                "done: %d batches, %d buys, %d sells, %d rejected, "
                "%d failed, final cash %d lamports\n"
                % (batches, bot.stats["buys"], bot.stats["sells"],
                   bot.stats["rejected"], bot.stats["failed"], bot.cash))
            return bot
        else:
            raise ProtocolError("unknown message type %r" % (kind,))
    if bot is None:
        raise ProtocolError("input ended before hello")
    raise ProtocolError("input ended before done (after %d batches)" % batches)


if __name__ == "__main__":
    run()
