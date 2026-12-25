"""Bot paper bar 1 jam: beli dip dalam yang mulai stabil, plus probe momentum kecil.

Keputusan di bar k terisi di open bar berikutnya. Semua hitungan hanya memakai
close yang sudah tiba, tanpa network dan tanpa acak, jadi dua run identik.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYMBOLS = ("FARTCOIN", "JITOSOL", "POPCAT", "RAY", "SOL", "WETH", "WIF")

MAX_WEIGHT_PCT = 25
MAX_OPEN = 6
MAX_NEW_BUYS = 5
MIN_NOTIONAL = 1_000_000
SLIPPAGE_BPS = 300
IMPACT_CAP_BPS = 200
CASH_USE_PCT = 98

DIP_SIZE_PCT = 24
DIP_DROP_24 = -0.07
DIP_LAST_BAR_FLOOR = -0.007
DIP_TAKE = 0.09
DIP_STOP = -0.055
DIP_MAX_AGE = 28
DIP_TRAIL_ARM = 0.06
DIP_TRAIL_GIVEBACK = 0.012
COOLDOWN_BARS = 2

PROBE_SIZE_PCT = 2
PROBE_MIN_SEQ = 40
PROBE_ORDER_BUDGET = 16
PROBE_MAX_AGE = 3


class Bot:
    def __init__(self):
        # close per simbol per seq, hanya dari bar yang benar-benar datang.
        self.closes = {symbol: {} for symbol in SYMBOLS}
        # meta posisi: symbol -> dict(kind, entry_seq, entry_close, peak_close)
        self.meta = {}
        self.last_sell_seq = {}
        self.orders_issued = 0

    # --- helper kecil -------------------------------------------------
    def _ret(self, symbol, seq, lookback):
        series = self.closes.get(symbol, {})
        now = series.get(seq)
        then = series.get(seq - lookback)
        if now is None or then is None or then <= 0:
            return None
        return now / then - 1.0

    def _cooling(self, symbol, seq):
        sold_at = self.last_sell_seq.get(symbol)
        return sold_at is not None and seq - sold_at <= COOLDOWN_BARS

    def _weight_room(self, state, symbol):
        held = state.positions.get(symbol)
        held_value = state.value(symbol, held.qty) if held else 0
        room = state.equity * MAX_WEIGHT_PCT // 100 - held_value
        return room if room > 0 else 0

    def _size_buy(self, state, symbol, want, cash_budget):
        """Kecilkan ukuran buy oleh weight room, sisa cash, lalu cap impact."""
        notional = min(want, self._weight_room(state, symbol), cash_budget)
        if notional < MIN_NOTIONAL:
            return 0
        impact = state.impact_bps(symbol, notional)
        if impact is None:
            return 0
        if impact > IMPACT_CAP_BPS:
            notional = notional * IMPACT_CAP_BPS // impact
        if notional < MIN_NOTIONAL:
            return 0
        return notional

    # --- callback utama ----------------------------------------------
    def on_batch(self, state, batch):
        seq = state.seq
        fresh = set()
        for bar in batch.get("bars", []):
            symbol = bar.get("symbol")
            if symbol in self.closes:
                self.closes[symbol][seq] = int(bar["c"])
                fresh.add(symbol)

        # Lookback terpanjang 24 bar; yang lebih tua tidak akan dibaca lagi.
        cutoff = seq - 24
        if cutoff > 0:
            for series in self.closes.values():
                for old_seq in [s for s in series if s < cutoff]:
                    del series[old_seq]

        if state.warming_up:
            return []

        self._reconcile(state, seq)

        orders = []
        buys = 0
        cash_budget = state.cash * CASH_USE_PCT // 100 if state.cash > 0 else 0

        # 1) Exit dulu, alfabetis, supaya slot dan meta bersih sebelum entry.
        for symbol in sorted(state.positions):
            info = self.meta.get(symbol)
            if info is None:
                continue
            age = seq - info["entry_seq"]
            close = state.close(symbol)
            should_sell = False
            if info["kind"] == "probe":
                should_sell = age >= PROBE_MAX_AGE
            else:
                if close is not None and close > info["peak_close"]:
                    info["peak_close"] = close
                entry_close = info["entry_close"]
                if close is not None and entry_close > 0:
                    gain = close / entry_close - 1.0
                    peak_gain = info["peak_close"] / entry_close - 1.0
                    trailed = (
                        peak_gain >= DIP_TRAIL_ARM
                        and close <= info["peak_close"] * (1.0 - DIP_TRAIL_GIVEBACK)
                    )
                    should_sell = gain >= DIP_TAKE or gain <= DIP_STOP or trailed
                if age >= DIP_MAX_AGE:
                    should_sell = True
            if should_sell:
                orders.append(
                    {
                        "side": "sell",
                        "symbol": symbol,
                        "qty": state.positions[symbol].qty,
                        "max_slippage_bps": SLIPPAGE_BPS,
                    }
                )
                self.orders_issued += 1
                self.last_sell_seq[symbol] = seq
                del self.meta[symbol]

        if state.equity <= 0 or state.cash <= 0:
            return orders

        # Posisi yang sedang dijual masih terpegang sampai open berikut,
        # jadi slot dihitung dari posisi kini ditambah buy baru bar ini.
        def slot_free():
            return len(state.positions) + buys < MAX_OPEN

        # 2) Entry dip: turun dalam 24 bar, bar terakhir tidak lagi jatuh bebas.
        candidates = []
        for symbol in SYMBOLS:
            if symbol in state.positions or symbol in self.meta:
                continue
            if symbol not in fresh or self._cooling(symbol, seq):
                continue
            ret24 = self._ret(symbol, seq, 24)
            ret1 = self._ret(symbol, seq, 1)
            if ret24 is None or ret1 is None:
                continue
            if ret24 <= DIP_DROP_24 and ret1 >= DIP_LAST_BAR_FLOOR:
                candidates.append((ret24, symbol))
        candidates.sort(key=lambda item: (item[0], item[1]))

        for _ret24, symbol in candidates:
            if buys >= MAX_NEW_BUYS or not slot_free():
                break
            want = state.equity * DIP_SIZE_PCT // 100
            notional = self._size_buy(state, symbol, want, cash_budget)
            if notional <= 0:
                continue
            orders.append(
                {
                    "side": "buy",
                    "symbol": symbol,
                    "notional_quote_units": notional,
                    "max_slippage_bps": SLIPPAGE_BPS,
                }
            )
            self.orders_issued += 1
            buys += 1
            cash_budget -= notional
            close = state.close(symbol)
            self.meta[symbol] = {
                "kind": "dip",
                "entry_seq": seq,
                "entry_close": close,
                "peak_close": close,
            }

        # 3) Probe momentum kecil, hanya di awal run dan bila belum ada probe.
        probe_open = any(info["kind"] == "probe" for info in self.meta.values())
        if (
            seq >= PROBE_MIN_SEQ
            and self.orders_issued < PROBE_ORDER_BUDGET
            and not probe_open
            and buys < MAX_NEW_BUYS
            and slot_free()
        ):
            ranked = []
            for symbol in SYMBOLS:
                if symbol in state.positions or symbol in self.meta:
                    continue
                if symbol not in fresh or self._cooling(symbol, seq):
                    continue
                ret12 = self._ret(symbol, seq, 12)
                if ret12 is not None:
                    ranked.append((ret12, symbol))
            if ranked:
                ranked.sort(key=lambda item: (-item[0], item[1]))
                symbol = ranked[0][1]
                want = state.equity * PROBE_SIZE_PCT // 100
                notional = self._size_buy(state, symbol, want, cash_budget)
                if notional > 0:
                    orders.append(
                        {
                            "side": "buy",
                            "symbol": symbol,
                            "notional_quote_units": notional,
                            "max_slippage_bps": SLIPPAGE_BPS,
                        }
                    )
                    self.orders_issued += 1
                    buys += 1
                    cash_budget -= notional
                    close = state.close(symbol)
                    self.meta[symbol] = {
                        "kind": "probe",
                        "entry_seq": seq,
                        "entry_close": close,
                        "peak_close": close,
                    }

        return orders

    def _reconcile(self, state, seq):
        # Meta yatim (buy ditolak / posisi sudah tertutup) dibuang setelah
        # seq masuknya lewat; posisi tanpa meta diadopsi sebagai dip.
        for symbol in list(self.meta):
            if symbol not in state.positions and seq > self.meta[symbol]["entry_seq"]:
                del self.meta[symbol]
        for symbol in state.positions:
            if symbol not in self.meta:
                close = state.close(symbol)
                self.meta[symbol] = {
                    "kind": "dip",
                    "entry_seq": seq,
                    "entry_close": close,
                    "peak_close": close,
                }


bot = Bot()

if __name__ == "__main__":
    makefun_bars.run(bot.on_batch)
