#!/usr/bin/env python3
"""
binance_grid_logger.py — continuous 1-second Binance grid. OBSERVATION-ONLY, off the hot path.

Purpose: capture the TRUE Binance tape at 1s resolution for the 3-day live run, so any Polymarket event
(trigger, de-hedge, salvage) can be superimposed onto the real market state at ANY look-back — not a
pre-committed window. This is the piece that was missing from the 60h run (which had ~12s of pre-entry
context); a continuous stream lets analysis slice 30s / 2m / 5m / 10m back, as many times as needed.

Storage contract (same discipline as feature_logger):
  * one flat row PER SECOND (scalars only — no tick arrays)
  * fixed column order; every shard is uniform and pd.concat-able
  * single file until MAX_BYTES, then rotate to <stem>_002.csv, _003, ...
  * 1s grid => ~86,400 rows/day; 3 days ~= 260k rows ~= a few MB. Never the 132MB problem.

Row schema (true tape + the signals the bot actually saw):
    ts_epoch, utc_hour,
    btc_price, cvd, sec_signed_vol, sec_trades,     # true Binance state
    z60, z300, obi, umbrella, umbrella_sigma         # the bot's live signals at that second

It does NOT compute anything heavy: it reads already-maintained values off feed/engine once per second.
"""
import asyncio, csv, os, time

COLUMNS = [
    "ts_epoch", "utc_hour",
    "btc_price", "cvd", "sec_signed_vol", "sec_trades",
    "z60", "z300", "obi", "umbrella", "umbrella_sigma",
]

MAX_BYTES = int(os.environ.get("GRID_LOG_MAX_MB", "50")) * 1024 * 1024


class BinanceGridLogger:
    """1 Hz sampler. Call start(feed, engine) once inside the running loop; it self-samples every second."""
    def __init__(self, path, period_s: float = 1.0):
        self.base = path
        self.period = period_s
        self._q = asyncio.Queue() if path else None
        self._writer = None
        self._sampler = None
        self._started = False
        # rolling per-second accumulators (fed by the same aggTrade callback the bot already runs)
        self._acc_vol = 0.0
        self._acc_trades = 0

    # ---- optional: let the bot's aggTrade handler feed per-second volume/trade counts ----
    def on_trade(self, signed_notional: float):
        """Call from feed.apply_binance() (one extra line). Accumulates this second's flow; reset on sample.
        Safe to skip — if not wired, sec_signed_vol/sec_trades just stay 0 and the grid still logs price/cvd/signals."""
        self._acc_vol += signed_notional
        self._acc_trades += 1

    def _active_path(self):
        stem, ext = os.path.splitext(self.base)
        candidates = [self.base] + [f"{stem}_{i:03d}{ext}" for i in range(2, 1000)]
        last = self.base
        for p in candidates:
            if not os.path.exists(p):
                return last if (os.path.exists(last) and os.path.getsize(last) < MAX_BYTES) else p
            last = p
            if os.path.getsize(p) < MAX_BYTES:
                return p
        return last

    def start(self, feed, engine):
        """Kick off the 1 Hz sampler + the async writer on the current running loop."""
        if not self.base or self._started:
            return
        try:
            loop = asyncio.get_event_loop()
            self._writer = loop.create_task(self._drain())
            self._sampler = loop.create_task(self._sample_loop(feed, engine))
            self._started = True
        except RuntimeError:
            pass  # no running loop yet

    async def _sample_loop(self, feed, engine):
        while True:
            await asyncio.sleep(self.period)
            try:
                # read continuously-maintained values; each call is cheap (no heavy recompute)
                try:
                    z300, z60 = engine.get_z_scores()   # this bot returns (z_300, z_60)
                except Exception:
                    z60 = z300 = None
                row = {
                    "ts_epoch": round(time.time(), 3),
                    "utc_hour": time.gmtime().tm_hour,
                    "btc_price": getattr(feed, "price", None),
                    "cvd": round(getattr(feed, "cvd", 0.0), 2),
                    "sec_signed_vol": round(self._acc_vol, 2),
                    "sec_trades": self._acc_trades,
                    "z60": (round(z60, 4) if z60 is not None else None),
                    "z300": (round(z300, 4) if z300 is not None else None),
                    "obi": round(getattr(feed, "obi", 0.0), 4),
                    "umbrella": _safe(engine, "umbrella_score"),
                    "umbrella_sigma": _safe(engine, "umbrella_ofi_sigma"),
                }
                self._acc_vol = 0.0
                self._acc_trades = 0
                self._q.put_nowait(row)
            except Exception:
                pass  # a sampling hiccup must never disturb the bot

    async def _drain(self):
        while True:
            row = await self._q.get()
            try:
                path = self._active_path()
                new = (not os.path.exists(path)) or os.path.getsize(path) == 0
                with open(path, "a", newline="") as f:
                    w = csv.DictWriter(f, fieldnames=COLUMNS, extrasaction="ignore")
                    if new:
                        w.writeheader()
                    w.writerow({k: row.get(k) for k in COLUMNS})
            except Exception:
                pass
            finally:
                self._q.task_done()


def _safe(engine, method):
    try:
        v = getattr(engine, method)()
        # umbrella_ofi_sigma may return a tuple; take the scalar sigma if so
        if isinstance(v, (tuple, list)):
            v = v[0] if v else None
        return round(v, 4) if isinstance(v, (int, float)) else None
    except Exception:
        return None
