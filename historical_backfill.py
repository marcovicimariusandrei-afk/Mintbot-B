#!/usr/bin/env python3
"""
historical_backfill.py  —  STANDALONE (NOT part of the live loop; does NOT run in the sandbox).

Reconstructs a 3-month research dataset for the AMSA / BTC-5m-updown entry-signal analysis:

  BINANCE side (fully recoverable historically):
    - per 5-minute market window, the pre-trigger CVD path, volume, and 5-min price variance
    - reconstructed the SAME way the live bot builds CVD: signed aggTrade flow (buyer-maker => sell)

  POLYMARKET side (only PARTIALLY recoverable historically — see LIMITATIONS):
    - which btc-updown-5m markets existed and WHICH SIDE WON (Gamma resolutions)
    - entry reference prices IF present on the market object (often absent for expired 5m markets)

  It CANNOT reconstruct the PM order-book microstructure (leg-bid path, spreads, salvage). That data
  is not served historically by Polymarket and only exists in FORWARD-logged telemetry. So this file
  answers "did the CVD trigger predict the winner", NOT "which de-hedges were toxic". (Full note at bottom.)

OUTPUT: one flat row per matched 5-minute market, Pandas/Parquet-ready:
    open_epoch, close_epoch, market_slug, condition_id, winner,
    cvd_at_trigger, cvd_pre5m_start, cvd_delta_5m, cvd_std_5m, cvd_slope_5m,
    ret_5m_bps, price_var_5m_bps2, vol_5m_base, buy_frac_5m, n_trades_5m,
    utc_hour, resolved

USAGE (in an environment WITH Binance + Polymarket egress; this does NOT run in the sandbox):
    pip install requests pandas pyarrow
    python3 historical_backfill.py --months 3 --symbol BTCUSDT --out backfill.parquet
    python3 historical_backfill.py --start 2026-04-01 --end 2026-07-01 --out backfill.csv
    python3 historical_backfill.py --selftest        # offline logic check, no network

DESIGN NOTES
  - Binance aggTrades over 3 months is large. Rather than 3 months of contiguous 1s klines (~7.9M rows),
    this pulls trade-level aggTrades ONLY inside each 5-min window (+ the 5-min pre-window), which is the
    only span the features need. Use --source vision to instead consume Binance's monthly CSV dumps
    (data.binance.vision) which is far cheaper for a full 3-month pull — see fetch_aggtrades_vision().
  - Everything is checkpointed to <out>.progress.json so a rate-limit / crash resumes without re-pulling.
"""
import argparse, json, os, sys, time, csv, math, io, zipfile
from datetime import datetime, timezone, timedelta
from collections import defaultdict

GAMMA   = "https://gamma-api.polymarket.com"
BINANCE = "https://api.binance.com"
AGG     = "/api/v3/aggTrades"          # spot aggregated trades (matches the live bot's spot CVD feed)
VISION  = "https://data.binance.vision/data/spot/monthly/aggTrades"  # bulk CSV dumps (cheapest for 3mo)
AGG_LIMIT = 1000                       # Binance hard cap per aggTrades page
WINDOW_S  = 300                        # 5-minute market
PRE_S     = 300                        # how much pre-trigger history to reconstruct (your 3-5 min chop window)


# ============================================================ HTTP helper (requests, with retry/backoff)
def _get(url, params=None, tries=6, base_sleep=0.25):
    try:
        import requests
    except ImportError:
        raise RuntimeError("pip install requests  (run outside the sandbox)")
    if not hasattr(_get, "s"):
        _get.s = requests.Session()
    for i in range(tries):
        try:
            r = _get.s.get(url, params=params, timeout=20)
            if r.status_code == 429:            # rate limited -> exponential backoff on Retry-After
                wait = float(r.headers.get("Retry-After", base_sleep * (2 ** i)))
                time.sleep(min(wait, 30)); continue
            r.raise_for_status()
            return r.json()
        except Exception as e:
            if i == tries - 1:
                raise RuntimeError(f"GET {url} failed after {tries}: {e}")
            time.sleep(base_sleep * (2 ** i))


# ============================================================ Binance aggTrades (windowed, API path)
def fetch_aggtrades_window(symbol, start_ms, end_ms, sleep=0.10):
    """All aggTrades in [start_ms, end_ms). Each: (ts_ms, price, qty, is_buyer_maker).
    Paginates by fromId is unreliable across time; we page by startTime and advance past the last ts."""
    out = []
    cur = start_ms
    guard = 0
    while cur < end_ms:
        guard += 1
        if guard > 5000:
            raise RuntimeError("aggTrades pagination runaway — check window bounds")
        page = _get(BINANCE + AGG, {"symbol": symbol, "startTime": cur,
                                    "endTime": min(cur + 60_000, end_ms), "limit": AGG_LIMIT})
        if not page:
            cur += 60_000                       # empty minute -> skip forward
            continue
        for t in page:
            ts = int(t["T"])
            if ts >= end_ms:
                break
            out.append((ts, float(t["p"]), float(t["q"]), bool(t["m"])))
        last_ts = int(page[-1]["T"])
        cur = last_ts + 1 if last_ts >= cur else cur + 60_000
        time.sleep(sleep)
    return out


# ============================================================ Binance aggTrades (bulk vision dumps)
def fetch_aggtrades_vision(symbol, months, cache_dir="vision_cache"):
    """Download Binance monthly aggTrades CSV zips (data.binance.vision) — the cheap path for a full 3mo pull.
    Yields (ts_ms, price, qty, is_buyer_maker). CSV schema: aggId,price,qty,firstId,lastId,ts,isBuyerMaker,..."""
    os.makedirs(cache_dir, exist_ok=True)
    for y, m in months:
        fn = f"{symbol}-aggTrades-{y}-{m:02d}.zip"
        url = f"{VISION}/{symbol}/{fn}"
        local = os.path.join(cache_dir, fn)
        if not os.path.exists(local):
            import requests
            with requests.get(url, stream=True, timeout=60) as r:
                r.raise_for_status()
                with open(local, "wb") as f:
                    for chunk in r.iter_content(1 << 20):
                        f.write(chunk)
        with zipfile.ZipFile(local) as z:
            with z.open(z.namelist()[0]) as fh:
                for line in io.TextIOWrapper(fh, "utf-8"):
                    c = line.split(",")
                    if not c[0].lstrip("-").isdigit():   # skip a header row if present
                        continue
                    yield (int(c[5]), float(c[1]), float(c[2]), c[6].strip().lower() == "true")


# ============================================================ CVD reconstruction (matches live bot)
def signed_flow(price, qty, is_buyer_maker):
    """Live bot's convention: buyer-maker True => the AGGRESSOR was the SELLER => negative flow.
    CVD is cumulative signed *quote* flow (price*qty), same as feed.cvd += flow on each aggTrade."""
    notional = price * qty
    return -notional if is_buyer_maker else notional


def window_features(trades, trig_ms):
    """trades: list of (ts_ms, price, qty, is_buyer_maker) covering [trig-PRE, trig+WINDOW].
    Builds a running CVD and extracts the pre-trigger features + the in-window realized stats."""
    if not trades:
        return None
    trades.sort()
    cvd = 0.0
    pre_cvd_series = []          # CVD samples in [trig-PRE, trig]
    cvd_at_trig = None
    prices_win, buy_vol, tot_vol, n_win = [], 0.0, 0.0, 0
    win_end = trig_ms + WINDOW_S * 1000
    pre_start = trig_ms - PRE_S * 1000
    for ts, px, qty, bm in trades:
        cvd += signed_flow(px, qty, bm)
        if pre_start <= ts <= trig_ms:
            pre_cvd_series.append(cvd)
        if ts <= trig_ms:
            cvd_at_trig = cvd
        if trig_ms <= ts < win_end:              # in-market realized stats
            prices_win.append(px); tot_vol += qty
            if not bm: buy_vol += qty
            n_win += 1
    if cvd_at_trig is None or len(prices_win) < 2:
        return None
    p0, p1 = prices_win[0], prices_win[-1]
    mean_p = sum(prices_win) / len(prices_win)
    var_bps2 = sum(((p - mean_p) / mean_p * 1e4) ** 2 for p in prices_win) / len(prices_win)
    # pre-window CVD variance / slope = the "chop" proxies you wanted (now over a real 5-min pre-window)
    if len(pre_cvd_series) >= 2:
        m = sum(pre_cvd_series) / len(pre_cvd_series)
        cvd_std = (sum((x - m) ** 2 for x in pre_cvd_series) / len(pre_cvd_series)) ** 0.5
        cvd_slope = (pre_cvd_series[-1] - pre_cvd_series[0])
    else:
        cvd_std = cvd_slope = 0.0
    return dict(
        cvd_at_trigger=round(cvd_at_trig, 1),
        cvd_pre5m_start=round(pre_cvd_series[0], 1) if pre_cvd_series else None,
        cvd_delta_5m=round(cvd_slope, 1),
        cvd_std_5m=round(cvd_std, 1),
        cvd_slope_5m=round(cvd_slope, 1),
        ret_5m_bps=round((p1 - p0) / p0 * 1e4, 2),
        price_var_5m_bps2=round(var_bps2, 2),
        vol_5m_base=round(tot_vol, 4),
        buy_frac_5m=round(buy_vol / tot_vol, 4) if tot_vol else None,
        n_trades_5m=n_win,
    )


# ============================================================ Polymarket resolutions (Gamma)
def _gamma_get_list(params):
    """Call Gamma /markets and normalize to a list. Some deployments return a bare list, others wrap it
    as {'data':[...]} / {'markets':[...]}. Return [] on anything unexpected."""
    r = _get(f"{GAMMA}/markets", params)
    if isinstance(r, list):
        return r
    if isinstance(r, dict):
        for k in ("data", "markets", "results"):
            if isinstance(r.get(k), list):
                return r[k]
    return []


def _parse_winner(mk):
    """Winner from outcomePrices [YES,NO] (tolerates outcome_prices spelling + JSON-string encoding)."""
    op = mk.get("outcomePrices", mk.get("outcome_prices"))
    if isinstance(op, str):
        try: op = json.loads(op)
        except Exception: op = None
    if isinstance(op, list) and len(op) == 2:
        try:
            y, n = float(op[0]), float(op[1])
            return "YES" if y > 0.5 else ("NO" if n > 0.5 else None)
        except Exception:
            return None
    return None


def _slug_open_epoch(slug):
    """5m slugs encode the window-OPEN epoch in the tail (btc-updown-5m-<epoch>); +WINDOW_S = close."""
    tail = slug.rsplit("-", 1)[-1]
    return int(tail) if tail.isdigit() else None


def fetch_btc_5m_markets(start_epoch, end_epoch, slug_prefix="btc-updown-5m"):
    """Enumerate resolved btc-updown-5m markets in [start,end].

    HARDENED for Gamma's deployment-dependent filtering (see LIMITATIONS #3): it still SENDS the server-side
    slug + date filters (harmless when honored), but ALWAYS re-filters client-side by slug_prefix AND by the
    window-open epoch parsed from the slug tail -- so the result stays correct even when the server ignores
    those params and returns everything. On the first page it prints the raw count + the first object's keys
    to stderr, so if the schema differs (outcomePrices vs outcome_prices, conditionId vs condition_id, a
    different slug field, a wrapped response) you SEE it from a 1-day pull instead of guessing.
    Returns [(open_epoch, close_epoch, slug, condition_id, winner)], winner in {YES,NO,None}."""
    out, offset, page_guard, matched = [], 0, 0, 0
    smin = datetime.fromtimestamp(start_epoch, timezone.utc).isoformat()
    smax = datetime.fromtimestamp(end_epoch, timezone.utc).isoformat()
    while True:
        page_guard += 1
        if page_guard > 400:                    # ~200k markets; a 3-month 5m window is only ~26k (~53 pages)
            print("[gamma] page guard hit (400 pages) -> stopping enumeration", file=sys.stderr); break
        page = _gamma_get_list({
            "slug": slug_prefix, "closed": "true", "limit": 500, "offset": offset,
            "start_date_min": smin, "start_date_max": smax,
        })
        if page_guard == 1:
            print(f"[gamma] page1 raw={len(page)} first_obj_keys="
                  f"{sorted(page[0].keys()) if page else []}", file=sys.stderr)
        if not page:
            break
        for mk in page:
            slug = mk.get("slug", "") or ""
            if slug_prefix not in slug:                       # server may ignore the slug filter
                continue
            open_ep = _slug_open_epoch(slug)
            if open_ep is not None and not (start_epoch <= open_ep <= end_epoch):
                continue                                      # server may ignore the date filter
            cond = mk.get("conditionId", mk.get("condition_id"))
            out.append((open_ep, (open_ep + WINDOW_S) if open_ep else None,
                        slug, cond, _parse_winner(mk)))
            matched += 1
        if len(page) < 500:
            break
        offset += 500
    print(f"[gamma] enumerated {matched} matching btc-5m markets across {page_guard} page(s)", file=sys.stderr)
    if matched == 0:
        print("[gamma] ZERO matches -> Gamma slug/date filtering differs on this deployment. Inspect "
              "first_obj_keys above; you may need the CLOB /markets pair or a different slug field.",
              file=sys.stderr)
    return out


# ============================================================ Orchestration
def daterange_months(months):
    now = datetime.now(timezone.utc)
    ms = []
    d = now.replace(day=1)
    for _ in range(months):
        ms.append((d.year, d.month))
        d = (d - timedelta(days=1)).replace(day=1)
    return list(reversed(ms))


def build(args):
    if args.start and args.end:
        start_ep = int(datetime.fromisoformat(args.start).replace(tzinfo=timezone.utc).timestamp())
        end_ep   = int(datetime.fromisoformat(args.end).replace(tzinfo=timezone.utc).timestamp())
    else:
        end_ep = int(time.time())
        start_ep = end_ep - args.months * 30 * 86400

    print(f"[gamma] enumerating btc-updown-5m markets {datetime.utcfromtimestamp(start_ep)} .. "
          f"{datetime.utcfromtimestamp(end_ep)}", file=sys.stderr)
    markets = [m for m in fetch_btc_5m_markets(start_ep, end_ep) if m[0] and m[4] in ("YES", "NO")]
    markets.sort()
    print(f"[gamma] {len(markets)} resolved markets with a clean winner", file=sys.stderr)

    prog_path = args.out + ".progress.json"
    done = {}
    if os.path.exists(prog_path):
        done = {r["market_slug"]: r for r in json.load(open(prog_path))}
        print(f"[resume] {len(done)} markets already built", file=sys.stderr)

    rows = list(done.values())
    for i, (open_ep, close_ep, slug, cond, win) in enumerate(markets):
        if slug in done:
            continue
        trig_ms = open_ep * 1000                       # entry-trigger reference = window open (adjust if needed)
        try:
            trades = fetch_aggtrades_window(args.symbol, trig_ms - PRE_S * 1000, close_ep * 1000)
        except Exception as e:
            print(f"[warn] {slug}: aggTrades failed: {e}", file=sys.stderr); continue
        feats = window_features(trades, trig_ms)
        if not feats:
            continue
        row = dict(open_epoch=open_ep, close_epoch=close_ep, market_slug=slug,
                   condition_id=cond, winner=win, resolved=True,
                   utc_hour=datetime.utcfromtimestamp(open_ep).hour, **feats)
        rows.append(row)
        if i % 25 == 0:
            json.dump(rows, open(prog_path, "w"))
            print(f"[{i}/{len(markets)}] {slug} cvd_trig={feats['cvd_at_trigger']} "
                  f"win={win} ret={feats['ret_5m_bps']}bps", file=sys.stderr)
    json.dump(rows, open(prog_path, "w"))
    _write(rows, args.out)
    print(f"[done] {len(rows)} rows -> {args.out}", file=sys.stderr)


def _write(rows, out):
    if not rows:
        print("[write] no rows", file=sys.stderr); return
    cols = list(rows[0].keys())
    if out.endswith(".parquet"):
        import pandas as pd
        pd.DataFrame(rows)[cols].to_parquet(out, index=False)
    else:
        with open(out, "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=cols); w.writeheader(); w.writerows(rows)


# ============================================================ offline self-test (no network)
def selftest():
    # synthetic aggTrades: steady buys (positive CVD) then a flush
    trig = 1_700_000_000_000
    tr = []
    px = 60000.0
    for s in range(-PRE_S, WINDOW_S):
        ts = trig + s * 1000
        bm = s > 150                     # sellers dominate late -> CVD rolls over
        tr.append((ts, px + s * 0.1, 0.5, bm))
    f = window_features(tr, trig)
    assert f is not None
    assert f["cvd_at_trigger"] != 0
    assert f["n_trades_5m"] > 0
    assert isinstance(f["price_var_5m_bps2"], float)
    # signed_flow convention
    assert signed_flow(100, 1, False) > 0 and signed_flow(100, 1, True) < 0
    print("selftest OK:", f)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--months", type=int, default=3)
    ap.add_argument("--start"); ap.add_argument("--end")
    ap.add_argument("--symbol", default="BTCUSDT")
    ap.add_argument("--source", choices=["api", "vision"], default="api")
    ap.add_argument("--out", default="backfill.csv")
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args()
    if a.selftest:
        selftest()
    else:
        build(a)

# =====================================================================================================
# LIMITATIONS pulling Polymarket data historically (read before trusting the output):
#
# 1. NO HISTORICAL ORDER BOOK. The CLOB (clob.polymarket.com) serves the CURRENT book only. There is no
#    public endpoint for the historical bid/ask or leg-bid time series of a resolved market. Everything
#    the de-hedge/"hold both" analysis needs (leg_bid path, spread, salvage, lowest_held_px, naked_track)
#    is UNRECOVERABLE here. This scraper gives you entry-signal -> winner, not de-hedge toxicity.
#
# 2. GAMMA RESOLUTION ONLY. You get which side won and (sometimes) final outcome prices — not the entry
#    prices you actually paid. For 5m markets, `outcomePrices` on an expired market is the RESOLUTION
#    (1.0 / 0.0), not the mid at your entry time. So yes_px/no_px at entry are NOT historically available.
#
# 3. SLUG ENUMERATION IS DEPLOYMENT-DEPENDENT. Gamma's slug filtering / pagination behavior changes; if the
#    contains-match on `slug` returns nothing, enumerate by date window and filter slugs client-side, or use
#    the CLOB /markets + /markets/{condition_id} pair. Expect to adjust fetch_btc_5m_markets() for the
#    current Gamma schema.
#
# 4. BINANCE CVD IS AN APPROXIMATION OF THE LIVE FEED. The live bot's CVD comes from a continuous spot
#    aggTrade stream with its own rolling window/decay; reconstructed CVD from historical aggTrades will be
#    directionally faithful but not tick-identical (no @forceOrder liquidation overlay, and window edges
#    differ). Good enough for regime/threshold analysis; do NOT expect exact 20k-trigger reproduction.
#
# CONSEQUENCE: use this to study the ENTRY signal (does the CVD trigger predict the winner, by hour, by
# pre-5m variance) across 3 months. The "which de-hedges are toxic" question requires FORWARD-logged
# microstructure (the live logger patch), which is why 3 days of good forward logs can outweigh 3 months
# of backfill for THAT specific question.
# =====================================================================================================
