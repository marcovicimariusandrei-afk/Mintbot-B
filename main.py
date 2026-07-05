"""
AMSA Grand Blueprint — Asymmetric Micro-Structure Arbitrage for Polymarket.
Version: 7.26 (Normalized Hyper-Paranoid Defense Matrix)
"""
import asyncio, json, math, os, sys, time, random, threading, logging, statistics, re
from collections import deque
from dataclasses import dataclass, field
# [data-collection] observation-only loggers + one-shot historical fetch. Do NOT touch execution.
from feature_logger import FeatureLogger
from binance_grid_logger import BinanceGridLogger
import historical_backfill
from enum import Enum
from http.server import BaseHTTPRequestHandler, HTTPServer, ThreadingHTTPServer
from typing import Any, Dict, List, Optional, Tuple

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s",
                    handlers=[logging.StreamHandler(sys.stdout)])
log = logging.getLogger("amsa")
VERSION = "mint-v0.2.0"
BUILD_STAMP = "mint-ab1"   # bump on each deploy to verify Railway picked up the new commit
# ============================ MINT MACHINE v0.1.0 — VARIANT A ============================
# Seeded from AMSA v7.41 (70% inherited, per design). THE STRATEGY:
#   ENTRY  = MINT: split $1.00 -> 1 YES + 1 NO via the CTF contract (PAIR_SHARES pairs/market).
#            No maker bids, no fills, no queue, no taker fee, no adverse selection. Paper mode
#            books the mint EXACTLY (0.50/0.50 x shares, cost = shares x 1.00): paper == live
#            on the entry side by construction. The old scout/bid path is bypassed, not removed.
#   DE-HEDGE = AMSA'S EXISTING GATE, UNTOUCHED (variant A: the 72%-keep machine).
#   WINNERS  = RIDE TO REDEMPTION (RIDE_WINNERS=1 default): TAKE_PROFIT and INSURANCE_SELL are
#            disabled — the calibration study (8,626 mkts) showed every early-sell level underpays.
#   BEYOND SALVAGE (user-defined 07-04): kept leg with best bid <= SALVAGE_BID_MAX (0.11) AND
#            TTR <= SALVAGE_TTR (40s) -> market sweep. AND, not OR: OR-on-price = the convicted
#            mid-window floor; OR-on-TTR would dump winners.
#   SETTLE = winners redeem $1.00/share on-chain (live) / audit books it (paper).
#   SHADOW = the 3s-persistent-burst detector (variant B's trigger) runs LOG-ONLY from day one
#            (BURST_SHADOW trades), so A-vs-B is measured on the same tape before B activates.
# LIVE-READY CONTRACT: MintEngine (web3: split/merge/redeem + approvals) is real code, the V2
#   CLOB sell path is inherited from the proven migration; MODE=paper|live is a switch, not a
#   phase. New account setup for live: DIRECT EOA (POLY_SIG_TYPE=0) so mint output, CLOB balance
#   and redemption rights live at ONE address. Contract addresses are env-overridable and MUST
#   be verified on polygonscan before first live run.
# v0.1.1 (mint-a-2): SIZE-AWARE salvage — emergency cash-out at the last venue-placeable price
#   (user 07-05: "lose a few cents, not all"): line = max(SALVAGE_BID_MAX, $1-min/qty) => 0.20 @ 5sh.
# v0.1.2 (mint-a-3): DASHBOARD LIVE TOGGLE (user 07-05) — ADMIN_TOKEN-gated POST /api/mode; flips
#   only while FLAT; live CLOB + MintEngine + approval verified BEFORE the switch; persisted to
#   DATA_DIR (survives restarts). No ADMIN_TOKEN set => toggle disabled (403).
# v0.1.3 (mint-a-4): HARD SALE (user 07-05, non-negotiable) — stranded-leg salvage is PRICE-ONLY:
#   the TTR arm is gone. The moment the naked kept leg touches the size-aware line (0.11, lifted to
#   the venue-placeable minimum at small sizes: 0.20 @ 5sh) it is SOLD — TTR 110, TTR 250, anytime.
#   "0.11 can happen TTR 110 .. why just waste money?" SALVAGE_TTR now only caps late minting.
# v0.1.3-B (mint-b1): P_WIN MATRIX + EV SALVAGE (user 07-05). P_win(gap_bps, TTR) from 52,590
#   windows (6mo of 1s data) ships as pwin_matrix.json; held leg's live P_win in telemetry each tick.
#   EV rule (bid > P_win + EV_MARGIN) IMPLEMENTED (SALVAGE_MODE=ev) but DEFAULT static: out-of-sample
#   (Jan-May matrix vs Jun-Jul prints) at REALIZABLE fills (sale = next print 3-30s later, 2% taker
#   fee) it nets -$150..-215/30d; the raw +$934 was print-selection artifact (rule picks rich/spike
#   prints that revert before a taker can hit them). EV_SHADOW rows = free forward evidence.
#   PAIR_SHARES floored at 10 (upstream allocation floor: 10 x $0.11 = $1.10 clears the venue $1
#   minimum). NOTE: the venue minimum binds TAKER orders too — no "synthetic bypass" exists; the
#   floor is the real fix. The machine holds ZERO resting orders by design (mint entry, FAK exits),
#   so "cancel resting orders before terminal fire" is structurally satisfied.
# v0.2.0 (mint-ab1): VARIANT B — the burst brain, env-switched (VARIANT=B), same body/dashboard.
#   B de-hedge: 3s persistent burst >= BURST_USD + book confirm (burst-side bid >= BURST_CONFIRM_PX)
#   -> dump the anti-burst leg (MICRO_UNHEDGE kind, gate state BURST_UNHEDGE). Disagreement -> hold.
#   B orphan: fresh OPPOSITE burst vs the kept leg -> ORPHAN_DUMP immediately, no confirmation.
#   Cross-diaries: in B, AMSA's gate logs GATE_SHADOW (what A would have fired); in A, the burst
#   logs BURST_SHADOW (what B would have fired) -> same-tape A/B evidence from both directions.
#   test_mint.py ships in-repo (10-case self-audit, run: python3 test_mint.py).
# v7.41 = HONEST PAPER (taker side): paper taker sells (_fire_ioc: MICRO_UNHEDGE, INSURANCE_SELL,
#   TERMINAL_DUMP, TAKE_PROFIT, sweeps) now pay the residual slippage MEASURED on ATLAS's 07-03 live
#   pilot: booked avg = book-walk avg − PAPER_SLIP (default $0.01/sh), floor 0.01. The book-walk already
#   charges spread-crossing; this adds the real-world residual. PAPER_FRICTION=0 restores legacy booking.
#   KNOWN LIMIT (unmodeled, flagged not hidden): maker ENTRY fills remain optimistic — paper assumes a
#   resting bid fills whenever the tape trades at/below it; live requires queue priority (adverse
#   selection). That optimism needs live maker data to calibrate; do NOT treat paper entry fill rates as real.
# v7.40 = LIVE-EXEC V2/MetaMask upgrade (execution plumbing ONLY; strategy/gates/loggers byte-identical to v7.39):
#   py-clob-client (V1, dead vs live CLOB) -> py-clob-client-v2>=1.0.1 at all three touchpoints (connect,
#   execute_taker_sell, fetch_usdc_balance); POLY_SIG_TYPE env selects signature_type (0=EOA 1=Magic
#   2=browser-proxy 3=deposit-wallet; default 1) -> set 2 + MetaMask key + "API use only" funder = the
#   config ATLAS PROVED live on 07-03; connect() logs the PUBLIC signer EOA for key-identity checks.
#   NOTE: AMSA's only live order path is SELLS (de-hedge ejector). Live BUY entries are NOT implemented.
# v7.39 = backfill hardening + 1-day smoke test (OBSERVATION-ONLY; trading/decision path BYTE-IDENTICAL to v7.38).
#   fetch_btc_5m_markets() re-filters client-side (slug + open-epoch) + tolerates wrapped/snake_case responses +
#   prints first-page schema diagnostics; /api/data/backfill accepts {"start","end"}; dashboard "1-day test" button.
# v7.36 = REPRICING-LATENCY tracker (OBSERVATION-ONLY; decision matrix BYTE-IDENTICAL; radar must stay green).
#   The MAE forensic on real de-hedges showed mae_norm (vol-scaled adverse BTC excursion) separates
#   losers from winners at AUC ~0.78, but a stop on it barely beats riding (~+3%, noise) because by the
#   time the BTC move confirms, the PM leg has ALREADY repriced -> you sell at fair value. The ONLY place
#   an early exit is +EV is the LATENCY GAP: BTC moves, PM hasn't caught up yet. v7.36 instruments that gap:
#   naked_track tuple is now (ttr, P_kept, poly_update_ms, raw_btc_px, binance_update_ms), where the two
#   *_update_ms are CHANGE-DETECTION epoch-ms stamps (when each price last actually MOVED, not last frame
#   arrived). Post-process: at samples where binance_update_ms is fresh but poly_update_ms is stale, the
#   PM leg is lagging -> measure how long that lasts and whether an exit inside it is +EV. AsyncAuditor: dropped.
# v7.35 = two changes, one deploy:
#   (A) OBSERVATION-ONLY — pre-gate telemetry buffer (decision matrix BYTE-IDENTICAL: gate 0.5/0.6,
#       insurance -0.6/0.70, take-profit 0.82, terminal dump 10 UNCHANGED; radar must stay green):
#       1. PRE-GATE BUFFER: per-market deque of the ~60s of signal BEFORE the unhedge fires
#          [(ttr, norm_z60, cvd_z, raw_btc_px, pm_mid)], snapshotted at MICRO_UNHEDGE -> ledger
#          "pregate_track" (look-ahead-free: appended before the gate check).
#       2. raw_btc_px (Binance spot) logged in BOTH the pregate buffer AND the naked_track (closes the
#          "USD Delta" blindspot). naked_track tuple is now (ttr, P_kept, norm_z60, raw_btc_px).
#   (B) RUNTIME-BEHAVIOR change (NOT observation-only; radar does NOT cover it — watch first deploy):
#       WebSocket self-healing hardening. Binance aggTrade/depth socket got the same half-open recv-timeout
#       guard poly already had (the bare `async for` could hang forever on a silent-but-alive data stall).
#       Exponential backoff + full jitter (cap 20s) on ALL THREE streams to avoid rate-limit bans, reset
#       once data flows. Market state (_pregate / naked_track in the orchestrator) is untouched by reconnects.
# Carries forward all v7.32/v7.33 telemetry (unlimited ledger, per-unhedge gate log, umbrella_sigma_min,
# Diagnostics health engine, accelerating-pulse UI, DATA_DIR persistence + purge).
POLY_RECV_TIMEOUT_S = 10.0  # [watchdog-split] half-open PM socket detector: recv stall > this -> reconnect
# [v7.35] Binance half-open guards. aggTrade/depth is high-frequency (frames every ~100ms), so a short
# silence means a stalled-but-alive socket. @forceOrder (liquidations) is SPARSE — quiet for minutes is
# normal — so it gets a generous timeout that only trips on a genuinely dead socket (a false reconnect
# there is harmless: cheap, auto-resubscribes, no state loss; liquidations are a secondary signal).
BINANCE_RECV_TIMEOUT_S = 10.0
BINANCE_FUT_RECV_TIMEOUT_S = 90.0
WS_BACKOFF_CAP_S = 20.0     # [v7.35] reconnect backoff cap (within the 15-30s band) to avoid rate-limit bans

def _ws_backoff(attempt: int) -> float:
    # Full-jitter exponential backoff: uniform in [0, min(cap, 2^attempt)]. Decorrelates concurrent
    # reconnects and prevents a flat-retry storm from extending an exchange ban. Caller resets `attempt`
    # to 0 once data flows so a healthy long-lived connection never accrues delay.
    return random.uniform(0.0, min(WS_BACKOFF_CAP_S, float(2 ** min(attempt, 16))))
HERE = os.path.dirname(os.path.abspath(__file__))

# ============================================================ CONFIG
def envf(k, d): return float(os.environ.get(k, d))
def envi(k, d): return int(os.environ.get(k, d))
def envs(k, d): return os.environ.get(k, d)

@dataclass
class Config:
    mode: str = envs("MODE", "paper")
    data_source: str = envs("DATA_SOURCE", "sim")
    asset: str = envs("ASSET", "BTC")
    binance_symbol: str = envs("BINANCE_SYMBOL", "BTCUSDT")
    max_clip_size: int = envi("MAX_CLIP_SIZE", 5)
    min_order_usd: float = envf("MIN_ORDER_USD", 1.0)
    maker_peg_price: float = envf("MAKER_PEG_PRICE", 0.49)
    min_salvage_floor: float = envf("MIN_SALVAGE_FLOOR", 0.02)
    insurance_premium: float = envf("INSURANCE_PREMIUM", 0.95)
    prune_after_s: int = envi("PRUNE_AFTER_S", 900)
    queue_lookahead_s: int = envi("QUEUE_LOOKAHEAD_S", 1500)
    trade_start_ttr: int = envi("TRADE_START_TTR", 300)
    hedge_deadline_ttr: int = envi("HEDGE_DEADLINE_TTR", 305)  # [v7.27] never enter the window naked:
                                                               # if only one leg is filled by here,
                                                               # flatten it. Must be >= trade_start_ttr.
    terminal_hold: bool = envs("TERMINAL_HOLD", "true").lower() in ("1", "true", "yes", "on")
    # [v7.29] When true (default), a balanced straddle is HELD to settlement in the terminal phase —
    # the terminal TERMINAL_SWEEP is disabled. Two live sessions (2026-06-22) showed the sweep is
    # structurally -EV: even flow-confirmed sweeps lose because BTC reverses in the 60s AFTER the
    # sweep (+$0.75 if right / -$4.50 if wrong needs ~87% accuracy; confirmed sweeps hit ~66%).
    # Holding would have been ~-$2.25/-$2.95 vs the actual -$20.85/-$45.05. Set false to restore the
    # v7.28 flow-gated sweep. INSURANCE_SELL (naked winner) and TERMINAL_DUMP (naked loser) still fire.
    # [v7.31] Umbrella(macro OFI+depth) + Scout(instant OBI) sensors, unhedge gate, ride matrix
    umbrella_green: float = envf("UMBRELLA_GREEN", 0.5)
    scout_green: float = envf("SCOUT_GREEN", 0.6)
    scout_whipsaw: float = envf("SCOUT_WHIPSAW", -0.6)
    ejector_arm_px: float = envf("EJECTOR_ARM_PX", 0.70)
    take_profit_px: float = envf("TAKE_PROFIT_PX", 0.82)
    # ---- MINT MACHINE ----
    pair_shares: float = envf("PAIR_SHARES", 5.0)          # pairs minted per market (5 -> loser dumps clear the $1 venue min)
    ride_winners: bool = envs("RIDE_WINNERS", "1") not in ("0", "false", "no")   # winners ride to redemption; TP/insurance OFF
    salvage_ttr_s: float = envf("SALVAGE_TTR", 40.0)       # [v0.1.3] no longer gates the sale (price-only hard sale); still the late-mint cutoff
    salvage_bid_max: float = envf("SALVAGE_BID_MAX", 0.11)
    variant: str = envs("VARIANT", "A").upper()            # A = AMSA gate (this build) · B = burst gate (v0.2, detector already logging)
    salvage_mode: str = os.environ.get("SALVAGE_MODE", "static").strip().lower()   # static | ev (ev = OOS-convicted at realizable fills, see header)
    ev_margin: float = envf("EV_MARGIN", 0.08)             # ev mode / EV_SHADOW: trigger when held_bid - P_win(gap,ttr) >= margin
    burst_usd: float = envf("BURST_USD", 300000.0)         # 3s same-sign Binance flow threshold (shadow logger / variant B)
    burst_confirm_px: float = envf("BURST_CONFIRM_PX", 0.55)
    polygon_rpc: str = envs("POLYGON_RPC", "https://polygon-rpc.com")
    ctf_address: str = envs("CTF_ADDRESS", "0x4D97DCd97eC945f40cF65F87097ACe5EA0476045")     # VERIFY on polygonscan pre-live
    usdc_address: str = envs("USDC_ADDRESS", "0x2791Bca1f2de4661ED88A30C99A7a9449Aa84174")   # USDC.e — VERIFY pre-live
    paper_friction: bool = os.environ.get("PAPER_FRICTION", "1") not in ("0", "false", "no")  # [v7.41] paper taker sells pay measured residual slippage (default ON)
    paper_slip: float = envf("PAPER_SLIP", 0.01)   # [v7.41] $/share residual haircut on paper taker sells (ATLAS 07-03 pilot measurement)
    terminal_dump_ttr: int = envi("TERMINAL_DUMP_TTR", 10)
    umbrella_w_ofi: float = envf("UMBRELLA_W_OFI", 0.7)
    umbrella_w_depth: float = envf("UMBRELLA_W_DEPTH", 0.3)
    umbrella_ofi_window_s: int = envi("UMBRELLA_OFI_WINDOW_S", 60)
    umbrella_hist_s: int = envi("UMBRELLA_HIST_S", 300)
    umbrella_depth_smooth_s: int = envi("UMBRELLA_DEPTH_SMOOTH_S", 20)
    # [v7.31] Settlement: Polymarket authoritative; Binance spot frozen@TTR=0 is the >30s guillotine fallback
    oracle_source: str = envs("ORACLE_SOURCE", "polymarket")
    oracle_timeout_s: int = envi("ORACLE_TIMEOUT_S", 30)
    drift_ignore_ms: float = envf("DRIFT_IGNORE_MS", 250)
    drift_fault_ms: float = envf("DRIFT_FAULT_MS", 1000)
    ws_stale_live_s: float = envf("WS_STALE_LIVE_S", 0.5) 
    ws_stale_pre_s: float = envf("WS_STALE_PRE_S", 15)
    diag_period_s: float = envf("DIAG_PERIOD_S", 12)
    # [systemic-health] OBSERVATION-ONLY diagnostic thresholds — used by the health engine to raise
    # alerts; they do NOT gate trading. window_step_s is the 5-min grid (also used for boundary residual).
    window_step_s: int = envi("WINDOW_STEP_S", 300)
    poly_stale_alert_s: float = envf("POLY_STALE_ALERT_S", 5.0)   # PM feed considered stale beyond this
    ws_fresh_s: float = envf("WS_FRESH_S", 1.0)                   # a feed counts as "fresh" under this age
    purge_leak_threshold: int = envi("PURGE_LEAK_THRESHOLD", 8)   # resident settled/aborted above this = suspect leak
    sim_markets: int = envi("SIM_MARKETS", 5)
    sim_speed: float = envf("SIM_SPEED", 60.0)
    port: int = envi("PORT", 8080)
    # [v7.32 DATA VOLUME] server-side persistence of telemetry/trades snapshots to a Railway volume.
    # ALL of this is OFF unless DATA_DIR is set (default '' = current in-memory-only behavior, no disk writes).
    # On Railway: mount a volume and set DATA_DIR=/data to enable hourly snapshots + the dashboard Purge button.
    data_dir: str = os.environ.get("DATA_DIR", "").strip()
    collect_features: bool = os.environ.get("COLLECT_FEATURES", "0") not in ("0","false","no","")  # [v0.1.4] feature/grid CSV collection — OFF by default (scaparici owns historical collection). Trades+telemetry snapshots always on.
    admin_token: str = os.environ.get("ADMIN_TOKEN", "").strip()   # [v0.1.2] gates the dashboard live toggle
    data_snapshot_s: int = envi("DATA_SNAPSHOT_S", 3600)   # autosave cadence (default hourly)
    purge_keep: int = envi("PURGE_KEEP", 3)                 # files kept per type when purging (most-recent N)
    naked_track_max: int = envi("NAKED_TRACK_MAX", 400)     # [v7.33] hard cap on per-leg tick-trajectory samples
    pregate_buffer_max: int = envi("PREGATE_BUFFER_MAX", 240) # [logger] ~4 min pre-gate window (was 60; set 300 for 5 min). deque is ~1 sample/s so maxlen==seconds.

CFG = Config()
# [v0.1.3-B UPSTREAM ALLOCATION FLOOR] never enter with <10 shares: the literal $0.11 salvage line
# must clear the venue $1 order minimum (10 x 0.11 = $1.10). Floors the env, loudly.
if CFG.pair_shares < 10:
    print(f"[alloc-floor] PAIR_SHARES {CFG.pair_shares} -> 10 (salvage placeability floor)", flush=True)
    CFG.pair_shares = 10
# [v0.1.2] a mode chosen via the dashboard toggle survives restarts (requires the DATA_DIR volume):
try:
    _mf = os.path.join(CFG.data_dir, "mode_override.txt") if CFG.data_dir else ""
    if _mf and os.path.exists(_mf):
        _mv = open(_mf).read().strip().lower()
        if _mv in ("paper", "live") and _mv != CFG.mode:
            print(f"[mode] override file applies: {CFG.mode} -> {_mv}", flush=True)
            CFG.mode = _mv
except Exception:
    pass
GAMMA="https://gamma-api.polymarket.com"; CLOB="https://clob.polymarket.com"; BINANCE="https://api.binance.com"

# ============================================================ ENUMS
class Regime(Enum):
    SCOUTING="SCOUTING"; ACTIVE="ACTIVE"; SETTLED="SETTLED"
class Side(Enum):
    YES="YES"; NO="NO"

def regime_for(ttr: float) -> Regime:
    if ttr <= 0: return Regime.SETTLED
    if ttr <= CFG.trade_start_ttr: return Regime.ACTIVE
    return Regime.SCOUTING

# ============================================================ SHARED STATE
LOCK = threading.RLock()
START_TS = time.time()
GLOBAL: Dict[str, Any] = {
    "version": VERSION, "mode": CFG.mode, "data_source": CFG.data_source, "variant": CFG.variant,
    "uptime_s": 0, "last_diag_s": 0, "diag_stage": "boot", "diag_ok": True,
    "clock_drift_ms": 0.0, "ws_age_s": 0.0, "reset_count": 0,
    "cash": 5000.0, "realized_pnl": 0.0, "pending_pnl": 0.0,
    "wins": 0, "losses": 0, "flat": 0,
    "markets": {}, "last_trades": [], "settled_ledger": [],
    "btc": 0.0, "cvd": 0.0, "obi": 0.0, "wallet_usdc": None, "wallet_addr": None, "wallet_pol": None, "wallet_sig": None,
    "poly_event_base": "https://polymarket.com/event/",
    "queue_lookahead_s": CFG.queue_lookahead_s,
}
_DIAG_REAL = START_TS
TRADELOG: List[Dict[str, Any]] = []

def push_trade(d: Dict[str, Any]):
    with LOCK:
        d["t"] = time.strftime("%H:%M:%S")
        GLOBAL["last_trades"].insert(0, d); GLOBAL["last_trades"] = GLOBAL["last_trades"][:15]
        TRADELOG.append(dict(d, epoch=time.time()))
        if len(TRADELOG) > 5000: del TRADELOG[:len(TRADELOG) - 5000]
    log.info("TRADE %s", {k: d[k] for k in d if k != "t"})

# ============================================================ DECISION ENGINE
class DecisionEngine:
    def __init__(self):
        self.cvd = deque()
        self.flow_1s = 0.0
        self.last_ts = 0.0
        self.ofi_ema = 0.0
        # [v7.31] GLOBAL umbrella sensor — rolls on the continuous Binance timeline from boot,
        # NOT tied to any 5-min contract. New markets read the already-warm global state.
        self._u_flow = deque()      # (ts, signed_flow) trailing OFI window
        self._u_hist = deque()      # (ts, OFI60) ~1/s snapshots over umbrella_hist_s, for z-scoring
        self._u_depth_ema = 0.0     # smoothed top-5 depth tilt
        self._u_depth_hist = deque()# (ts, depth_ema) ~1/s snapshots, for z-scoring
        self._u_snap_ts = 0.0
        
    def update_cvd(self, ts: float, cvd_value: float, trade_flow: float):
        self.cvd.append((ts, cvd_value))
        cut = ts - 300
        while self.cvd and self.cvd[0][0] < cut: 
            self.cvd.popleft()
            
        if ts - self.last_ts >= 1.0:
            self.ofi_ema = (self.flow_1s * 0.2) + (self.ofi_ema * 0.8)
            self.flow_1s = trade_flow
            self.last_ts = ts
        else:
            self.flow_1s += trade_flow

    def update_umbrella_flow(self, ts: float, flow: float):
        # called on every Binance aggTrade — continuous, market-agnostic
        self._u_flow.append((ts, flow))
        cut = ts - CFG.umbrella_ofi_window_s
        while self._u_flow and self._u_flow[0][0] < cut: self._u_flow.popleft()
        if ts - self._u_snap_ts >= 1.0:
            ofi60 = sum(f for _, f in self._u_flow)
            self._u_hist.append((ts, ofi60))
            self._u_depth_hist.append((ts, self._u_depth_ema))
            hcut = ts - CFG.umbrella_hist_s
            while self._u_hist and self._u_hist[0][0] < hcut: self._u_hist.popleft()
            while self._u_depth_hist and self._u_depth_hist[0][0] < hcut: self._u_depth_hist.popleft()
            self._u_snap_ts = ts

    def update_umbrella_depth(self, bid5: float, ask5: float):
        # called on every Binance depth update — smoothed standing-book tilt (~depth_smooth_s)
        tot = bid5 + ask5
        tilt = (bid5 - ask5) / tot if tot > 0 else 0.0
        a = 2.0 / (CFG.umbrella_depth_smooth_s + 1.0)
        self._u_depth_ema = a * tilt + (1 - a) * self._u_depth_ema

    @staticmethod
    def _z(val: float, hist) -> float:
        if len(hist) < 10: return 0.0      # boot warm-up only (first ~10s of process uptime)
        xs = [v for _, v in hist]
        sd = statistics.pstdev(xs)
        return 0.0 if sd == 0 else (val - statistics.fmean(xs)) / sd

    def umbrella_score(self) -> float:
        # composite macro z (YES-up positive): w_ofi*Z(OFI60) + w_depth*Z(depth_tilt). 0.0 until warm.
        if len(self._u_hist) < 10: return 0.0
        ofi60 = sum(f for _, f in self._u_flow)
        z_ofi = self._z(ofi60, self._u_hist)
        z_depth = self._z(self._u_depth_ema, self._u_depth_hist)
        return CFG.umbrella_w_ofi * z_ofi + CFG.umbrella_w_depth * z_depth

    def umbrella_ofi_sigma(self) -> float:
        # [telemetry] OBSERVATION-ONLY: the population stdev of the OFI60 history — i.e. the exact
        # denominator inside _z that the umbrella score divides by. Surfaced so we can log how small
        # sigma gets in flat tape (the "false plateau" / denominator-collapse regime). This does NOT
        # feed the score or any gate; it is read purely for the settled-ledger sigma average.
        if len(self._u_hist) < 10: return 0.0
        return statistics.pstdev([v for _, v in self._u_hist])

    def get_z_scores(self) -> Tuple[float, float]:
        if len(self.cvd) < 5: return 0.0, 0.0
        now = self.cvd[-1][0]
        
        vals_300 = [v for _, v in self.cvd]
        sd_300 = statistics.pstdev(vals_300)
        z_300 = 0.0 if sd_300 == 0 else (vals_300[-1] - statistics.fmean(vals_300)) / sd_300
        
        vals_60 = [v for t, v in self.cvd if now - t <= 60]
        if len(vals_60) < 2: 
            z_60 = 0.0
        else:
            sd_60 = statistics.pstdev(vals_60)
            z_60 = 0.0 if sd_60 == 0 else (vals_60[-1] - statistics.fmean(vals_60)) / sd_60
            
        return z_300, z_60

# ============================================================ MARKET MODEL
@dataclass
class Market:
    mid: str; yes_token: str; no_token: str; resolution_ts: float
    yes_filled: int = 0; no_filled: int = 0; yes_px: float = 0.0; no_px: float = 0.0
    status: str = "FISHING"; locked_ts: float = 0.0
    condition_id: str = ""      # [mint] CTF condition — required for split/redeem
    yes_rung: float = 0.0; no_rung: float = 0.0
    _start_price: float = 0.0
    _close_mark: float = 0.0   # [v7.31] Binance spot frozen at TTR=0 (guillotine reference)
    spent_usd: float = 0.0
    salvage: float = 0.0; winner_side: Optional[Side] = None
    sale_dots: List[Dict[str, Any]] = field(default_factory=list)
    spark: List[Dict[str, float]] = field(default_factory=list)
    entries: List[Dict[str, Any]] = field(default_factory=list)
    exits: List[Dict[str, Any]] = field(default_factory=list)
    outcome: Optional[Side] = None; pnl: Optional[float] = None; audit: str = "open"
    gate: Dict[str, Any] = field(default_factory=dict)
    sustain_s: float = 0.0          # [conviction-meter] seconds both sensors have held alignment
    _sustain_since: float = 0.0     # [conviction-meter] internal: tick when alignment began (0 = not aligned)
    # [telemetry-ledger] OBSERVATION-ONLY lifecycle metrics, captured live, written into settled_ledger
    # at resolution to calibrate future defenses. NONE of these feed any gate, exit, or threshold.
    lowest_held_px: Optional[float] = None  # lowest bid the kept leg touched while naked (UNBALANCED) = max pain floor
    umbrella_at_unhedge: Optional[float] = None  # macro umbrella score snapshotted at the unhedge fire instant
    terminal_pin_distance: Optional[float] = None  # signed $ distance close_mark - start_price at TTR=0 (>0 = above strike)
    # [v7.32] gate inputs frozen at the MICRO_UNHEDGE fire instant (observation-only; feed nothing):
    norm_z60_at_unhedge: Optional[float] = None   # Umbrella (60s macro), leader-normalized, at unhedge
    norm_obi_at_unhedge: Optional[float] = None   # Scout (instantaneous OBI), leader-normalized, at unhedge
    # [v7.33] per-tick naked-leg trajectory for the velocity-deficit backtest.
    # [v7.36] tuple is now (ttr, kept_bid, poly_update_ms, raw_btc_px, binance_update_ms) — carries the
    # change-detection epoch-ms of BOTH feeds so the BTC-excursion -> PM-reprice latency is recoverable.
    # Sampled ~1/s while UNBALANCED, hard-capped (CFG.naked_track_max), serialized into the ledger row at
    # settlement, then GC'd with the market on prune. OBSERVATION-ONLY — nothing reads it for a decision.
    _naked_track: List[Tuple[float, float, float, float, float]] = field(default_factory=list)
    _naked_last_s: int = -1                        # last integer-second sampled (1 Hz throttle)
    # [v7.34] PRE-GATE buffer: rolling ~60s of signal BEFORE the unhedge, to TEST the pre-gate instability
    # hypothesis with look-ahead-free data. deque(maxlen) auto-evicts so it always holds the last N seconds;
    # appended ~1/s every tick a market is HEDGED (pre-gate), snapshotted into the ledger at MICRO_UNHEDGE.
    # Tuple: (ttr, norm_z60, cvd_z, raw_btc_px, pm_mid). OBSERVATION-ONLY.
    _pregate: "deque" = field(default_factory=lambda: deque(maxlen=CFG.pregate_buffer_max))
    _pregate_last_s: int = -1
    pregate_track: Optional[list] = None           # frozen snapshot of _pregate at the unhedge instant
    ttr_at_unhedge: Optional[float] = None         # seconds-to-resolution at the unhedge fire instant
    _usigma_min: Optional[float] = None   # [v7.32] internal: LOWEST instantaneous OFI sigma seen over the block.
                                          # Replaces the old sum/n average: the Z-denominator collapse is a
                                          # transient (the average smoothed it away), so we track the floor.
    
    def ttr(self, now): return self.resolution_ts - now
    def hedged(self): return self.yes_filled > 0 and self.no_filled > 0

# ============================================================ EXECUTION
class PaperExecution:
    name = "PAPER"
    def post_bid(self, m, side, price): pass
    def on_sell_trade(self, m, side, trade_px, want_px): return float(CFG.max_clip_size) if trade_px <= want_px else 0.0
    async def execute_taker_sell(self, token_id: str, qty: float, floor_price: float, is_market: bool = False) -> tuple[bool, float, float]: return False, 0.0, 0.0

class LiveExecution(PaperExecution):
    name = "LIVE"
    def __init__(self): super().__init__(); self.client = None

    def connect(self, fatal: bool = True) -> bool:
        try:
            from py_clob_client_v2 import ClobClient   # [v7.40] V1 SDK is dead vs the live CLOB -> V2
            _sig = int(os.environ.get("POLY_SIG_TYPE", "1"))   # 0=EOA · 1=email/Magic · 2=browser-proxy (the ATLAS-proven MetaMask config) · 3=deposit-wallet
            try:   # [diag] PUBLIC signer address from the configured key (never the key) — key-identity from logs alone
                from eth_account import Account as _Acct
                log.info("[exec] signer EOA (from POLY_PRIVATE_KEY) = %s  sig_type=%s  funder=%s…",
                         _Acct.from_key(os.environ["POLY_PRIVATE_KEY"]).address, _sig, os.environ.get("POLY_FUNDER", "?")[:12])
            except Exception:
                pass
            self.client = ClobClient(host=CLOB, chain_id=137, key=os.environ["POLY_PRIVATE_KEY"], signature_type=_sig, funder=os.environ["POLY_FUNDER"])
            self.client.set_api_creds(self.client.create_or_derive_api_key())   # [v7.40] V2 rename of create_or_derive_api_creds
            log.info("[exec] Live CLOB v2 client authenticated. sig_type=%s funder=%s…", _sig, os.environ["POLY_FUNDER"][:10])
            return True
        except Exception as e:
            # [v0.1.2] fatal only at BOOT (fail fast). The dashboard toggle passes fatal=False so a
            # failed live-auth attempt reports an error instead of killing the running bot.
            log.error(f"[exec] Failed to authenticate Live Client. {e}")
            if fatal: sys.exit(1)
            return False

    async def execute_taker_sell(self, token_id: str, qty: float, floor_price: float, is_market: bool = False) -> tuple[bool, float, float]:
        if not self.client: return False, 0.0, 0.0
        from py_clob_client_v2 import OrderArgs, OrderType, Side as ClobSide   # [v7.40] V2
        # [v7.31] is_market -> cross the spread: a marketable FAK limit @0.01 takes every resting bid and
        # kills any remainder (no resting order, no sub-cent bounce). 0.34.6 has FAK, not IOC.
        px = 0.01 if is_market else floor_price
        order_args = OrderArgs(price=px, size=qty, side=ClobSide.SELL, token_id=token_id)   # [v7.40] V2 enum side
        try:
            # [v7.40] V2: one call = build + EIP-712 sign + post (V1's create_order/post_order pair is gone)
            resp = await asyncio.to_thread(self.client.create_and_post_order, order_args, order_type=OrderType.FAK)
            if resp and resp.get("success"):
                # [FIX v7.26.1] Report the REAL matched size so the ledger books the actual fill, not a
                # local book estimate. NOTE: confirm the exact field name for your py-clob-client
                # version — falls back to the requested qty (logged) if absent.
                filled = None
                for k in ("sizeMatched", "size_matched", "matchedAmount", "makingAmount"):
                    if resp.get(k) is not None:
                        try: filled = float(resp.get(k)); break
                        except (TypeError, ValueError): pass
                if filled is None:
                    log.warning("[CLOB] fill size not in response keys=%s; assuming full %ssh", list(resp.keys()), qty)
                    filled = float(qty)
                filled = max(0.0, min(filled, float(qty)))
                if filled <= 0:
                    log.warning("[CLOB] IOC matched 0 shares: %s", resp); return False, 0.0, 0.0
                actual_px = float(resp.get("originalPrice", floor_price))
                log.info(f"[CLOB] Taker Sell: {filled}/{qty}sh @ ${actual_px}")
                return True, actual_px, filled
            else:
                log.warning(f"[CLOB] IOC Rejected/Slipped: {resp}"); return False, 0.0, 0.0
        except Exception as e:
            log.error(f"[CLOB] Execution Error: {e}"); return False, 0.0, 0.0

def _as_list(v):
    if v is None: return []
    if isinstance(v, list): return v
    if isinstance(v, str):
        try: return json.loads(v)
        except Exception: return []
    return []

async def http_json(url, timeout=8):
    import urllib.request
    loop = asyncio.get_event_loop()
    def _g():
        req = urllib.request.Request(url, headers={"User-Agent": f"amsa/{VERSION.split('-')[1]}", "Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as r: return json.loads(r.read().decode())
    try: return await loop.run_in_executor(None, _g)
    except Exception as e: log.warning("http fail %s: %s", url.split('?')[0], e); return None

class PWin:
    """[v0.1.3-B] P_win(gap_bps, ttr) — 6-month empirical matrix (52,590 windows, 1s data).
    p[ttr_bucket][gap_bin]: ttr buckets 10s (0..29 = 0-9s..290-299s), gap bins 1bp clipped +/-30bp.
    UP-leg probability; DOWN leg = 1 - P. Missing file => disabled (telemetry shows pwin=None)."""
    def __init__(self):
        self.p = None
        try:
            import os as _os
            path = _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "pwin_matrix.json")
            self.p = json.load(open(path))["p"]
            log.info("[pwin] matrix loaded (%d ttr buckets)", len(self.p))
        except Exception as e:
            log.warning("[pwin] matrix unavailable (%s) — EV telemetry disabled", e)
    def up(self, gap_bps: float, ttr: float):
        if self.p is None: return None
        tb = max(0, min(29, int(ttr) // 10)); b = max(-30, min(30, int(round(gap_bps)))) + 30
        v = self.p[tb][b]
        if v is None:
            for d in range(1, 31):
                for bb in (b - d, b + d):
                    if 0 <= bb < 61 and self.p[tb][bb] is not None: return self.p[tb][bb]
            return 0.5
        return v

PWIN = PWin()

ORCH = None   # [v0.1.2] the running orchestrator; set at boot (real + sim). Needed by the mode toggle.

def try_set_mode(target: str, token: str):
    """[v0.1.2 LIVE TOGGLE] Every rule in one testable place. Returns (http_status, payload).
    Rules: ADMIN_TOKEN must be configured AND match; flip only while FLAT (no open inventory —
    a live position paper-sold or a paper position live-redeemed would corrupt the ledger);
    paper->live verifies CLOB auth + MintEngine + USDC approval BEFORE switching; the flip is
    persisted to DATA_DIR (if set) so a Railway restart keeps the chosen mode."""
    if not CFG.admin_token:
        return 403, {"error": "ADMIN_TOKEN not configured on the service; toggle disabled"}
    if not token or token != CFG.admin_token:
        return 403, {"error": "bad admin token"}
    target = (target or "").strip().lower()
    if target not in ("paper", "live"):
        return 400, {"error": "mode must be 'paper' or 'live'"}
    if target == CFG.mode:
        return 200, {"ok": True, "mode": CFG.mode, "note": "already there"}
    o = ORCH
    if o is None:
        return 503, {"error": "orchestrator not up yet"}
    open_inv = [m.mid for m in o.markets.values()
                if m.status in ("HEDGED", "UNBALANCED") and (m.yes_filled > 0 or m.no_filled > 0)]
    if open_inv:
        return 409, {"error": "open inventory — retry when flat (worst case one 5-min window)",
                     "markets": open_inv}
    if target == "live":
        exe2 = LiveExecution()
        if not exe2.connect(fatal=False):
            return 502, {"error": "live CLOB auth failed (check POLY_PRIVATE_KEY / POLY_FUNDER / POLY_SIG_TYPE)"}
        if not MINT.connect():
            return 502, {"error": "MintEngine connect failed (check POLYGON_RPC / CTF_ADDRESS / USDC_ADDRESS + polygonscan verify)"}
        if not MINT.ensure_approval():
            return 502, {"error": "USDC approval to CTF failed (needs POL for gas?)"}
        o.exe = exe2
        CFG.mode = "live"
    else:
        o.exe = PaperExecution()
        CFG.mode = "paper"
    if CFG.data_dir:
        try:
            with open(os.path.join(CFG.data_dir, "mode_override.txt"), "w") as f:
                f.write(CFG.mode)
        except Exception as e:
            log.warning("[mode] could not persist override: %s", e)
    with LOCK:
        GLOBAL["mode"] = CFG.mode
    log.warning("=== MODE SWITCH via dashboard: now %s ===", CFG.mode.upper())
    return 200, {"ok": True, "mode": CFG.mode}


class MintEngine:
    """[mint v0.1] On-chain CTF operations: split ($1 -> YES+NO), merge (reverse), redeem (settlement).
    LIVE-READY CONTRACT: real code, lazy web3 import (paper mode never touches it). Everything is
    env-overridable; ADDRESSES MUST BE VERIFIED on polygonscan before the first live run — and the
    first live action must be the $1 field test: split -> merge -> split -> hold -> redeem.
    Account model: DIRECT EOA (POLY_SIG_TYPE=0 on a fresh account) so minted tokens, CLOB balances
    and redemption rights all live at one address."""
    ERC20_ABI = json.loads('[{"name":"approve","type":"function","inputs":[{"name":"spender","type":"address"},{"name":"amount","type":"uint256"}],"outputs":[{"type":"bool"}]},{"name":"balanceOf","type":"function","stateMutability":"view","inputs":[{"name":"a","type":"address"}],"outputs":[{"type":"uint256"}]},{"name":"allowance","type":"function","stateMutability":"view","inputs":[{"name":"o","type":"address"},{"name":"s","type":"address"}],"outputs":[{"type":"uint256"}]}]')
    CTF_ABI = json.loads('[{"name":"splitPosition","type":"function","inputs":[{"name":"collateralToken","type":"address"},{"name":"parentCollectionId","type":"bytes32"},{"name":"conditionId","type":"bytes32"},{"name":"partition","type":"uint256[]"},{"name":"amount","type":"uint256"}],"outputs":[]},{"name":"mergePositions","type":"function","inputs":[{"name":"collateralToken","type":"address"},{"name":"parentCollectionId","type":"bytes32"},{"name":"conditionId","type":"bytes32"},{"name":"partition","type":"uint256[]"},{"name":"amount","type":"uint256"}],"outputs":[]},{"name":"redeemPositions","type":"function","inputs":[{"name":"collateralToken","type":"address"},{"name":"parentCollectionId","type":"bytes32"},{"name":"conditionId","type":"bytes32"},{"name":"indexSets","type":"uint256[]"}],"outputs":[]}]')
    ZERO32 = "0x" + "00" * 32

    def __init__(self):
        self.w3 = None; self.acct = None; self.ctf = None; self.usdc = None
        self.gas_spent = 0.0

    def connect(self) -> bool:
        try:
            from web3 import Web3
            key = os.environ.get("POLY_PRIVATE_KEY")
            if not key:
                log.error("[mint] POLY_PRIVATE_KEY missing — live mint unavailable"); return False
            self.w3 = Web3(Web3.HTTPProvider(CFG.polygon_rpc, request_kwargs={"timeout": 15}))
            self.acct = self.w3.eth.account.from_key(key)
            self.ctf = self.w3.eth.contract(address=Web3.to_checksum_address(CFG.ctf_address), abi=self.CTF_ABI)
            self.usdc = self.w3.eth.contract(address=Web3.to_checksum_address(CFG.usdc_address), abi=self.ERC20_ABI)
            bal = self.usdc.functions.balanceOf(self.acct.address).call() / 1e6
            log.info("[mint] connected rpc=%s signer=%s USDC.e=%.2f (VERIFY addresses on polygonscan pre-live)",
                     CFG.polygon_rpc, self.acct.address, bal)
            return True
        except Exception as e:
            log.error("[mint] connect failed: %s", e); return False

    def _send(self, fn, tag) -> bool:
        try:
            tx = fn.build_transaction({
                "from": self.acct.address,
                "nonce": self.w3.eth.get_transaction_count(self.acct.address),
                "gas": 350_000,
                "maxFeePerGas": self.w3.to_wei(200, "gwei"),
                "maxPriorityFeePerGas": self.w3.to_wei(35, "gwei"),
                "chainId": 137,
            })
            signed = self.acct.sign_transaction(tx)
            h = self.w3.eth.send_raw_transaction(signed.raw_transaction if hasattr(signed, "raw_transaction") else signed.rawTransaction)
            rcpt = self.w3.eth.wait_for_transaction_receipt(h, timeout=60)
            gas_matic = rcpt.gasUsed * (rcpt.get("effectiveGasPrice", 0) or 0) / 1e18
            self.gas_spent += gas_matic
            ok = rcpt.status == 1
            log.info("[mint] %s tx=%s status=%s gas=%.6f MATIC", tag, h.hex()[:14], "OK" if ok else "REVERTED", gas_matic)
            return ok
        except Exception as e:
            log.error("[mint] %s failed: %s", tag, e); return False

    def ensure_approval(self) -> bool:
        try:
            allow = self.usdc.functions.allowance(self.acct.address, self.ctf.address).call()
            if allow >= 10**12: return True
            log.info("[mint] approving USDC.e -> CTF (one-time)")
            return self._send(self.usdc.functions.approve(self.ctf.address, 2**256 - 1), "approve")
        except Exception as e:
            log.error("[mint] approval check failed: %s", e); return False

    def split(self, condition_id: str, pairs: float) -> bool:
        if not (self.w3 and condition_id): return False
        if not self.ensure_approval(): return False
        amt = int(round(pairs * 1e6))
        return self._send(self.ctf.functions.splitPosition(
            self.usdc.address, self.ZERO32, condition_id, [1, 2], amt), f"split {pairs}x {condition_id[:10]}")

    def merge(self, condition_id: str, pairs: float) -> bool:
        if not (self.w3 and condition_id): return False
        amt = int(round(pairs * 1e6))
        return self._send(self.ctf.functions.mergePositions(
            self.usdc.address, self.ZERO32, condition_id, [1, 2], amt), f"merge {pairs}x")

    def redeem(self, condition_id: str) -> bool:
        if not (self.w3 and condition_id): return False
        return self._send(self.ctf.functions.redeemPositions(
            self.usdc.address, self.ZERO32, condition_id, [1, 2]), f"redeem {condition_id[:10]}")

MINT = MintEngine()


class LiveFeed:
    BINANCE_WS = "wss://stream.binance.com:9443/stream"
    BINANCE_FWS = "wss://fstream.binance.com/stream"   # [v7.30] futures @forceOrder feed
    POLY_WS = "wss://ws-subscriptions-clob.polymarket.com/ws/market"
    
    def __init__(self):
        # [mint/shadow] burst-tracker state
        self._b_sec = 0; self._b_cur = 0.0; self._b_sign = 0; self._b_sum = 0.0; self._b_len = 0
        self.burst_usd_signed = 0.0
        self.price = 0.0; self.cvd = 0.0; self.obi = 0.0
        self.ask_depth_5 = 0.0; self.bid_depth_5 = 0.0
        self.books: Dict[str, Dict[str, list]] = {}
        self.trades: "asyncio.Queue" = asyncio.Queue()
        self.ws_binance_last = 0.0; self.ws_poly_last = 0.0
        self._sub: set = set()
        # [v7.30] liquidation state (Binance @forceOrder, futures venue) + live polymarket mid
        self.liq_buy = 0.0; self.liq_sell = 0.0; self.liquidations = 0.0
        self._liq_events = deque()
        self.poly_mid: Dict[str, float] = {}
        # [v7.36] REPRICING-LATENCY tracking. We stamp the wall-clock epoch (ms) at which a price last
        # *CHANGED* (not last arrived — frames arrive ~100ms regardless of movement, which would make the
        # stamp meaningless). The naked_track then logs both stamps per sample so the BTC-excursion ->
        # PM-reprice lag is recoverable. price_update_ms = Binance spot; poly_update_ms[tid] = per-token
        # best-price last-change. _last_* hold the value we compare against to detect a real change.
        self.price_update_ms: float = 0.0
        self._last_price_val: float = 0.0
        self.poly_update_ms: Dict[str, float] = {}
        self._last_poly_px: Dict[str, float] = {}

    async def clock_offsets(self, k):
        offs = []
        for _ in range(k):
            t0 = time.time() * 1000; d = await http_json(f"{BINANCE}/api/v3/time", 5)
            if d and "serverTime" in d: offs.append(d["serverTime"] - (t0 + time.time() * 1000) / 2)
        return offs

    def ws_age(self) -> float:
        last = max(self.ws_binance_last, self.ws_poly_last)
        return (time.time() - last) if last else 999.0

    def poly_ws_age(self) -> float:
        # [watchdog-split] PM-only staleness. The combined ws_age() above is pinned near 0 by
        # Binance's continuous ticks, which MASKS a dead Polymarket socket (the 3.5h silent-stall
        # incident: pbook=0, tape frozen, yet ws_age read ~0.02). This reads the PM feed alone so a
        # half-open PM socket is actually visible in the heartbeat and telemetry.
        return (time.time() - self.ws_poly_last) if self.ws_poly_last else 999.0

    def book_levels(self, token_id):
        b = self.books.get(token_id)
        return (b["bids"], b["asks"]) if b else ([], [])
        
    async def discover(self) -> List[dict]:
        prefix = envs("SLUG_PREFIX", "btc-updown-5m")
        step = envi("WINDOW_STEP_S", 300)
        horizon = envi("DISCOVER_WINDOWS", 12)
        now = time.time(); base = int(now - (now % step))
        out, seen = [], set()
        for i in range(0, horizon + 1):
            ts = base + i * step
            slug = f"{prefix}-{ts}"
            for url in (f"{GAMMA}/events?slug={slug}", f"{GAMMA}/events/slug/{slug}", f"{GAMMA}/markets/slug/{slug}", f"{GAMMA}/markets?slug={slug}"):
                d = await http_json(url, 8)
                if not d: continue
                items = d if isinstance(d, list) else [d]
                mkts = []
                for it in items:
                    if isinstance(it, dict) and it.get("markets"): mkts.extend(it["markets"])
                    elif isinstance(it, dict) and it.get("clobTokenIds"): mkts.append(it)
                for m in mkts:
                    cid = m.get("conditionId") or slug
                    if cid in seen: continue
                    toks = m.get("clobTokenIds")
                    try: toks = json.loads(toks) if isinstance(toks, str) else toks
                    except Exception: toks = None
                    if not toks or len(toks) < 2: continue
                    outs = m.get("outcomes")
                    try: outs = json.loads(outs) if isinstance(outs, str) else outs
                    except Exception: outs = ["Up", "Down"]
                    yes_idx = 0 if str((outs or ["Up"])[0]).lower() in ("up", "yes") else 1
                    seen.add(cid)
                    out.append({"mid": slug, "yes_token": str(toks[yes_idx]), "no_token": str(toks[1 - yes_idx]),
                                "resolution_ts": float(ts + step), "condition_id": str(cid)})
        return out

    def _stamp_btc(self):
        # [v7.36] record the epoch-ms ONLY when the spot price actually moved (change-detection, not
        # frame-arrival). Called from both the aggTrade and depth-mid branches below.
        if self.price != self._last_price_val:
            self.price_update_ms = time.time() * 1000.0
            self._last_price_val = self.price

    def apply_binance(self, msg, engine: "DecisionEngine"):
        strm = msg.get("stream", ""); d = msg.get("data", {})
        if "aggTrade" in strm:
            qty = float(d["q"]); price = float(d["p"])
            flow = -qty if d.get("m") else qty
            self.cvd += flow; self.price = price
            # [mint/shadow] 3s same-sign persistent-burst tracker in USD notional (variant B's trigger,
            # log-only in variant A). Per-second buckets; a run of >=3 same-sign seconds exposes its sum.
            _sec = int(time.time()); _usd = flow * price
            if _sec != self._b_sec:
                if self._b_cur != 0.0:
                    sg = 1 if self._b_cur > 0 else -1
                    if sg == self._b_sign: self._b_sum += self._b_cur; self._b_len += 1
                    else: self._b_sign, self._b_sum, self._b_len = sg, self._b_cur, 1
                else:
                    self._b_sign, self._b_sum, self._b_len = 0, 0.0, 0
                self.burst_usd_signed = self._b_sum if self._b_len >= 3 else 0.0
                self._b_sec, self._b_cur = _sec, 0.0
            self._b_cur += _usd
            if getattr(self, "_grid", None): self._grid.on_trade(flow)   # [grid] per-second vol/trade accumulation (obs-only)
            self._stamp_btc()
            engine.update_cvd(time.time(), self.cvd, flow)
            engine.update_umbrella_flow(time.time(), flow)
        elif "depth" in strm:
            bids = [(float(p), float(q)) for p, q in d.get("bids", [])]
            asks = [(float(p), float(q)) for p, q in d.get("asks", [])]
            if bids and asks: 
                self.price = (bids[0][0] + asks[0][0]) / 2
                self._stamp_btc()
                bv = sum(q for _, q in bids[:5]); av = sum(q for _, q in asks[:5])
                tot = bv + av
                self.obi = (bv - av) / tot if tot > 0 else 0.0
                self.bid_depth_5 = sum(q for p, q in bids if self.price - p <= 5.0)
                self.ask_depth_5 = sum(q for p, q in asks if p - self.price <= 5.0)
                engine.update_umbrella_depth(self.bid_depth_5, self.ask_depth_5)

    async def binance_stream(self, engine: "DecisionEngine"):
        import websockets
        url = f"{self.BINANCE_WS}?streams={CFG.binance_symbol.lower()}@aggTrade/{CFG.binance_symbol.lower()}@depth20@100ms"
        attempt = 0
        while True:
            try:
                async with websockets.connect(url, ping_interval=15, close_timeout=5) as ws:
                    log.info("[binance] connected %s", CFG.binance_symbol)
                    got = False
                    # [v7.35] guard every recv with a timeout: a bare `async for` blocks forever on a
                    # silent-but-alive socket (ping/pong stays healthy while DATA frames stop). That is the
                    # half-open data-stall; the timeout raises -> we drop and reconnect.
                    while True:
                        raw = await asyncio.wait_for(ws.recv(), timeout=BINANCE_RECV_TIMEOUT_S)
                        if not got:
                            got = True; attempt = 0          # healthy connection -> reset backoff
                        self.ws_binance_last = time.time()
                        self.apply_binance(json.loads(raw), engine)
            except asyncio.TimeoutError:
                attempt += 1; d = _ws_backoff(attempt)
                log.warning("[binance] recv stalled >%ss (half-open) -> reconnect in %.1fs", BINANCE_RECV_TIMEOUT_S, d)
                await asyncio.sleep(d)
            except Exception as e:
                attempt += 1; d = _ws_backoff(attempt)
                log.warning("[binance] ws error: %s -> reconnect in %.1fs", e, d)
                await asyncio.sleep(d)

    def apply_force_order(self, msg):
        # [v7.30] Binance USDT-M @forceOrder (liquidation). SELL = long force-closed (sell pressure,
        # negative); BUY = short force-closed (buy pressure, positive). We accumulate signed notional
        # over a short rolling window so the telemetry sees a concurrent "spike".
        o = (msg.get("data") or {}).get("o") or {}
        try:
            qty = float(o.get("z") or o.get("l") or o.get("q") or 0.0)
            px = float(o.get("ap") or o.get("p") or 0.0)
        except (TypeError, ValueError):
            return
        notional = qty * px
        if notional <= 0:
            return
        signed = notional if str(o.get("S", "")).upper() == "BUY" else -notional
        now = time.time()
        self._liq_events.append((now, signed))
        win = getattr(CFG, "liq_window_s", 5.0)
        while self._liq_events and now - self._liq_events[0][0] > win:
            self._liq_events.popleft()
        self.liq_buy = sum(s for _, s in self._liq_events if s > 0)
        self.liq_sell = -sum(s for _, s in self._liq_events if s < 0)
        self.liquidations = self.liq_buy - self.liq_sell

    async def binance_futures_stream(self):
        # [v7.30] Dedicated futures socket for the liquidation (@forceOrder) feed only. forceOrder does
        # NOT exist on the spot stream, which is why `liquidations` was dead zeros.
        import websockets
        sym = CFG.binance_symbol.lower()
        url = f"{self.BINANCE_FWS}?streams={sym}@forceOrder"
        attempt = 0
        while True:
            try:
                async with websockets.connect(url, ping_interval=15, close_timeout=5) as ws:
                    log.info("[binance-fut] connected %s @forceOrder", CFG.binance_symbol)
                    got = False
                    # [v7.35] @forceOrder is SPARSE (minutes between events is normal), so the timeout here
                    # is generous — it backstops a truly dead socket without false-tripping on a quiet tape.
                    # ping_interval=15 still catches dead TCP fast; this only covers the silent-data-stall.
                    while True:
                        raw = await asyncio.wait_for(ws.recv(), timeout=BINANCE_FUT_RECV_TIMEOUT_S)
                        if not got:
                            got = True; attempt = 0
                        self.ws_binance_last = time.time()
                        msg = json.loads(raw)
                        if "forceOrder" in msg.get("stream", ""):
                            self.apply_force_order(msg)
            except asyncio.TimeoutError:
                attempt += 1; d = _ws_backoff(attempt)
                log.warning("[binance-fut] no frames >%ss -> reconnect in %.1fs", BINANCE_FUT_RECV_TIMEOUT_S, d)
                await asyncio.sleep(d)
            except Exception as e:
                attempt += 1; d = _ws_backoff(attempt)
                log.warning("[binance-fut] ws error: %s -> reconnect in %.1fs", e, d)
                await asyncio.sleep(d)

    def _recompute_poly_mid(self, tid):
        # [v7.30] live mid from the spread; never reset to 0/0.5 on an empty side (the old bug).
        bk = self.books.get(tid)
        if not bk: return
        bb = bk["bids"][0][0] if bk["bids"] else None
        ba = bk["asks"][0][0] if bk["asks"] else None
        if bb is not None and ba is not None and ba >= bb: self.poly_mid[tid] = (bb + ba) / 2.0
        elif bb is not None: self.poly_mid[tid] = bb
        elif ba is not None: self.poly_mid[tid] = ba

    def _stamp_poly(self, tid, forced=False):
        # [v7.36] record the epoch-ms when THIS token's best bid moved. naked_track's P_kept is the kept
        # leg's best bid (held_bid = bids[0][0]), so we track that exact value. `forced=True` is passed
        # from a best_bid price_change event (which IS a reprice by definition) so a same-numeric-top that
        # actually reflects new depth/level activity still stamps; otherwise we compare the post-apply top
        # against the last-seen value to avoid stamping on unrelated (ask-only) frames.
        bk = self.books.get(tid)
        bb = bk["bids"][0][0] if (bk and bk["bids"]) else None
        if bb is None:
            return
        if forced or bb != self._last_poly_px.get(tid):
            self.poly_update_ms[tid] = time.time() * 1000.0
            self._last_poly_px[tid] = bb

    def apply_poly_event(self, ev):
        et = ev.get("event_type")
        if et == "book":
            tid = ev.get("asset_id")
            def _pl(lst, rev):
                agg = {}
                for x in lst or []:
                    try: p, q = float(x["price"]), float(x["size"])
                    except (TypeError, ValueError, KeyError): continue
                    agg[p] = agg.get(p, 0.0) + q
                return sorted(agg.items(), key=lambda t: t[0], reverse=rev)
            self.books[tid] = {"bids": _pl(ev.get("bids"), True), "asks": _pl(ev.get("asks"), False)}
            self._recompute_poly_mid(tid)
            self._stamp_poly(tid)
        elif et == "price_change":
            for pc in ev.get("price_changes", []):
                tid = pc.get("asset_id")
                bk = self.books.setdefault(tid, {"bids": [], "asks": []})
                if pc.get("best_bid") is not None:
                    p = float(pc["best_bid"]); q = float(pc.get("size", 0) or 0)
                    bk["bids"] = [l for l in bk["bids"] if l[0] != p]
                    if q > 0: bk["bids"].append((p, q))
                    bk["bids"].sort(key=lambda t: t[0], reverse=True)
                if pc.get("best_ask") is not None:
                    p = float(pc["best_ask"]); q = float(pc.get("size", 0) or 0)
                    bk["asks"] = [l for l in bk["asks"] if l[0] != p]
                    if q > 0: bk["asks"].append((p, q))
                    bk["asks"].sort(key=lambda t: t[0])
                self._recompute_poly_mid(tid)
                self._stamp_poly(tid, forced=(pc.get("best_bid") is not None))
        elif et == "last_trade_price":
            tid = ev.get("asset_id")
            try: self.trades.put_nowait((tid, str(ev.get("side", "")).upper(), float(ev["price"]), float(ev.get("size", 0) or 0)))
            except Exception: pass

    def poly_book_snapshot(self, tid, depth=3):
        # [v7.30] recorder-facing snapshot: correctly-mapped, non-zero columns + continuous imbalance.
        bk = self.books.get(tid) or {"bids": [], "asks": []}
        bids, asks = bk["bids"], bk["asks"]
        bq = [bids[i][1] if i < len(bids) else 0.0 for i in range(depth)]
        aq = [asks[i][1] if i < len(asks) else 0.0 for i in range(depth)]
        bsum, asum = sum(bq), sum(aq); tot = bsum + asum
        imbalance = (bsum - asum) / tot if tot > 0 else 0.0
        return {"mid": self.poly_mid.get(tid, 0.0), "imbalance": imbalance, "bid_qty": bq, "ask_qty": aq}

    async def poly_stream(self, token_ids: List[str]):
        import websockets
        self._sub = set(token_ids)
        attempt = 0
        while True:
            try:
                if not self._sub: await asyncio.sleep(2); continue
                async with websockets.connect(self.POLY_WS, ping_interval=None, close_timeout=5) as ws:
                    await ws.send(json.dumps({"type": "market", "assets_ids": list(self._sub), "custom_feature_enabled": True}))
                    log.info("[poly] subscribed %d tokens", len(self._sub))
                    got = False
                    async def _pinger():
                        while True:
                            await asyncio.sleep(10)
                            try: await ws.send("PING")
                            except: return
                    pt = asyncio.ensure_future(_pinger())
                    try:
                        # [watchdog-split] A bare `async for raw in ws` blocks FOREVER when the PM
                        # server stops sending frames without closing the TCP socket (half-open).
                        # That is the 3.5h silent-stall: no exception, so the outer reconnect never
                        # fires. Guard each recv with a timeout so a stalled feed raises TimeoutError,
                        # breaks out, and the `while True` below reconnects from scratch.
                        while True:
                            raw = await asyncio.wait_for(ws.recv(), timeout=POLY_RECV_TIMEOUT_S)
                            if not got:
                                got = True; attempt = 0          # [v7.35] healthy connection -> reset backoff
                            self.ws_poly_last = time.time()
                            if raw == "PONG": continue
                            msg = json.loads(raw)
                            for ev in (msg if isinstance(msg, list) else [msg]): self.apply_poly_event(ev)
                    finally: pt.cancel()
            except asyncio.TimeoutError:
                attempt += 1; d = _ws_backoff(attempt)
                log.warning("[poly] recv stalled >%ss (half-open socket) -> reconnect in %.1fs", POLY_RECV_TIMEOUT_S, d)
                await asyncio.sleep(d)
            except Exception as e:
                attempt += 1; d = _ws_backoff(attempt)
                log.warning("[poly] ws error: %s -> reconnect in %.1fs", e, d)
                await asyncio.sleep(d)

    async def resubscribe(self, token_ids: List[str]):
        self._sub = set(token_ids)

# ============================================================ DIAGNOSTICS
class Diagnostics:
    # [systemic-health] Real per-heartbeat self-diagnosis. OBSERVATION-ONLY: this reports health, it
    # never alters trading. Three live checks: (1) feed-state divergence — the exact silent-death
    # signature where the PM socket is stale while Binance keeps the combined ws_age near zero;
    # (2) queue-purge validation — settled/aborted markets must drain, not pile up (leak guard);
    # (3) clock drift — Binance-time offset plus residual against the deterministic 5-min boundary.
    def __init__(self, feed):
        self.feed = feed
        self.samples = deque(maxlen=5)
        self._prev_resident_settled = 0   # for queue-purge trend

    async def run(self, stage, ws_age, any_live, markets=None):
        with LOCK: GLOBAL["diag_stage"] = stage
        # ---- (3a) clock drift vs Binance server-time (median-smoothed) ----
        drift = 0.0
        offs = await self.feed.clock_offsets(3)
        if offs:
            self.samples.append(statistics.median(offs))
            drift = statistics.median(self.samples)
        # ---- (3b) residual against the 5-min window boundary: how far wall-clock sits from the grid ----
        now = time.time()
        boundary_residual_s = now - (now - (now % CFG.window_step_s))   # 0..window_step_s seconds past the last boundary

        # ---- (1) FEED-STATE DIVERGENCE: PM stale while combined ws_age is masked near-zero by Binance ----
        poly_age = self.feed.poly_ws_age()
        feed_divergence = (poly_age > CFG.poly_stale_alert_s and ws_age <= CFG.ws_fresh_s)
        # symmetric guard: Binance stale while PM fresh (the reverse blind spot)
        binance_age = (time.time() - self.feed.ws_binance_last) if self.feed.ws_binance_last else 999.0
        binance_divergence = (binance_age > CFG.poly_stale_alert_s and poly_age <= CFG.ws_fresh_s)

        # ---- (2) QUEUE-PURGE VALIDATION: settled/aborted markets should not accumulate unbounded ----
        queue_depth = len(markets) if markets is not None else 0
        resident_settled = 0
        if markets is not None:
            resident_settled = sum(1 for m in markets.values() if m.status in ("SETTLED", "ABORTED"))
        # purge looks stuck if the resident settled/aborted count is high AND not lower than last beat
        purge_stuck = (resident_settled >= CFG.purge_leak_threshold and resident_settled >= self._prev_resident_settled)
        purge_lag = resident_settled - self._prev_resident_settled   # [v7.32] >0 = settled markets accumulating vs last beat
        self._prev_resident_settled = resident_settled

        # ---- compose alert + overall ok ----
        alert = "OK"
        if feed_divergence:   alert = "POLY_FEED_DIVERGENCE"
        elif binance_divergence: alert = "BINANCE_FEED_DIVERGENCE"
        elif purge_stuck:     alert = "QUEUE_PURGE_STUCK"
        elif abs(drift) > CFG.drift_fault_ms: alert = "CLOCK_DRIFT"

        limit = CFG.ws_stale_live_s if any_live else CFG.ws_stale_pre_s
        ok = (alert == "OK") and ws_age <= limit
        with LOCK:
            GLOBAL["clock_drift_ms"] = round(drift, 1)
            GLOBAL["ws_age_s"] = round(ws_age, 1)
            GLOBAL["poly_age_s"] = round(poly_age, 2)
            GLOBAL["boundary_residual_s"] = round(boundary_residual_s, 1)
            GLOBAL["queue_depth"] = queue_depth
            GLOBAL["resident_settled"] = resident_settled
            GLOBAL["purge_lag"] = purge_lag
            GLOBAL["diag_alert"] = alert
            GLOBAL["diag_ok"] = ok
            if not ok: GLOBAL["reset_count"] += 1
        # surface a one-line warning the moment a divergence/leak is detected (never silent)
        if alert != "OK":
            log.warning("[diag] %s  poly_age=%.2f ws_age=%.2f resident_settled=%d drift=%.0fms",
                        alert, poly_age, ws_age, resident_settled, drift)
        return ok

_USDC_CLIENT = None   # [v7.40] cache the authed client: one derive-api-key, then cheap balance reads
def fetch_usdc_balance():
    global _USDC_CLIENT
    try:
        from py_clob_client_v2 import ClobClient, BalanceAllowanceParams, AssetType   # [v7.40] V2
        key = os.environ.get("POLY_PRIVATE_KEY"); funder = os.environ.get("POLY_FUNDER")
        if not (key and funder): return None
        if _USDC_CLIENT is None:
            c = ClobClient(CLOB, chain_id=137, key=key,
                           signature_type=int(os.environ.get("POLY_SIG_TYPE", "1")), funder=funder)
            c.set_api_creds(c.create_or_derive_api_key())   # [v7.40] V2 rename
            _USDC_CLIENT = c
        r = _USDC_CLIENT.get_balance_allowance(BalanceAllowanceParams(asset_type=AssetType.COLLATERAL))
        return round(float(r.get("balance", 0)) / 1e6, 2)
    except Exception:
        _USDC_CLIENT = None   # drop a broken client so the next call re-auths
        return None

def fetch_wallet_meta():
    """[v0.1.4] the wallet the dashboard/toggle acts on: funder address (masked) + POL gas balance.
    Read-only; None everywhere in paper without creds. POL matters because mint/redeem need gas."""
    out = {"addr": None, "pol": None, "sig_type": os.environ.get("POLY_SIG_TYPE")}
    funder = os.environ.get("POLY_FUNDER")
    if funder and len(funder) >= 10:
        out["addr"] = funder[:6] + "…" + funder[-4:]
    try:
        from web3 import Web3
        w3 = Web3(Web3.HTTPProvider(CFG.polygon_rpc, request_kwargs={"timeout": 8}))
        acct = funder or (MINT.acct.address if getattr(MINT, "acct", None) else None)
        if acct:
            out["pol"] = round(w3.eth.get_balance(Web3.to_checksum_address(acct)) / 1e18, 4)
    except Exception:
        pass
    return out

# ============================================================ OMNI ORCHESTRATOR
class OmniOrchestrator:
    def __init__(self):
        self.engine = DecisionEngine()
        self.exe = LiveExecution() if CFG.mode == "live" else PaperExecution()
        self.feed = LiveFeed()
        self.diag = Diagnostics(self.feed)
        self.markets: Dict[str, Market] = {}
        self._pending_unhedge_meta = None   # [v7.32] one-shot gate-input payload for the next MICRO_UNHEDGE record
        # [data-collection] observation-only loggers (write to DATA_DIR; no-op if unset). Never gate anything.
        # [v0.1.4] feature/grid collection is OFF unless COLLECT_FEATURES=1 (redundant: scaparici is the
        # dedicated historical scraper). Trades + telemetry snapshots are separate and always on.
        _dd = CFG.data_dir if CFG.collect_features else None
        self._flog = FeatureLogger(os.path.join(_dd, "amsa_features.csv") if _dd else None)
        self._grid = BinanceGridLogger(os.path.join(_dd, "binance_grid.csv") if _dd else None)
        self.feed._grid = self._grid                     # None when collection off -> apply_binance no-ops the grid
        self._backfill_state = {"running": False, "pct": 0, "rows": 0, "msg": "idle"}

    async def _mint_entry(self, m: Market):
        """[mint v0.1] Acquire the pair by SPLITTING collateral: PAIR_SHARES x $1.00 -> YES+NO.
        PAPER: booked exactly (0.50/0.50, cost = shares) — zero entry-fill optimism by construction.
        LIVE : MintEngine.split() on-chain; books only on confirmed receipt; failure -> market skipped
        loudly (no partial states possible — split is atomic)."""
        sh = float(CFG.pair_shares)
        if CFG.mode == "live":
            ok = await asyncio.to_thread(MINT.split, m.condition_id, sh)
            if not ok:
                log.error("[mint] %s SPLIT FAILED — market skipped (see [mint] lines above)", m.mid)
                m.status = "ABORTED"; m.audit = "closed"; m._minted = True
                return
        m._minted = True
        m.strike_px = float(getattr(self.feed, "price", 0.0) or 0.0)   # [v0.1.3-B] Binance strike proxy for P_win (97.9% agreement with official)
        m.yes_filled = sh; m.no_filled = sh
        m.yes_px = 0.50; m.no_px = 0.50
        m.spent_usd = sh * 1.00
        m.entries.append({"t": time.strftime("%H:%M:%S"), "leg": "PAIR", "px": 1.00, "sh": sh})
        with LOCK: GLOBAL["cash"] -= sh * 1.00
        m.status = "HEDGED"; m.locked_ts = time.time()
        push_trade({"mkt": m.mid, "kind": "MINT", "leg": "-", "px": 1.00, "sh": sh})
        log.info("[mint] %s minted %.0f pairs @ $1.00 (%s)", m.mid, sh, CFG.mode)

    def _shadow_burst(self, m: Market, yb, nb):
        """[variant-B shadow, LOG-ONLY in A] When the 3s persistent burst crosses BURST_USD, record what
        variant B WOULD do: the burst side, whether the book confirms (burst-side bid >= BURST_CONFIRM_PX),
        and both legs' bids at that instant. One log per burst-run per market. Zero behavior change."""
        b = getattr(self.feed, "burst_usd_signed", 0.0)
        if abs(b) < CFG.burst_usd:
            m._burst_armed = True
            return
        if not getattr(m, "_burst_armed", True): return
        m._burst_armed = False
        up = b > 0
        yb_px = yb[0][0] if yb else 0.0
        nb_px = nb[0][0] if nb else 0.0
        conf = (yb_px if up else nb_px) >= CFG.burst_confirm_px
        push_trade({"mkt": m.mid, "kind": "BURST_SHADOW", "leg": ("UP" if up else "DOWN"),
                    "px": round(yb_px if up else nb_px, 3), "sh": round(abs(b) / 1000.0, 0),
                    "cvd_z": 1.0 if conf else 0.0})
        log.info("[shadow] %s burst %s $%.0fk conf=%s (yes_bid=%.2f no_bid=%.2f)",
                 m.mid, "UP" if up else "DOWN", abs(b)/1000, conf, yb_px, nb_px)

    def _scout_entry(self, m: Market, ttr: float, yb, ya, nb, na):
        if m.status in ("HEDGED", "UNBALANCED"): return

        time_to_start = ttr - CFG.trade_start_ttr 
        
        if time_to_start > 2700:    
            anchor_cap, chase_cap = 0.47, 0.49
            is_urgent = False
        elif time_to_start > 1800:  
            anchor_cap, chase_cap = 0.48, 0.50
            is_urgent = False
        elif time_to_start > 900:   
            anchor_cap, chase_cap = 0.49, 0.51
            is_urgent = False
        else:                       
            anchor_cap, chase_cap = 0.51, 0.52
            is_urgent = True

        one_filled = (m.yes_filled > 0) != (m.no_filled > 0)
        
        for side, filled, book_a in ((Side.YES, m.yes_filled, ya), (Side.NO, m.no_filled, na)):
            if filled >= CFG.max_clip_size: continue
                
            best_ask = book_a[0][0] if book_a else 1.0
            maker_ceiling = best_ask if is_urgent else (best_ask - 0.001)
            
            if not one_filled:
                rung = round(max(0.01, min(anchor_cap, maker_ceiling)), 3)
            else:
                rung = round(max(0.01, min(chase_cap, maker_ceiling)), 3)
                
            if side == Side.YES: m.yes_rung = rung
            else: m.no_rung = rung
                
            self.exe.post_bid(m, side, rung)

    def on_trade(self, m: Market, side: Side, px: float, ttr: float):
        if m.status not in ("FISHING", "SCOUTING"): return
        
        if side == Side.YES and m.yes_filled > 0: return
        if side == Side.NO and m.no_filled > 0: return
        
        rung = m.yes_rung if side == Side.YES else m.no_rung
        if rung <= 0.0: return 
        
        got = self.exe.on_sell_trade(m, side, px, rung)
        if got <= 0: return
        
        m.entries.append({"t": time.strftime("%H:%M:%S"), "leg": side.value, "px": rung, "sh": got})
        m.spent_usd += (got * rung)
        
        if side == Side.YES: 
            m.yes_filled, m.yes_px = got, rung
            with LOCK: GLOBAL["cash"] -= got * rung
            push_trade({"mkt": m.mid, "kind": "ENTRY", "leg": side.value, "px": rung, "sh": got})
        elif side == Side.NO:
            m.no_filled, m.no_px = got, rung
            with LOCK: GLOBAL["cash"] -= got * rung
            push_trade({"mkt": m.mid, "kind": "ENTRY", "leg": side.value, "px": rung, "sh": got})
            
        if m.hedged():
            m.status = "HEDGED"; m.locked_ts = time.time()
            push_trade({"mkt": m.mid, "kind": "HEDGE_LOCKED", "leg": "-", "px": round(m.yes_px+m.no_px, 3), "sh": CFG.max_clip_size})

    async def _fire_ioc(self, m: Market, leg: Side, book: list, floor: float, tag: str, is_market: bool = False) -> bool:
        qty = getattr(m, f"{leg.value.lower()}_filled")
        if qty <= 0 or not book: return False

        # [v7.31] a MARKET/FAK exit crosses the spread: ignore the floor bounce, walk down to 0.01.
        floor_eff = 0.01 if is_market else floor
        top_px = book[0][0]
        if top_px < floor_eff: return False
        
        remaining = qty
        total_usd = 0.0
        expected_fill_qty = 0.0
        
        for px, size in book:
            if remaining <= 0: break
            if px < floor_eff: break
            fill = min(remaining, size)
            total_usd += fill * px
            expected_fill_qty += fill
            remaining -= fill
            
        if expected_fill_qty <= 0: return False
        
        is_emergency = tag in ("TERMINAL_SWEEP", "MICRO_UNHEDGE", "TERMINAL_DUMP", "INSURANCE_SELL", "FAILED_HEDGE_DUMP", "TAKE_PROFIT")
        if not is_emergency and total_usd < CFG.min_order_usd:
            return False
        
        expected_avg = round(total_usd / expected_fill_qty, 3)
        if not is_market and expected_avg < floor: return False
        
        actual_avg = expected_avg
        actual_qty = expected_fill_qty
        if CFG.mode != "live" and CFG.paper_friction:
            # [v7.41 HONEST PAPER] the book-walk above already crosses the spread; this charges the
            # residual slippage measured live (you never realize the snapshot's exact prices).
            actual_avg = max(0.01, round(expected_avg - CFG.paper_slip, 4))

        if CFG.mode == "live":
            token_id = m.yes_token if leg == Side.YES else m.no_token
            success, live_px, live_qty = await self.exe.execute_taker_sell(token_id, actual_qty, floor_eff, is_market)
            if not success or live_qty <= 0: return False
            actual_avg = live_px
            actual_qty = min(live_qty, qty)   # book the EXCHANGE-reported fill, clamped to what we hold

        with LOCK: GLOBAL["cash"] += actual_qty * actual_avg
        m.salvage += actual_qty * actual_avg
        
        if leg == Side.YES: m.yes_filled -= actual_qty
        else: m.no_filled -= actual_qty
        
        dot_color = "purple" if tag in ("INSURANCE_SELL", "MICRO_UNHEDGE", "FAILED_HEDGE_DUMP", "TERMINAL_DUMP") else "yellow"
        if tag in ("EARLY_SCALP", "LATENCY_ARB_SELL"): dot_color = "pink"
        if tag == "TAKE_PROFIT": dot_color = "green"
        
        m.sale_dots.append({"kind": dot_color, "px": actual_avg, "t": time.time()})
        m.exits.append({"t": time.strftime("%H:%M:%S"), "leg": leg.value, "px": actual_avg, "sh": actual_qty, "reason": tag})
        _rec = {"mkt": m.mid, "kind": tag, "leg": leg.value, "px": actual_avg, "sh": actual_qty, "cvd_z": self.engine.get_z_scores()[0]}
        # [v7.32] attach the frozen gate inputs to the MICRO_UNHEDGE record (one-shot, set in evaluate_tick).
        # This is the per-event sensor capture RUN 4 lacked. Observation-only metadata on the trade log.
        if tag == "MICRO_UNHEDGE":
            _meta = getattr(self, "_pending_unhedge_meta", None)
            if _meta:
                _rec.update(_meta)
            self._pending_unhedge_meta = None
        push_trade(_rec)
        return True

    async def evaluate_tick(self, m: Market, now: float, yb, ya, nb, na):
        # [v7.30] Terminal-defense rewrite. win_side/winner_px from the LIVE Polymarket book every tick
        # (no _start_price); CVD/z_60 panic removed; OFI/OBI ejector + 0.82 take-profit + 0.00 writeoff;
        # balanced straddle HELD to settlement (no un-hedge entry here).
        if m.status in ("SETTLED", "ABORTED", "AWAITING_ORACLE", "FLAT"):
            return

        ttr = m.ttr(now)
        if ttr <= 0:
            if m.status == "FISHING":
                m.status = "ABORTED" if m.yes_filled == 0 and m.no_filled == 0 else "FLAT"
                m.audit = "closed"
            return

        if self.feed.ws_age() > 1.0:
            m.gate["state"] = "STALE_FEED_HALT"
            return

        if (m.yes_filled > 0 or m.no_filled > 0) and m.status in ("HEDGED", "UNBALANCED"):
            if CFG.variant != "B":
                self._shadow_burst(m, yb, nb)   # [A only] diary of what the B brain would do; in B it IS the brain

        # ================= [MINT ENTRY] =================
        # Replaces the entire scout/bid/fishing entry. One action, once per market, at window entry:
        # split PAIR_SHARES x $1.00 into YES+NO. Paper books it EXACTLY (no fill model needed — that is
        # the point of minting). Live calls the CTF via MintEngine. The legacy scout path below is
        # unreachable because status jumps FISHING -> HEDGED here.
        if m.status == "FISHING" and not getattr(m, "_minted", False):
            if ttr <= CFG.trade_start_ttr and ttr > CFG.salvage_ttr_s:   # never mint into the endgame
                await self._mint_entry(m)
            elif ttr <= CFG.salvage_ttr_s:
                m.status = "ABORTED"; m.audit = "closed"   # discovered too late — skip, next window in <5min
            return
        # =================================================

        # ---- ENTRY / HEDGE SCAFFOLDING (unchanged; hedge entry, not scalp entry) ----
        if ttr <= CFG.trade_start_ttr:
            if m.status == "FISHING":
                is_partially_filled = m.yes_filled > 0 or m.no_filled > 0
                if is_partially_filled:
                    m.gate["state"] = "DUMPING_NAKED_RISK"
                    naked_side = Side.YES if m.yes_filled > 0 else Side.NO
                    naked_book = yb if naked_side == Side.YES else nb
                    m.yes_rung = 0.0; m.no_rung = 0.0
                    if await self._fire_ioc(m, naked_side, naked_book, 0.01, "FAILED_HEDGE_DUMP"):
                        m.status = "FLAT"
                    else:
                        m.status = "FLAT"
                        qty = getattr(m, f"{naked_side.value.lower()}_filled")
                        m.exits.append({"t": time.strftime("%H:%M:%S"), "leg": naked_side.value, "px": 0.0, "sh": qty, "reason": "TRAPPED_ILLIQUID"})
                else:
                    if ttr <= 120:
                        m.status = "ABORTED"; m.audit = "closed"
                        m.yes_rung = 0.0; m.no_rung = 0.0
                return
            # not FISHING -> fall through to the defense block
        else:
            if m.status == "FISHING":
                partially = m.yes_filled > 0 or m.no_filled > 0
                if partially and ttr <= CFG.hedge_deadline_ttr:
                    m.gate["state"] = "HEDGE_DEADLINE_FLATTEN"
                    naked_side = Side.YES if m.yes_filled > 0 else Side.NO
                    naked_book = yb if naked_side == Side.YES else nb
                    m.yes_rung = 0.0; m.no_rung = 0.0
                    if await self._fire_ioc(m, naked_side, naked_book, 0.01, "FAILED_HEDGE_DUMP"):
                        m.status = "FLAT"
                    else:
                        m.status = "FLAT"
                        qty = getattr(m, f"{naked_side.value.lower()}_filled")
                        m.exits.append({"t": time.strftime("%H:%M:%S"), "leg": naked_side.value, "px": 0.0, "sh": qty, "reason": "TRAPPED_ILLIQUID"})
                    return
                if not partially and ttr <= CFG.trade_start_ttr + 60:
                    m.status = "ABORTED"; m.audit = "closed"
                    m.yes_rung = 0.0; m.no_rung = 0.0
                    return
                self._scout_entry(m, ttr, yb, ya, nb, na)
            return

        # ============================================================ POST-ENTRY DEFENSE (v7.31)
        # PHANTOM STRIKE — winner is whatever the LIVE Polymarket book favors, each tick.
        yb_top = yb[0][0] if yb else 0.0
        nb_top = nb[0][0] if nb else 0.0
        win_side    = Side.YES if yb_top >= nb_top else Side.NO
        winner_px   = yb_top if win_side == Side.YES else nb_top
        loser_side  = Side.NO if win_side == Side.YES else Side.YES
        winner_book = yb if win_side == Side.YES else nb
        loser_book  = nb if win_side == Side.YES else yb
        m.winner_side = win_side

        # ---- PERMANENT RADAR (computed EVERY tick, above the status branch — no HEDGED short-circuit) ----
        obi = self.feed.obi
        ofi = self.engine.ofi_ema
        umbrella_raw = self.engine.umbrella_score()                 # global macro z (YES-up positive)
        norm_obi = obi if win_side == Side.YES else -obi            # Scout (instantaneous)
        norm_z60 = umbrella_raw if win_side == Side.YES else -umbrella_raw   # Umbrella (60s macro)

        # [conviction-meter] SUSTAIN = how long BOTH sensors have held alignment, in seconds.
        # This is the one value the dashboard meter needs that wasn't stored before: it turns a
        # flicker (brief tint) into a felt charge (the bar floods only when conviction persists).
        # Pure telemetry — does NOT gate any trade; the unhedge logic below is unchanged.
        _now = time.time()
        _aligned = (norm_z60 > CFG.umbrella_green and norm_obi > CFG.scout_green)
        if _aligned:
            if getattr(m, "_sustain_since", 0.0) <= 0.0:
                m._sustain_since = _now
            m.sustain_s = round(_now - m._sustain_since, 1)
        else:
            m._sustain_since = 0.0
            m.sustain_s = 0.0

        # [telemetry-ledger / v7.32] track the LOWEST instantaneous OFI sigma over this block (observation-only).
        # Captured every tick the radar runs, regardless of status; reported as umbrella_sigma_min at settlement.
        # Feeds no gate. The min (not the average) is what reveals the transient denominator collapse.
        _usig = self.engine.umbrella_ofi_sigma()
        if _usig > 0.0:
            m._usigma_min = _usig if m._usigma_min is None else min(m._usigma_min, _usig)

        m.gate = {
            "state": "DEFENSIVE_LOCK",
            "win": win_side.value, "winner_px": round(winner_px, 3),
            "obi": round(obi, 2), "ofi": round(ofi, 2),
            "norm_z60": round(norm_z60, 2), "norm_obi": round(norm_obi, 2),
            "sustain": m.sustain_s,
            "ask_d5": round(self.feed.ask_depth_5, 1), "bid_d5": round(self.feed.bid_depth_5, 1),
            "ttr": round(ttr, 0),
        }
        # mirror the live radar to the dashboard every tick, regardless of status
        with LOCK:
            GLOBAL["sys_z60"] = round(norm_z60, 2)
            GLOBAL["sys_obi"] = round(norm_obi, 2)

        # ---- HEDGED: hold by default; the UNHEDGE GATE is now EVALUATED, not skipped ----
        if m.status == "HEDGED":
            # [v7.34] PRE-GATE buffer append (look-ahead-free): every tick a market is still HEDGED, record
            # the signal state. deque(maxlen) keeps only the last ~60s. This is the pristine pre-trigger
            # window the instability hypothesis needs. OBSERVATION-ONLY; appended BEFORE the gate check so a
            # firing tick's own sample is excluded from the pre-gate buffer (it lands at the unhedge edge).
            _psec = int(_now)
            if _psec != m._pregate_last_s:
                pm_mid = round((yb_top + (1.0 - nb_top)) / 2.0, 4)   # PM-implied mid for the YES side
                m._pregate.append((round(ttr, 1), round(norm_z60, 3), round(self.feed.cvd, 2),
                                   round(self.feed.price, 2), pm_mid))
                m._pregate_last_s = _psec
            # Strict double-AND alignment (no clock gate): macro Umbrella surging AND micro Scout stacked.
            _gate_hot = norm_z60 > CFG.umbrella_green and norm_obi > CFG.scout_green
            _fire_leg = None
            if CFG.variant != "B":
                if _gate_hot:
                    _fire_leg = loser_side
            else:
                # [v0.2 VARIANT B] AMSA's gate becomes a DIARY here: log what A would have done, fire nothing.
                if _gate_hot and not getattr(m, "_gate_shadowed", False):
                    m._gate_shadowed = True
                    push_trade({"mkt": m.mid, "kind": "GATE_SHADOW", "leg": loser_side.value,
                                "px": round(loser_book[0][0] if loser_book else 0.0, 3), "sh": 0.0,
                                "cvd_z": round(ttr, 0)})
                # THE B BRAIN (validated combined sim, +1.8c/mkt friction-adj): 3s persistent burst
                # >= BURST_USD AND book agreement (burst-side leg bid >= BURST_CONFIRM_PX) -> dump the
                # ANTI-burst leg. Flow/book disagreement = whipsaw signature -> do NOTHING (free).
                _b = getattr(self.feed, "burst_usd_signed", 0.0)
                if abs(_b) >= CFG.burst_usd:
                    _bside = Side.YES if _b > 0 else Side.NO
                    _bbid = yb_top if _bside == Side.YES else nb_top
                    if _bbid >= CFG.burst_confirm_px:
                        _fire_leg = Side.NO if _bside == Side.YES else Side.YES
            if _fire_leg is not None:
                _fire_book = yb if _fire_leg == Side.YES else nb
                m.gate["state"] = "UNHEDGE_FIRE" if CFG.variant != "B" else "BURST_UNHEDGE"
                # [v7.32] stash the gate inputs BEFORE firing so push_trade (called inside _fire_ioc) can
                # attach them to THIS unhedge trade record. One-shot: consumed and cleared in push_trade.
                # Observation-only; _fire_ioc / the decision path are byte-identical to v7.31.
                self._pending_unhedge_meta = {
                    "norm_z60": round(norm_z60, 2), "norm_obi": round(norm_obi, 2),
                    "umbrella_at_unhedge": round(umbrella_raw, 3), "ttr": round(ttr, 0),
                }
                # MICRO_UNHEDGE: aggressively cross the spread and dump the doomed leg (market/FAK).
                # Variant A: the AMSA-gate loser. Variant B: the anti-burst leg.
                if await self._fire_ioc(m, _fire_leg, _fire_book, 0.01, "MICRO_UNHEDGE", is_market=True):
                    m.umbrella = True; m.status = "UNBALANCED"
                    # [telemetry-ledger] freeze the macro umbrella score at the exact unhedge inflection
                    # (observation-only; this snapshot feeds the ledger, never a decision).
                    m.umbrella_at_unhedge = round(umbrella_raw, 3)
                    # [v7.32] mirror the gate inputs onto the Market for the settled_ledger row too.
                    m.norm_z60_at_unhedge = round(norm_z60, 2)
                    m.norm_obi_at_unhedge = round(norm_obi, 2)
                    m.ttr_at_unhedge = round(ttr, 0)
                    # [v7.34] freeze the pre-gate signal window AT the unhedge instant (look-ahead-free:
                    # it holds only ticks that fired BEFORE this one). This is the pristine pre-trigger
                    # variance the instability hypothesis needs.
                    m.pregate_track = list(m._pregate)
                else:
                    self._pending_unhedge_meta = None   # fire failed -> don't leak meta onto a later trade
                return
            m.gate["state"] = "HOLD_HEDGE_TERMINAL" if ttr <= 60 else "HOLD_HEDGE"
            return

        # ---- UNBALANCED: ride the surviving winner; every exit crosses the spread (market/FAK) ----
        if m.status == "UNBALANCED":
            held_side = Side.YES if m.yes_filled > 0 else Side.NO
            held_book = yb if held_side == Side.YES else nb
            held_bid  = held_book[0][0] if held_book else 0.0
            # [v0.1.3-B] physics estimate of the held leg: P_win(gap_bps, ttr) from the 6-month matrix.
            # Telemetry every tick; EV_SHADOW row when the bid is 'rich' vs physics by >= EV_MARGIN
            # (log-only in static mode — the OOS sim convicted firing on it at realizable fills).
            _pw_held = None
            _strike = getattr(m, "strike_px", 0.0)
            if PWIN.p is not None and _strike > 0 and getattr(self.feed, "price", 0.0) > 0:
                _pwu = PWIN.up((self.feed.price - _strike) / _strike * 1e4, ttr)
                if _pwu is not None:
                    _pw_held = _pwu if held_side == Side.YES else 1.0 - _pwu
                    m.gate["pwin"] = round(_pw_held, 3)
                    if held_bid - _pw_held >= CFG.ev_margin and not getattr(m, "_ev_shadowed", False):
                        m._ev_shadowed = True
                        push_trade({"mkt": m.mid, "kind": "EV_SHADOW", "leg": held_side.value,
                                    "px": round(held_bid, 3), "sh": round(_pw_held, 3), "cvd_z": round(ttr, 0)})
            # [v0.2 VARIANT B] ORPHAN EXIT — the ONLY mid-window exit for the kept leg: a fresh
            # OPPOSITE-direction burst -> sell IMMEDIATELY into the still-stale bid, no confirmation
            # ("patient going in, fast going out" — confirmation here was tested and deletes the edge).
            if CFG.variant == "B":
                _b2 = getattr(self.feed, "burst_usd_signed", 0.0)
                if abs(_b2) >= CFG.burst_usd:
                    _bdir = Side.YES if _b2 > 0 else Side.NO
                    if _bdir != held_side:
                        m.gate["state"] = "ORPHAN_DUMP"
                        if await self._fire_ioc(m, held_side, held_book, 0.01, "ORPHAN_DUMP", is_market=True):
                            m.status = "FLAT"
                        return
            holding_winner = (held_side == win_side)

            # [telemetry-ledger] track the lowest bid the kept leg touches while naked = the "max pain"
            # floor. OBSERVATION-ONLY: records how deep each kept leg sank, to later calibrate whether a
            # price-persistence ejector would have caught the tail losses. Does not trigger anything.
            if held_bid > 0.0:
                m.lowest_held_px = held_bid if m.lowest_held_px is None else min(m.lowest_held_px, held_bid)

            # [v7.33 tick-capture] sample the naked trajectory for the velocity-deficit backtest.
            # [v7.36] tuple upgraded to measure the REPRICING LAG between Binance and Polymarket:
            #   (ttr, P_kept, poly_update_ms, raw_btc_px, binance_update_ms)
            #   - P_kept           = kept-leg best bid (held_bid)
            #   - poly_update_ms   = epoch-ms the kept token's best bid last CHANGED (feed.poly_update_ms[tok])
            #   - raw_btc_px       = Binance spot (feed.price)
            #   - binance_update_ms= epoch-ms the spot price last CHANGED (feed.price_update_ms)
            # Both stamps are change-detection (not frame-arrival), so binance_update_ms - poly_update_ms
            # at a sample where BTC just moved but PM hasn't = the exploitable staleness window. norm_z60
            # is dropped from the tuple (it's recoverable from pregate_track and was unused by the lag test).
            # OBSERVATION-ONLY — feeds no gate/exit. 1 Hz throttle, hard-capped at CFG.naked_track_max.
            _sec = int(now)
            if held_bid > 0.0 and _sec != m._naked_last_s and len(m._naked_track) < CFG.naked_track_max:
                _kept_tok = m.yes_token if held_side == Side.YES else m.no_token
                m._naked_track.append((round(ttr, 1), round(held_bid, 4),
                                       round(self.feed.poly_update_ms.get(_kept_tok, 0.0), 1),
                                       round(self.feed.price, 2),
                                       round(self.feed.price_update_ms, 1)))
                m._naked_last_s = _sec

            if holding_winner:
                if not CFG.ride_winners:
                    # legacy exits (AMSA v7.x) — retained behind the flag for A/B against old telemetry
                    if winner_px >= CFG.take_profit_px:
                        m.gate["state"] = "TAKE_PROFIT"
                        if await self._fire_ioc(m, held_side, held_book, 0.01, "TAKE_PROFIT", is_market=True):
                            m.status = "FLAT"
                        return
                    if norm_obi < CFG.scout_whipsaw and winner_px >= CFG.ejector_arm_px:
                        m.gate["state"] = "INSURANCE_SELL"
                        if await self._fire_ioc(m, held_side, held_book, 0.01, "INSURANCE_SELL", is_market=True):
                            m.status = "FLAT"
                        return
                    if ttr <= CFG.terminal_dump_ttr:
                        m.gate["state"] = "TERMINAL_DUMP"
                        if await self._fire_ioc(m, held_side, held_book, 0.01, "TERMINAL_DUMP", is_market=True):
                            m.status = "FLAT"
                        return
                # [mint v0.1 RIDE] the winner is untouchable: no TP, no insurance, no terminal dump —
                # it rides through TTR=0 and REDEEMS at $1.00 (calibration verdict: every early-sell
                # level underpays; +1.3-1.7c/sh left on the table at 0.70-0.82).
                # BEYOND-SALVAGE guards the kept leg if it COLLAPSES — PRICE-ONLY (v0.1.3 hard sale):
                _q = getattr(m, f"{held_side.value.lower()}_filled")
                _eff = max(CFG.salvage_bid_max, CFG.min_order_usd / _q) if _q else CFG.salvage_bid_max
                _fire = (0.01 <= held_bid <= _eff) if CFG.salvage_mode != "ev" \
                        else (_pw_held is not None and held_bid >= 0.01 and held_bid - _pw_held >= CFG.ev_margin)
                if _fire:
                    # [mint v0.1.1 EMERGENCY CASH-OUT, user 07-05]: the salvage line is SIZE-AWARE —
                    # max(SALVAGE_BID_MAX, venue-$1-min / qty). At 5sh that is 0.20: the LAST placeable
                    # price ("we lose a few cents, but not all"). At >=10sh the 0.11 line governs again.
                    if held_bid * _q < CFG.min_order_usd:
                        m.gate["state"] = "SALVAGE_UNPLACEABLE"   # gapped BELOW placeability before we could fire -> ride
                        return
                    m.gate["state"] = "SALVAGE_DUMP"
                    if await self._fire_ioc(m, held_side, held_book, 0.01, "SALVAGE_DUMP", is_market=True):
                        m.status = "FLAT"
                    return
                m.gate["state"] = "RIDING_WINNER"
                return

            # holding the LOSING kept leg: BEYOND-SALVAGE = HARD SALE, PRICE-ONLY (user 07-05,
            # non-negotiable): the moment the bid touches the size-aware line it is SOLD — no TTR
            # condition ("0.11 can happen TTR 110 .. why just waste money?"). A contested leg
            # (bid above the line) still rides (calibration: its price IS its win probability).
            if held_bid < 0.01:
                if ttr <= CFG.terminal_dump_ttr:   # bookkeep the true zero only at the very end
                    m.gate["state"] = "WRITEOFF_0_LIQUIDITY"
                    qty = getattr(m, f"{held_side.value.lower()}_filled")
                    m.exits.append({"t": time.strftime("%H:%M:%S"), "leg": held_side.value, "px": 0.0, "sh": qty, "reason": "WRITEOFF_0_LIQUIDITY"})
                    if held_side == Side.YES: m.yes_filled = 0
                    else: m.no_filled = 0
                    m.status = "FLAT"
                else:
                    m.gate["state"] = "CARRY_NAKED_LOSER"   # no bid yet; the janitor waits
                return
            _q = getattr(m, f"{held_side.value.lower()}_filled")
            _eff = max(CFG.salvage_bid_max, CFG.min_order_usd / _q) if _q else CFG.salvage_bid_max
            _fire2 = (held_bid <= _eff) if CFG.salvage_mode != "ev" \
                     else (_pw_held is not None and held_bid >= 0.01 and held_bid - _pw_held >= CFG.ev_margin)
            if _fire2:
                if held_bid * _q < CFG.min_order_usd:
                    m.gate["state"] = "SALVAGE_UNPLACEABLE"   # gapped below the venue $1 min: ride (see winner-branch note)
                    return
                m.gate["state"] = "SALVAGE_DUMP"   # [mint v0.1.1] size-aware line: emergency cash-out at the last placeable price
                if await self._fire_ioc(m, held_side, held_book, 0.01, "SALVAGE_DUMP", is_market=True):
                    m.status = "FLAT"
                return
            m.gate["state"] = "CARRY_NAKED_LOSER"   # bid > salvage_bid_max: contested -> ride to settle
            return

        m.gate["state"] = "HOLD"
        return

    def audit(self, m: Market, official: Optional[Side]):
        # [FIX v7.26.1] Idempotency guard: only an OPEN market can be audited. Without this, a second
        # audit() call (e.g. the settlement race, or oracle + TTL overlap) would re-increment
        # realized_pnl and the win/loss tallies. Settled/closed/aborted markets are no-ops.
        if m.audit != "open":
            return
        if m.status == "FISHING" and m.yes_filled == 0 and m.no_filled == 0:
            m.status = "ABORTED"; m.audit = "closed"; return
        if official:
            m.outcome = official
            win_shares = m.yes_filled if official == Side.YES else m.no_filled
            with LOCK: GLOBAL["cash"] += win_shares * 1.0
            if win_shares > 0: m.exits.append({"t": time.strftime("%H:%M:%S"), "leg": official.value, "px": 1.0, "sh": win_shares, "reason": "SETTLEMENT_WIN"})
            if official == Side.YES: m.yes_filled = 0
            else: m.no_filled = 0
            if CFG.mode == "live" and win_shares > 0 and m.condition_id:
                # [mint v0.1] settlement collection: redeem the winning shares on-chain ($1.00 each).
                asyncio.ensure_future(asyncio.to_thread(MINT.redeem, m.condition_id))
            m.pnl = round(m.salvage + win_shares * 1.0 - m.spent_usd, 4)
            m.status = "SETTLED"; m.audit = "verified" 
            with LOCK:
                GLOBAL["realized_pnl"] = round(GLOBAL.get("realized_pnl", 0.0) + m.pnl, 4)
                if m.pnl > 0: GLOBAL["wins"] += 1
                elif m.pnl < 0: GLOBAL["losses"] += 1
                else: GLOBAL["flat"] += 1
            push_trade({"mkt": m.mid, "kind": "AUDIT", "leg": official.value, "px": 1.0, "sh": win_shares, "pnl": m.pnl})
        else:
            m.audit = "closed"

    def mirror(self, vnow):
        with LOCK:
            GLOBAL["btc"] = self.feed.price
            GLOBAL["markets"] = {
                m.mid: {
                    "ttr": int(m.ttr(vnow)), "regime": regime_for(m.ttr(vnow)).value, "status": m.status,
                    "yes": m.yes_filled, "no": m.no_filled, "yes_px": round(m.yes_px, 3), "no_px": round(m.no_px, 3),
                    "salvage": round(m.salvage, 3), "pnl": m.pnl, "winner": (m.winner_side.value if m.winner_side else None),
                    "dots": m.sale_dots[-6:], "spark": m.spark[-120:], "start": (round(m._start_price, 1) if m._start_price else None),
                    "yes_now": (m.spark[-1]["yes"] if m.spark else None),
                    "no_now": (m.spark[-1]["no"] if m.spark else None),
                    "gate": m.gate
                } for m in self.markets.values() if m.audit == "open" and m.status != "ABORTED"}
            
            # ACTIVE FOCUS must follow the soonest *live* market. A market that has resolved sits in
            # AWAITING_ORACLE with a NEGATIVE ttr until the oracle settles it (up to the full 300s TTL,
            # which always elapses here because Gamma is unresponsive). min(ttr) over all open markets
            # would pick that resolved market and pin it on screen while a newer market trades live.
            # Exclude resolved/awaiting/settled and ttr<=0 so focus tracks the in-play window.
            _live = [m for m in self.markets.values()
                     if m.audit == "open" and m.status not in ("ABORTED", "AWAITING_ORACLE", "SETTLED")
                     and m.ttr(vnow) > 0]
            active_m = min(_live, key=lambda x: x.ttr(vnow), default=None)
            if active_m and active_m.gate:
                GLOBAL["active_state"] = active_m.gate.get("state", "SCOUTING")
                GLOBAL["sys_type"] = active_m.gate.get("market_type", "NORMAL")
                GLOBAL["sys_z300"] = active_m.gate.get("z300", 0.0)
                GLOBAL["sys_z60"] = active_m.gate.get("z60", 0.0)
                GLOBAL["sys_obi"] = active_m.gate.get("obi", 0.0)
                GLOBAL["sys_ofi"] = active_m.gate.get("ofi", 0.0)
                GLOBAL["sys_start"] = getattr(active_m, "_start_price", self.feed.price)
                GLOBAL["sys_delta"] = active_m.gate.get("delta", 0.0)
            else:
                GLOBAL["active_state"] = "SCOUTING"
                GLOBAL["sys_type"] = "NORMAL"
                GLOBAL["sys_z300"] = round(self.engine.get_z_scores()[0], 2)
                GLOBAL["sys_z60"] = round(self.engine.get_z_scores()[1], 2)
                GLOBAL["sys_obi"] = round(self.feed.obi, 2)
                GLOBAL["sys_ofi"] = round(self.engine.ofi_ema, 2)
                GLOBAL["sys_start"] = self.feed.price
                GLOBAL["sys_delta"] = 0.0

            if not hasattr(self, '_settled_ledger'): self._settled_ledger = []
            for m in self.markets.values():
                if m.status in ("SETTLED", "FLAT", "ABORTED") and m.audit in ("verified", "closed"):
                    if not any(item['mid'] == m.mid for item in self._settled_ledger):
                        execution_stage = "Hold to Settlement"
                        if m.status == "ABORTED": execution_stage = "Aborted (No Fills)"
                        elif m.status in ("FLAT", "FISHING") and not any(d.get('reason') == 'SETTLEMENT_WIN' for d in m.exits): execution_stage = "Pre-Market Dump / Stuck"
                        elif any(d.get('kind') == 'yellow' for d in m.sale_dots): execution_stage = "Terminal Sweep"
                        elif any(d.get('kind') == 'pink' for d in m.sale_dots): execution_stage = "Early Scalp / Arb"
                        elif any(d.get('kind') == 'purple' for d in m.sale_dots): execution_stage = "Unhedge / Dump"
                        
                        self._settled_ledger.insert(0, {
                            "mid": m.mid, "time": time.strftime("%H:%M:%S", time.localtime(m.resolution_ts)),
                            "status": m.status, "stage": execution_stage, "yes_px": round(m.yes_px, 3), "no_px": round(m.no_px, 3),
                            "winner": m.winner_side.value if m.winner_side else "None", "salvage": round(m.salvage, 3), "pnl": m.pnl if m.pnl is not None else 0.0,
                            "entries": m.entries, "exits": m.exits,
                            # [telemetry-ledger] OBSERVATION-ONLY lifecycle metrics (calibration data; gate nothing):
                            "lowest_held_px": m.lowest_held_px,
                            "umbrella_sigma_min": (round(m._usigma_min, 4) if m._usigma_min is not None else None),
                            "umbrella_at_unhedge": m.umbrella_at_unhedge,
                            "terminal_pin_distance": m.terminal_pin_distance,
                            # [v7.32] the gate inputs frozen at the unhedge instant — the data RUN 4 lacked.
                            # These are what let us chart whether a tighter norm_z60/norm_obi threshold
                            # separates the kept-leg winners from the losers. Observation-only.
                            "norm_z60_at_unhedge": m.norm_z60_at_unhedge,
                            "norm_obi_at_unhedge": m.norm_obi_at_unhedge,
                            "ttr_at_unhedge": m.ttr_at_unhedge,
                            # [v7.33] per-tick naked trajectory [(ttr, P_kept, norm_z60), ...] for the
                            # velocity-deficit backtest. Compact tuples; capped at CFG.naked_track_max.
                            # [v7.34] each tuple is now (ttr, P_kept, norm_z60, raw_btc_px).
                            "naked_track": m._naked_track,
                            # [v7.34] pristine pre-gate signal window (look-ahead-free), frozen at unhedge:
                            # [(ttr, norm_z60, cvd_z, raw_btc_px, pm_mid), ...] for the instability test.
                            "pregate_track": m.pregate_track,
                        })
                    # [data-collection] mirror this market's DERIVED SCALARS into the flat feature CSV
                    # (async, obs-only). NEVER writes naked_track/pregate_track — distills them to scalars.
                    # [v7.40 FIX] ONCE per market, post-settlement only: this builder runs on EVERY telemetry
                    # pass over resident settled markets, and the unguarded log wrote up to ~1200 duplicate
                    # rows per mid (320k rows / 32h -> 98%+ of the CSV was dupes). Flag lives on the Market
                    # object; purge drops it with the market. Rows are now unique per mid, winner/pnl final.
                    if not getattr(m, "_flogged", False) and m.audit != "open":
                        m._flogged = True
                        try:
                            pg = m.pregate_track or []
                            # pregate tuple = (ttr, norm_z60, cvd_z, raw_btc_px, pm_mid); idx 2 = cvd_z, 3 = btc px
                            _cvd = [p[2] for p in pg if len(p) > 2]
                            _btc = [p[3] for p in pg if len(p) > 3]
                            def _std(xs):
                                if len(xs) < 2: return None
                                mu = sum(xs) / len(xs)
                                return round((sum((x - mu) ** 2 for x in xs) / len(xs)) ** 0.5, 4)
                            self._flog.log({
                                "mid": m.mid,
                                "resolution_ts": m.resolution_ts,
                                "utc_hour": time.gmtime(m.resolution_ts).tm_hour if m.resolution_ts else None,
                                "winner": m.winner_side.value if m.winner_side else None,
                                "pnl": m.pnl if m.pnl is not None else 0.0,
                                "salvage": round(m.salvage, 3) if m.salvage is not None else None,
                                "norm_z60_at_unhedge": m.norm_z60_at_unhedge,
                                "norm_obi_at_unhedge": m.norm_obi_at_unhedge,
                                "ttr_at_unhedge": m.ttr_at_unhedge,
                                "umbrella_sigma_min": (round(m._usigma_min, 4) if m._usigma_min is not None else None),
                                "umbrella_at_unhedge": m.umbrella_at_unhedge,
                                "terminal_pin_distance": m.terminal_pin_distance,
                                "pregate_secs": (round(pg[0][0] - pg[-1][0], 1) if len(pg) > 1 else 0),
                                "pre_cvd_std": _std(_cvd),
                                "pre_cvd_delta": (round(_cvd[-1] - _cvd[0], 2) if len(_cvd) > 1 else None),
                                "pre_btc_var_bps2": (_std([b / _btc[0] * 1e4 for b in _btc]) if len(_btc) > 1 and _btc[0] else None),
                                "lowest_held_px": m.lowest_held_px,
                            })
                        except Exception as _e:
                            log.debug("[flog] skipped %s: %s", getattr(m, "mid", "?"), _e)
            # [v7.32 UNLIMITED LEDGER] cap raised 15 -> 5000 so the downloaded telemetry retains the
            # FULL session of every processed market (obs calibration fields are per-row; the old 15-cap
            # left only the last ~75min, which blinded the RUN 4 sensor-separation analysis). Still memory-
            # safe: 5000 rows ~= a multi-day run. Observation-only; no decision reads this list.
            self._settled_ledger = self._settled_ledger[:5000]
            GLOBAL["settled_ledger"] = self._settled_ledger
            GLOBAL["uptime_s"] = int(time.time() - START_TS)
            
            def _proj_pnl(m):
                if m.status not in ("HEDGED", "UNBALANCED", "FLAT") or m.pnl is not None or not m.winner_side: return 0.0
                win_sh = m.yes_filled if m.winner_side == Side.YES else m.no_filled
                return (m.salvage + (win_sh * 1.0)) - m.spent_usd
            GLOBAL["pending_pnl"] = round(sum(_proj_pnl(m) for m in self.markets.values()), 3)
            GLOBAL["cash"] = round(GLOBAL["cash"], 3)

# ============================================================ DRIVERS
class SimDriver:
    def __init__(self, orch: OmniOrchestrator):
        self.o = orch; self.vt = 0.0
        for i in range(CFG.sim_markets):
            m = Market(mid=f"BTC-5m-{i+1:02d}", yes_token=f"Y{i}", no_token=f"N{i}", resolution_ts=3900 + i * 90)
            self.o.markets[m.mid] = m

    def _books(self, yes_mid):
        yb = [(yes_mid-0.01, 120.0)]; ya = [(yes_mid+0.01, 120.0)]
        no_mid = 1-yes_mid
        nb = [(no_mid-0.01, 60.0)]; na = [(no_mid+0.01, 120.0)]
        return yb, ya, nb, na

    async def run(self):
        threading.Thread(target=run_server, daemon=True).start()
        log.info("BOOT MINT-MACHINE %s mode=%s source=sim markets=%d", VERSION, CFG.mode, CFG.sim_markets)
        step = 5.0
        while self.vt < 4500:
            self.vt += step
            self.o.feed.price += random.uniform(-2, 2)
            self.o.feed.obi = random.uniform(-0.8, 0.8)
            self.o.engine.ofi_ema = random.uniform(-3, 3)
            self.o.feed.ask_depth_5 = random.uniform(10, 500)
            self.o.feed.bid_depth_5 = random.uniform(10, 500)
            self.o.engine.update_cvd(self.vt, random.gauss(0, 0.6), random.gauss(0, 1))
            for m in self.o.markets.values():
                ttr = m.ttr(self.vt)
                yb, ya, nb, na = self._books(0.50 if ttr > 60 else 0.90)
                m.spark.append({"yes": yb[0][0], "no": nb[0][0], "t": time.time()})
                if len(m.spark) > 300: del m.spark[:-300]
                await self.o.evaluate_tick(m, self.vt, yb, ya, nb, na)
                if ttr <= 0 and m.audit == "open":
                    if m.status in ("HEDGED", "UNBALANCED", "FLAT"):
                        self.o.audit(m, Side.YES if yb[0][0] >= nb[0][0] else Side.NO)
                    else:
                        self.o.audit(m, None)
            self.o.mirror(self.vt)
            await asyncio.sleep(step / CFG.sim_speed)

class LiveDriver:
    def __init__(self, orch: OmniOrchestrator):
        self.o = orch; self.feed = orch.feed
        self.tok2leg: Dict[str, Tuple[str, Side]] = {}
        self._last_hb = 0.0; self._last_usdc = 0.0
        self._oracle_tasks: set = set()   # hold refs so in-flight verify_oracle tasks aren't GC'd

    def _ensure_market(self, d: dict):
        if d["mid"] in self.o.markets: return
        m = Market(mid=d["mid"], yes_token=d["yes_token"], no_token=d["no_token"], resolution_ts=d["resolution_ts"])
        m.condition_id = d.get("condition_id", "")
        self.o.markets[d["mid"]] = m
        self.tok2leg[d["yes_token"]] = (d["mid"], Side.YES)
        self.tok2leg[d["no_token"]] = (d["mid"], Side.NO)

    async def verify_oracle(self, m: Market):
        # [v7.31] Polymarket is the SETTLEMENT AUTHORITY. Poll Gamma with a robust parse; if it hasn't
        # resolved within oracle_timeout_s past expiry, guillotine on the Binance spot FROZEN at TTR=0.
        log.info(f"[oracle] {m.mid} AWAITING_ORACLE. Polymarket authority; {CFG.oracle_timeout_s}s -> Binance guillotine.")
        start_wait = time.time()
        while m.status == "AWAITING_ORACLE":
            if time.time() - start_wait > CFG.oracle_timeout_s:
                close_mark = getattr(m, "_close_mark", 0.0) or self.feed.price
                start_px   = getattr(m, "_start_price", 0.0) or close_mark
                forced = Side.YES if (start_px and close_mark and close_mark >= start_px) else (Side.NO if start_px else None)
                log.warning(f"[oracle] {m.mid} PM unresolved >{CFG.oracle_timeout_s}s -> BINANCE guillotine "
                            f"(close@TTR0={close_mark} vs open={start_px}) Winner: {forced.value if forced else 'None'}")
                self.o.audit(m, forced)
                return
            try:
                official = await self._poll_polymarket(m)
                if official:
                    log.info(f"[oracle] {m.mid} resolved by Polymarket (authority). Winner: {official.value}")
                    self.o.audit(m, official)
                    return
            except Exception as e:
                log.warning(f"[oracle] PM poll error {m.mid}: {e}")
            await asyncio.sleep(3)

    async def _poll_polymarket(self, m: Market) -> Optional[Side]:
        # Robust Gamma parse: winningToken -> outcomePrices+clobTokenIds (winner==1) -> winner label.
        # NOTE: confirm field shapes against a live resolved 5m market on first deploy; the 30s Binance
        # guillotine below guarantees settlement even if a shape here is wrong.
        urls = [f"{GAMMA}/markets?clob_token_ids={m.yes_token}",
                f"{GAMMA}/events?slug={m.mid}",
                f"{GAMMA}/events/slug/{m.mid}"]
        for url in urls:
            d = await http_json(url, 5)
            if not d: continue
            items = d if isinstance(d, list) else [d]
            for it in items:
                if not isinstance(it, dict): continue
                mkts = it.get("markets", [])
                if not mkts and (it.get("conditionId") or it.get("clobTokenIds")): mkts = [it]
                for mkt in mkts:
                    if not isinstance(mkt, dict): continue
                    wt = mkt.get("winningToken") or mkt.get("winningTokenId")
                    if wt and str(wt) == m.yes_token: return Side.YES
                    if wt and str(wt) == m.no_token:  return Side.NO
                    prices = _as_list(mkt.get("outcomePrices")); toks = _as_list(mkt.get("clobTokenIds"))
                    if prices and toks and len(prices) == len(toks):
                        for tk, pr in zip(toks, prices):
                            try: pv = float(pr)
                            except (TypeError, ValueError): continue
                            if pv >= 0.99:
                                if str(tk) == m.yes_token: return Side.YES
                                if str(tk) == m.no_token:  return Side.NO
                    resolved = (str(mkt.get("resolved","")).lower()=="true"
                                or str(mkt.get("closed","")).lower()=="true"
                                or str(mkt.get("umaResolutionStatus","")).lower() in ("resolved","settled"))
                    if resolved:
                        wv = str(mkt.get("winner","")).upper()
                        if "YES" in wv or "UP" in wv: return Side.YES
                        if "NO" in wv or "DOWN" in wv: return Side.NO
        return None

    async def run(self):
        threading.Thread(target=run_server, daemon=True).start()
        log.info("BOOT MINT-MACHINE %s build=%s mode=%s variant=%s pair_shares=%s ride_winners=%s "
                 "salvage=(bid<=%.2f AND ttr<=%.0fs)", VERSION, BUILD_STAMP, CFG.mode, CFG.variant,
                 CFG.pair_shares, CFG.ride_winners, CFG.salvage_bid_max, CFG.salvage_ttr_s)
        if CFG.mode == "live":
            self.o.exe.connect()
            # [mint v0.1] a mint machine that cannot mint must not run live.
            if not MINT.connect():
                log.error("[mint] FATAL: MintEngine connect failed in live mode"); sys.exit(1)
            
        asyncio.ensure_future(self.feed.binance_stream(self.o.engine))
        asyncio.ensure_future(self.feed.binance_futures_stream())   # [v7.30] liquidations
        asyncio.ensure_future(self.feed.poly_stream([]))
        self.o._grid.start(self.feed, self.o.engine)   # [grid] 1Hz continuous Binance grid sampler (obs-only)
        await self.o.diag.run("boot", self.feed.ws_age(), False, self.o.markets)
        
        last_discover = 0.0
        tape_seen = 0   # [v7.31 hb] cumulative poly tape prints drained into on_trade
        while True:
            now = time.time()
            if now - last_discover > 30:
                for d in await self.feed.discover(): self._ensure_market(d)
                await self.feed.resubscribe(list(self.tok2leg.keys()))
                last_discover = now
                
            while not self.feed.trades.empty():
                tid, side, price, size = await self.feed.trades.get()
                tape_seen += 1
                leg = self.tok2leg.get(tid)
                if leg:
                    m = self.o.markets.get(leg[0])
                    if m: self.o.on_trade(m, leg[1], price, m.ttr(now))

            pbook = 0   # [v7.31 hb] markets with a live poly book this cycle
            for m in list(self.o.markets.values()):
                ttr = m.ttr(now)
                if ttr < -CFG.prune_after_s and m.audit != "open":
                    self.o.markets.pop(m.mid, None)
                    for t, lg in list(self.tok2leg.items()):
                        if lg[0] == m.mid: self.tok2leg.pop(t, None)
                    continue
                    
                yb, ya = self.feed.book_levels(m.yes_token)
                nb, na = self.feed.book_levels(m.no_token)
                if yb or nb: pbook += 1
                yes_v = yb[0][0] if yb else (m.spark[-1]["yes"] if m.spark else 0.5)
                no_v = nb[0][0] if nb else (m.spark[-1]["no"] if m.spark else 0.5)
                m.spark.append({"yes": yes_v, "no": no_v, "t": time.time()})
                if len(m.spark) > 300: del m.spark[:-300]
                
                if regime_for(ttr) == Regime.ACTIVE and not getattr(m, "_start_price", 0): m._start_price = self.feed.price
                if ttr <= 0 and not getattr(m, "_close_mark", 0):
                    m._close_mark = self.feed.price   # [v7.31] freeze Binance spot @TTR=0
                    # [telemetry-ledger] signed $ distance to the strike line at expiry (observation-only):
                    # close_mark - start_price; >0 = settled above strike. Records how close each market
                    # pinned to its boundary, to study terminal "pin risk". Feeds nothing.
                    if m._start_price:
                        m.terminal_pin_distance = round(m._close_mark - m._start_price, 2)
                await self.o.evaluate_tick(m, now, yb, ya, nb, na)
                
                # [FIX v7.26.1] Exclude AWAITING_ORACLE: once verify_oracle owns the market, the main
                # loop must not also call audit() on it. Without this guard the very next tick fell to
                # the `else: audit(m, None)` branch (AWAITING_ORACLE isn't in the live-status set),
                # prematurely closing the market, corrupting the settled ledger, and letting it be
                # pruned mid-poll.
                if ttr <= 0 and m.audit == "open" and m.status != "AWAITING_ORACLE":
                    if m.status in ("HEDGED", "UNBALANCED", "FLAT"):
                        m.status = "AWAITING_ORACLE"
                        m.gate["state"] = "AWAITING_ORACLE"
                        t = asyncio.ensure_future(self.verify_oracle(m))
                        self._oracle_tasks.add(t); t.add_done_callback(self._oracle_tasks.discard)
                    else:
                        self.o.audit(m, None)

            any_live = any(regime_for(m.ttr(now)) == Regime.ACTIVE for m in self.o.markets.values())
            if now - GLOBAL.get("_diag_real_ts", 0) > CFG.diag_period_s:
                GLOBAL["_diag_real_ts"] = now
                await self.o.diag.run("heartbeat", self.feed.ws_age(), any_live, self.o.markets)
                _st = {}
                for _m in self.o.markets.values(): _st[_m.status] = _st.get(_m.status, 0) + 1
                _rungs = sum(1 for _m in self.o.markets.values() if _m.yes_rung > 0 or _m.no_rung > 0)
                log.info("[hb] mkts=%d %s rungs=%d pbook=%d tape=%d ws_age=%.2f poly_age=%.2f px=%.0f umb=%.2f",
                         len(self.o.markets), _st, _rungs, pbook, tape_seen,
                         self.feed.ws_age(), self.feed.poly_ws_age(), self.feed.price, self.o.engine.umbrella_score())
                
            self.o.mirror(now)
            if now - self._last_usdc > 30:
                self._last_usdc = now
                _bal = await asyncio.get_event_loop().run_in_executor(None, fetch_usdc_balance)
                _meta = await asyncio.get_event_loop().run_in_executor(None, fetch_wallet_meta)
                with LOCK:
                    GLOBAL["wallet_usdc"] = _bal
                    GLOBAL["wallet_addr"] = _meta["addr"]; GLOBAL["wallet_pol"] = _meta["pol"]; GLOBAL["wallet_sig"] = _meta["sig_type"]
            await asyncio.sleep(1)

# ============================================================ SERVER & ENTRY
def load_dashboard() -> str:
    p = os.path.join(HERE, "dashboard.html")
    return open(p).read() if os.path.exists(p) else "<h1>dashboard.html not found</h1>"

# ============================================================ DATA VOLUME (telemetry/trades archives)
# Server-side snapshot persistence + safe purge. Entirely gated on CFG.data_dir being set. NONE of this
# touches the live in-memory GLOBAL/TRADELOG the bot trades from — it only writes/deletes DISK ARCHIVES.
# Strict filename whitelist: we only ever create, list, or delete files matching this exact pattern.
DATA_FILE_RE = re.compile(r"^amsa_(telemetry|trades)_[0-9A-Za-z._-]+\.json$")

def data_dir_path(create: bool = False) -> Optional[str]:
    """Realpath of DATA_DIR, or None if unset/unavailable. Creates it only when create=True."""
    if not CFG.data_dir:
        return None
    d = os.path.realpath(CFG.data_dir)
    if create:
        try:
            os.makedirs(d, exist_ok=True)
        except OSError as e:
            log.warning("[data] cannot create DATA_DIR %s: %s", d, e)
            return None
    return d if os.path.isdir(d) else None

def _scan_data_files(d: str):
    """List matching archive files in d as (fullpath, name, size, mtime). Pattern-filtered."""
    out = []
    try:
        names = os.listdir(d)
    except OSError:
        return out
    for name in names:
        if not DATA_FILE_RE.match(name):
            continue
        full = os.path.join(d, name)
        if not os.path.isfile(full):
            continue
        try:
            st = os.stat(full)
        except OSError:
            continue
        out.append((full, name, st.st_size, st.st_mtime))
    return out

def list_data_files():
    """Newest-first list of archive files for the API: [{name, size, mtime}]."""
    d = data_dir_path()
    if not d:
        return []
    rows = sorted(_scan_data_files(d), key=lambda x: x[3], reverse=True)
    return [{"name": n, "size": s,
             "mtime": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(mt))}
            for _, n, s, mt in rows]

def save_snapshot() -> Optional[Tuple[str, str]]:
    """Write the current telemetry + trades snapshot to DATA_DIR (atomic). No-op if DATA_DIR unset."""
    d = data_dir_path(create=True)
    if not d:
        return None
    ts = time.strftime("%Y-%m-%d_%H%M%SZ", time.gmtime())
    tname, xname = f"amsa_telemetry_{ts}.json", f"amsa_trades_{ts}.json"
    with LOCK:
        g_payload = json.dumps(GLOBAL)
        t_payload = json.dumps(TRADELOG)
    for name, payload in ((tname, g_payload), (xname, t_payload)):
        try:
            tmp = os.path.join(d, name + ".tmp")
            with open(tmp, "w") as f:
                f.write(payload)
            os.replace(tmp, os.path.join(d, name))
        except OSError as e:
            log.warning("[data] snapshot write failed for %s: %s", name, e)
            return None
    log.info("[data] snapshot saved -> %s + %s (%d B telemetry, %d B trades)",
             tname, xname, len(g_payload), len(t_payload))
    return tname, xname

def purge_data_files(keep: int):
    """Delete archive files, KEEPING the most-recent `keep` PER TYPE. Returns (deleted, freed_bytes, kept).

    Safety: keep is floored to 1 (the freshest/live snapshot per type is never removed); every victim is
    realpath-verified to live inside DATA_DIR and to match the strict filename whitelist before unlink.
    """
    d = data_dir_path()
    if not d:
        return 0, 0, 0
    keep = max(1, int(keep))
    buckets = {"telemetry": [], "trades": []}
    for full, name, size, mt in _scan_data_files(d):
        kind = "telemetry" if "_telemetry_" in name else "trades"
        buckets[kind].append((full, name, size, mt))
    deleted = freed = kept = 0
    for kind, lst in buckets.items():
        lst.sort(key=lambda x: x[3], reverse=True)   # newest first
        kept += len(lst[:keep])
        for full, name, size, _ in lst[keep:]:
            rp = os.path.realpath(full)
            if not (rp == os.path.join(d, os.path.basename(rp)) and rp.startswith(d + os.sep)):
                continue   # traversal / outside DATA_DIR -> refuse
            if not DATA_FILE_RE.match(os.path.basename(rp)):
                continue   # not one of our archives -> refuse
            try:
                os.remove(rp)
                deleted += 1
                freed += size
            except OSError as e:
                log.warning("[data] purge could not remove %s: %s", name, e)
    if deleted:
        log.warning("[data] PURGE removed %d archive(s), freed %d B, kept %d most-recent per type",
                    deleted, freed, kept)
    return deleted, freed, kept

def data_autosave_loop():
    """Background daemon: periodic snapshot to the data volume. Started only when DATA_DIR is set."""
    if not CFG.data_dir:
        return
    time.sleep(min(60, max(5, CFG.data_snapshot_s // 10)))   # one early snapshot shortly after boot
    while True:
        try:
            save_snapshot()
        except Exception as e:
            log.warning("[data] autosave error: %s", e)
        time.sleep(max(60, CFG.data_snapshot_s))

# [v7.37] keys whose per-market values are heavy sample arrays the LIVE dashboard never renders.
# They are kept verbatim in the /api/telemetry DOWNLOAD (full GLOBAL) — only the 1Hz /api live
# poll is slimmed, so the settled-de-hedge export the repricing-lag analysis needs loses nothing.
_LIVE_LEDGER_DROP = ("naked_track", "pregate_track")

def _slim_global_for_live():
    """Shallow copy of GLOBAL with the heavy per-market sample arrays stripped from settled_ledger.
    ~5x smaller payload; everything the dashboard reads (summary fields, last_trades, markets) stays."""
    g = dict(GLOBAL)
    led = g.get("settled_ledger")
    if isinstance(led, list):
        slim = []
        for r in led:
            if isinstance(r, dict) and any(k in r for k in _LIVE_LEDGER_DROP):
                r = {k: v for k, v in r.items() if k not in _LIVE_LEDGER_DROP}
            slim.append(r)
        g["settled_ledger"] = slim
    return g

def _newest_archive(d, kind):
    """Newest (fullpath, name) of a given kind ('telemetry'|'trades') in DATA_DIR, or (None, None)."""
    cands = [(full, name, mt) for (full, name, _sz, mt) in _scan_data_files(d)
             if ("_%s_" % kind) in name]
    if not cands:
        return None, None
    full, name, _ = max(cands, key=lambda x: x[2])
    return full, name

def restore_from_disk(orch) -> bool:
    """[v7.38] On boot, rehydrate the SETTLED ledger + PnL counters (and TRADELOG) from the most-recent
    DATA_DIR snapshot, so a Railway redeploy/restart does not zero the history. No-op when DATA_DIR unset.

    Restores ONLY closed/settled state: the settled_ledger rows, the realized PnL + win/loss/flat counters,
    and the cash balance. It deliberately does NOT restore live in-flight markets (GLOBAL['markets']) or
    last_trades — those are stale after a restart and the bot rediscovers markets fresh. Dedup-by-mid at
    settlement (the existing ledger guard) means a restored historical market can never be re-counted.
    Fails SOFT: any missing/corrupt archive logs a warning and leaves the clean-boot state intact."""
    d = data_dir_path()
    if not d:
        return False
    # --- settled ledger + counters from newest telemetry archive ---
    tfull, tname = _newest_archive(d, "telemetry")
    restored_rows = 0
    if tfull:
        try:
            with open(tfull) as f:
                snap = json.load(f)
            led = snap.get("settled_ledger")
            if isinstance(led, list) and led:
                if not hasattr(orch, "_settled_ledger"):
                    orch._settled_ledger = []
                # seed the orchestrator's OWN list (GLOBAL is mirrored from it each tick, so seeding
                # only GLOBAL would be clobbered on the first settlement). Cap to the same 5000 bound.
                orch._settled_ledger = list(led)[:5000]
                with LOCK:
                    GLOBAL["settled_ledger"] = orch._settled_ledger
                    for k in ("realized_pnl", "wins", "losses", "flat", "cash"):
                        if k in snap:
                            GLOBAL[k] = snap[k]
                restored_rows = len(orch._settled_ledger)
        except (OSError, ValueError) as e:
            log.warning("[data] restore: could not read telemetry archive %s: %s", tname, e)
    # --- trade log from newest trades archive (so /api/trades keeps history; capped 5000) ---
    xfull, xname = _newest_archive(d, "trades")
    restored_trades = 0
    if xfull:
        try:
            with open(xfull) as f:
                tl = json.load(f)
            if isinstance(tl, list) and tl:
                with LOCK:
                    TRADELOG[:] = list(tl)[-5000:]
                restored_trades = len(TRADELOG)
        except (OSError, ValueError) as e:
            log.warning("[data] restore: could not read trades archive %s: %s", xname, e)
    if restored_rows or restored_trades:
        with LOCK:
            rp = GLOBAL.get("realized_pnl", 0.0); w = GLOBAL.get("wins", 0); l = GLOBAL.get("losses", 0)
        log.info("[data] RESTORED %d ledger row(s) + %d trade(s) from disk "
                 "(realized_pnl %.2f, %dW/%dL) — history survives the restart",
                 restored_rows, restored_trades, rp, w, l)
        return True
    log.info("[data] restore: no prior snapshot found in DATA_DIR (clean start)")
    return False

def run_server():
    if CFG.data_dir:
        threading.Thread(target=data_autosave_loop, daemon=True).start()
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a): pass
        def _safe_write(self, b):
            # a client (browser tab / Railway healthcheck) hanging up mid-stream is normal, not an error
            try:
                self.wfile.write(b)
            except (BrokenPipeError, ConnectionResetError):
                pass
        def _json(self, code, obj):
            body = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self._safe_write(body)
        def do_GET(self):
            if self.path == "/api/trades":
                with LOCK:
                    self.send_response(200)
                    self.send_header("Content-Disposition", 'attachment; filename="amsa_trades.json"')
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self._safe_write(json.dumps(TRADELOG).encode())
            elif self.path == "/api/telemetry":
                with LOCK:
                    self.send_response(200)
                    self.send_header("Content-Disposition", 'attachment; filename="amsa_telemetry.json"')
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self._safe_write(json.dumps(GLOBAL).encode())
            elif self.path == "/api/data":
                # [v7.32] list the persisted archive files on the data volume (for the Purge dialog)
                self._json(200, {
                    "enabled": bool(CFG.data_dir),
                    "data_dir": CFG.data_dir or None,
                    "keep": CFG.purge_keep,
                    "snapshot_s": CFG.data_snapshot_s,
                    "files": list_data_files(),
                })
            elif self.path.startswith("/api/data/download"):
                # [data-collection] stream a collected file: ?f=features|grid|backfill (newest primary file)
                import glob as _glob
                from urllib.parse import urlparse as _up, parse_qs as _pq
                which = (_pq(_up(self.path).query).get("f", ["features"])[0])
                base = {"features": "amsa_features.csv", "grid": "binance_grid.csv",
                        "backfill": "backfill.parquet"}.get(which)
                dd = CFG.data_dir or "."
                if not base:
                    return self._json(400, {"error": "f must be features|grid|backfill"})
                path = os.path.join(dd, base)
                if not os.path.exists(path):
                    return self._json(404, {"error": f"{base} not found (DATA_DIR set & data collected?)"})
                try:
                    with open(path, "rb") as _f: data = _f.read()
                except Exception as e:
                    return self._json(500, {"error": str(e)})
                self.send_response(200)
                self.send_header("Content-Disposition", f'attachment; filename="{base}"')
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self._safe_write(data)
            elif self.path == "/api/data/stats":
                # [data-collection] rows/size/rotation per collected file + backfill job status
                import glob as _glob
                dd = CFG.data_dir or "."
                def _stat(base):
                    stem, ext = os.path.splitext(base)
                    files = ([base] if os.path.exists(os.path.join(dd, base)) else []) + \
                            [os.path.basename(p) for p in _glob.glob(os.path.join(dd, f"{stem}_*{ext}"))]
                    rows = 0
                    for fn in files:
                        p = os.path.join(dd, fn)
                        if fn.endswith(".csv"):
                            try:
                                with open(p) as f: rows += max(0, sum(1 for _ in f) - 1)
                            except Exception: pass
                    size = sum(os.path.getsize(os.path.join(dd, fn)) for fn in files
                               if os.path.exists(os.path.join(dd, fn)))
                    return {"files": len(files), "rows": rows, "mb": round(size / 1e6, 2)}
                bf = os.path.join(dd, "backfill.parquet")
                self._json(200, {
                    "features": _stat("amsa_features.csv"),
                    "grid": _stat("binance_grid.csv"),
                    "backfill": {"exists": os.path.exists(bf),
                                 "mb": round(os.path.getsize(bf) / 1e6, 2) if os.path.exists(bf) else 0},
                    "backfill_job": getattr(ORCH, "_backfill_state", {"msg": "n/a"}),
                })
            elif self.path.startswith("/api"):
                with LOCK:
                    body = json.dumps(_slim_global_for_live()).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self._safe_write(body)
            else:
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.end_headers()
                self._safe_write(load_dashboard().encode())
        def do_POST(self):
            # [v0.1.2] LIVE TOGGLE — all rules live in try_set_mode() (token, flat-only, verified connects).
            if self.path == "/api/mode":
                try:
                    n = int(self.headers.get("Content-Length", 0) or 0)
                    body = json.loads(self.rfile.read(n) or b"{}") if n else {}
                except Exception:
                    return self._json(400, {"error": "invalid request body (expected JSON)"})
                code, payload = try_set_mode(str(body.get("mode", "")), str(body.get("token", "")))
                return self._json(code, payload)
            # [v7.32] purge old data-volume archives. POST-only + confirm flag + optional token.
            # Deletes DISK ARCHIVES ONLY (keeps the most-recent N per type); never touches live memory.
            if self.path == "/api/data/purge":
                try:
                    n = int(self.headers.get("Content-Length", 0) or 0)
                    body = json.loads(self.rfile.read(n) or b"{}") if n else {}
                except Exception:
                    return self._json(400, {"error": "invalid request body (expected JSON)"})
                if not CFG.data_dir:
                    return self._json(400, {"error": "DATA_DIR not configured; no archive volume to purge"})
                if body.get("confirm") is not True:
                    return self._json(400, {"error": 'purge requires {"confirm": true}'})
                keep = max(1, int(body.get("keep", CFG.purge_keep)))
                deleted, freed, kept = purge_data_files(keep)
                return self._json(200, {"deleted": deleted, "freed_bytes": freed,
                                        "kept": kept, "files": list_data_files()})
            if self.path == "/api/data/backfill":
                # [data-collection] trigger the one-shot 3-month historical pull on a worker thread
                try:
                    n = int(self.headers.get("Content-Length", 0) or 0)
                    body = json.loads(self.rfile.read(n) or b"{}") if n else {}
                except Exception:
                    return self._json(400, {"error": "invalid request body (expected JSON)"})
                if not CFG.data_dir:
                    return self._json(400, {"error": "DATA_DIR not configured; nowhere to write backfill.parquet"})
                if ORCH is None:
                    return self._json(503, {"error": "orchestrator not ready"})
                months = max(1, int(body.get("months", 3)))
                # [data-collection] optional explicit ISO window for a cheap smoke test, e.g.
                # {"start":"2026-06-30","end":"2026-07-01"} -> ~1 day (~288 markets). When BOTH are set they
                # override months (build() branches on start/end). Pick a fully-past UTC day so all resolved.
                start = body.get("start"); end = body.get("end")
                from datetime import datetime as _dt
                for _d in (start, end):
                    if _d is not None:
                        try: _dt.fromisoformat(_d)
                        except Exception:
                            return self._json(400, {"error": f"bad ISO date {_d!r} (use YYYY-MM-DD)"})
                st = ORCH._backfill_state
                if st.get("running"):
                    return self._json(409, {"error": "backfill already running", "job": st})
                span = f"{start}..{end}" if (start and end) else f"{months}mo"
                ORCH._backfill_state = {"running": True, "pct": 0, "rows": 0, "msg": f"starting ({span})"}
                threading.Thread(target=_run_backfill_thread, args=(months, start, end), daemon=True).start()
                return self._json(200, {"ok": True, "msg": f"backfill started ({span})"})
            self._json(404, {"error": "not found"})
    srv = ThreadingHTTPServer(("0.0.0.0", CFG.port), H)
    srv.daemon_threads = True
    srv.serve_forever()

ORCH = None   # [data-collection] module handle to the live orchestrator (for the HTTP data endpoints)

def _run_backfill_thread(months: int, start=None, end=None):
    # [data-collection] runs historical_backfill.build() in a plain thread -> ZERO impact on the async
    # trading loop. Writes backfill.parquet to DATA_DIR. Observation-only; touches no execution state.
    # start/end (ISO dates) override months when both are set -> the 1-day smoke-test path.
    st = ORCH._backfill_state if ORCH is not None else {}
    try:
        class _A: pass
        a = _A(); a.months = months; a.start = start; a.end = end
        a.symbol = os.environ.get("BACKFILL_SYMBOL", "BTCUSDT"); a.source = "api"
        a.out = os.path.join(CFG.data_dir or ".", "backfill.parquet")
        historical_backfill.build(a)
        st.update(running=False, pct=100, msg=f"done -> {os.path.basename(a.out)}")
    except Exception as e:
        st.update(running=False, msg=f"error: {e}")

async def amain():
    global ORCH
    orch = OmniOrchestrator()
    globals()["ORCH"] = orch   # [v0.1.2] expose to the mode-toggle endpoint
    ORCH = orch               # [data-collection] publish for the HTTP data endpoints
    restore_from_disk(orch)   # [v7.38] rehydrate settled ledger + PnL before serving
    if CFG.data_source == "sim": await SimDriver(orch).run()
    else: await LiveDriver(orch).run()

if __name__ == "__main__":
    try: asyncio.run(amain())
    except KeyboardInterrupt: log.info("shutdown")