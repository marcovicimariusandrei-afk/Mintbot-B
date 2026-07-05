#!/usr/bin/env python3
# MINT MACHINE self-audit battery — run from the repo dir: python3 test_mint.py
# 10 cases: mint, abort, ride, salvage, shadows, toggle, pwin/EV, MintEngine, B de-hedge, B orphan.
import asyncio, sys, os; sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import main as M
from main import OmniOrchestrator, Market, Side, CFG, TRADELOG
run=lambda c: asyncio.run(c)
assert CFG.mode=="paper", CFG.mode

class FakeFeed:
    price=60000.0; price_update_ms=1.0; obi=0.0; cvd=0.0
    ask_depth_5=100.0; bid_depth_5=100.0
    burst_usd_signed=0.0
    poly_update_ms={}; poly_book_metrics={}; clock_offsets={}; trades={}
    _grid=None
    def ws_age(s): return 0.0
    def poly_ws_age(s): return 0.0
class FakeEng:
    ofi_ema=0.0
    def umbrella_score(s): return 0.0
    def umbrella_ofi_sigma(s): return 1.0
    def get_z_scores(s): return (0.0,0.0)

def orch():
    o=OmniOrchestrator.__new__(OmniOrchestrator)
    o.feed=FakeFeed(); o.engine=FakeEng(); o.exe=None
    o._pending_unhedge_meta=None
    return o
def mkt(ttr_s, res=2_000_000_000):
    m=Market(mid=f"btc-updown-5m-{res}", yes_token="YT", no_token="NT",
             resolution_ts=float(res), condition_id="0x"+"ab"*32)
    return m, float(res)-ttr_s
YB=[[0.50,60.0]]; NB=[[0.50,60.0]]; YA=[[0.51,60.0]]; NA=[[0.51,60.0]]

print("[1] MINT ENTRY: exact booking + idempotent")
o=orch(); m,now=mkt(200)
run(o.evaluate_tick(m, now, YB,YA,NB,NA))
assert m.status=="HEDGED" and m._minted and m.yes_filled==10 and m.no_filled==10, (m.status,m.yes_filled)
assert m.yes_px==0.50 and m.no_px==0.50 and abs(m.spent_usd-10.00)<1e-9
assert abs(getattr(m,"strike_px",0.0)-60000.0)<1e-6   # [v0.1.3-B] strike captured at mint
mint_rows=[t for t in TRADELOG if t["kind"]=="MINT" and t["mkt"]==m.mid]
assert len(mint_rows)==1 and mint_rows[0]["px"]==1.00 and mint_rows[0]["sh"]==10
run(o.evaluate_tick(m, now+1, YB,YA,NB,NA))
assert m.yes_filled==10 and len([t for t in TRADELOG if t["kind"]=="MINT" and t["mkt"]==m.mid])==1
print("    PASS (10 pairs — allocation floor active; strike stored)")

print("[2] LATE DISCOVERY -> ABORTED, never minted")
o2=orch(); m2,now2=mkt(30, res=2_000_000_300)
run(o2.evaluate_tick(m2, now2, YB,YA,NB,NA))
assert m2.status=="ABORTED" and not getattr(m2,"_minted",False) and m2.audit=="closed"
print("    PASS")

print("[3] WINNER RIDES + audit math")
o3=orch(); m3,now3=mkt(120, res=2_000_000_600)
m3.status="UNBALANCED"; m3._minted=True
m3.yes_filled=5; m3.no_filled=0; m3.yes_px=0.50; m3.spent_usd=5.00; m3.salvage=2.25
run(o3.evaluate_tick(m3, now3, [[0.85,60.0]],YA,[[0.14,60.0]],NA))
assert m3.gate["state"]=="RIDING_WINNER" and m3.yes_filled==5, m3.gate
run(o3.evaluate_tick(m3, float(2_000_000_600)-8, [[0.96,60.0]],YA,[[0.03,60.0]],NA))
assert m3.gate["state"]=="RIDING_WINNER" and m3.yes_filled==5, m3.gate
o3.audit(m3, Side.YES)
assert m3.status=="SETTLED" and abs(m3.pnl-2.25)<1e-9, m3.pnl
print(f"    PASS (pnl {m3.pnl:+.2f})")

print("[4] BEYOND-SALVAGE AND-rule")
def loser(ttr_s, bid, res):
    oo=orch(); mm,nn=mkt(ttr_s, res=res)
    mm.status="UNBALANCED"; mm._minted=True
    mm.yes_filled=5; mm.no_filled=0; mm.yes_px=0.50; mm.spent_usd=5.00
    run(oo.evaluate_tick(mm, nn, [[bid,60.0]],YA,[[0.90,60.0]],NA))
    return mm
a=loser(110, 0.20, 2_000_000_900)   # HIS SCENARIO: line touched at TTR 110 -> HARD SALE, no waiting
assert a.gate["state"]=="SALVAGE_DUMP" and a.yes_filled==0, (a.gate["state"], a.yes_filled)
sda=[t for t in TRADELOG if t["kind"]=="SALVAGE_DUMP" and t["mkt"]==a.mid]
assert len(sda)==1 and abs(sda[0]["px"]-0.19)<1e-9, sda
b=loser(200, 0.25, 2_000_001_200); assert b.gate["state"]=="CARRY_NAKED_LOSER" and b.yes_filled==5, b.gate   # above line: contested, rides
b2=loser(35, 0.20, 2_000_001_200+300)   # endgame at the line still fires, of course
assert b2.gate["state"]=="SALVAGE_DUMP" and b2.yes_filled==0, (b2.gate["state"], b2.yes_filled)
c=loser(35, 0.10, 2_000_001_500)   # gapped below placeability (0.50 < $1) -> UNPLACEABLE, rides
assert c.gate["state"]=="SALVAGE_UNPLACEABLE" and c.yes_filled==5, (c.gate["state"], c.yes_filled)
def loser_big(ttr_s, bid, res, sh):
    oo=orch(); mm,nn=mkt(ttr_s, res=res)
    mm.status="UNBALANCED"; mm._minted=True
    mm.yes_filled=sh; mm.no_filled=0; mm.yes_px=0.50; mm.spent_usd=float(sh)
    run(oo.evaluate_tick(mm, nn, [[bid,60.0]],YA,[[0.90,60.0]],NA))
    return mm
d=loser_big(110, 0.10, 2_000_001_500+300, 15)   # at >=10sh the literal 0.11 line governs: 0.10 @ TTR 110 -> SOLD
assert d.gate["state"]=="SALVAGE_DUMP" and d.yes_filled==0, (d.gate["state"], d.yes_filled)
sd=[t for t in TRADELOG if t["kind"]=="SALVAGE_DUMP" and t["mkt"]==d.mid]
assert len(sd)==1 and abs(sd[0]["px"]-0.09)<1e-9, sd
e=loser_big(110, 0.11, 2_000_001_500+600, 10)   # allocation floor world: 10sh x 0.11 = $1.10 -> the LITERAL line executes
assert e.gate["state"]=="SALVAGE_DUMP" and e.yes_filled==0, (e.gate["state"], e.yes_filled)
sde=[t for t in TRADELOG if t["kind"]=="SALVAGE_DUMP" and t["mkt"]==e.mid]
assert len(sde)==1 and abs(sde[0]["px"]-0.10)<1e-9, sde
_pa=sda[0]["px"]; _p1=sd[0]["px"]
print(f"    PASS (5sh: 0.20 @ TTR110 SOLD @ {_pa} | 0.25 rides | 0.10 gap rides || 15sh 0.10 @ TTR110 SOLD @ {_p1})")

print("[5] BURST SHADOW: one per run, re-arm, confirm flag, inventory untouched")
o5=orch(); m5,now5=mkt(150, res=2_000_001_800)
m5.status="HEDGED"; m5._minted=True; m5.yes_filled=5; m5.no_filled=5; m5.spent_usd=5.00
o5.feed.burst_usd_signed=+400_000.0
run(o5.evaluate_tick(m5, now5, [[0.60,60.0]],YA,[[0.39,60.0]],NA))
run(o5.evaluate_tick(m5, now5+1, [[0.60,60.0]],YA,[[0.39,60.0]],NA))
o5.feed.burst_usd_signed=0.0
run(o5.evaluate_tick(m5, now5+2, [[0.60,60.0]],YA,[[0.39,60.0]],NA))
o5.feed.burst_usd_signed=-500_000.0
run(o5.evaluate_tick(m5, now5+3, [[0.60,60.0]],YA,[[0.39,60.0]],NA))
sh=[t for t in TRADELOG if t["kind"]=="BURST_SHADOW" and t["mkt"]==m5.mid]
assert len(sh)==2, sh
assert sh[0]["leg"]=="UP" and sh[0]["cvd_z"]==1.0 and sh[1]["leg"]=="DOWN" and sh[1]["cvd_z"]==0.0, sh
assert m5.yes_filled==5 and m5.no_filled==5 and m5.status=="HEDGED"
print("    PASS")

print("[7] LIVE TOGGLE rules (try_set_mode)")
M.CFG.admin_token=""
c,_=M.try_set_mode("live","x");            assert c==403, c            # toggle disabled without ADMIN_TOKEN
M.CFG.admin_token="s3cret"
c,_=M.try_set_mode("live","wrong");        assert c==403, c            # bad token
c,_=M.try_set_mode("nonsense","s3cret");   assert c==400, c            # bad target
M.ORCH=None
c,_=M.try_set_mode("live","s3cret");       assert c==503, c            # orchestrator not up
o7=orch(); o7.markets={}; M.ORCH=o7
m7,_n7=mkt(200, res=2_000_002_400); m7.status="HEDGED"; m7._minted=True; m7.yes_filled=5; m7.no_filled=5
o7.markets[m7.mid]=m7
c,p=M.try_set_mode("live","s3cret");       assert c==409, (c,p)        # open inventory blocks the flip
o7.markets={}
c,p=M.try_set_mode("live","s3cret");       assert c==502 and M.CFG.mode=="paper", (c,p)   # no creds here: auth fails, stays paper, bot alive
c,p=M.try_set_mode("paper","s3cret");      assert c==200 and p.get("note")=="already there", (c,p)
M.CFG.admin_token=""
print("    PASS")

print("[8] P_WIN MATRIX + EV SHADOW + EV MODE")
assert M.PWIN.p is not None
assert M.PWIN.up(-10,15) < 0.05 and 0.40 < M.PWIN.up(0,150) < 0.60 and M.PWIN.up(10,15) > 0.90
def dying(res, mode):
    oo=orch(); oo.feed.price=59970.0
    mm,nn=mkt(40, res=res)
    mm.status="UNBALANCED"; mm._minted=True; mm.strike_px=60000.0
    mm.yes_filled=10; mm.no_filled=0; mm.yes_px=0.50; mm.spent_usd=10.0
    M.CFG.salvage_mode=mode
    run(oo.evaluate_tick(mm, nn, [[0.45,60.0]],YA,[[0.54,60.0]],NA))
    return mm
x=dying(2_000_003_000, "static")   # bid 0.45 rich vs pwin~0.13 -> EV_SHADOW logged, position untouched (0.45 > 0.11 line)
assert x.gate["state"]=="CARRY_NAKED_LOSER" and x.yes_filled==10, (x.gate["state"], x.yes_filled)
shx=[t for t in TRADELOG if t["kind"]=="EV_SHADOW" and t["mkt"]==x.mid]
assert len(shx)==1 and shx[0]["px"]==0.45 and shx[0]["sh"]<0.2, shx
y=dying(2_000_003_300, "ev")       # same leg in ev mode -> fires the dump at the rich bid
assert y.gate["state"]=="SALVAGE_DUMP" and y.yes_filled==0, (y.gate["state"], y.yes_filled)
sdy=[t for t in TRADELOG if t["kind"]=="SALVAGE_DUMP" and t["mkt"]==y.mid]
assert len(sdy)==1 and abs(sdy[0]["px"]-0.44)<1e-9, sdy
M.CFG.salvage_mode="static"
print("    PASS (matrix monotone | shadow logs, static holds | ev mode fires @ 0.44)")

print("[6] MINT ENGINE surface")
assert {"splitPosition","mergePositions","redeemPositions"} <= {f["name"] for f in M.MintEngine.CTF_ABI}
assert isinstance(M.MINT, M.MintEngine) and CFG.ctf_address.startswith("0x")
print("    PASS")
print("[9] VARIANT B DE-HEDGE: burst+confirm fires; disagreement holds; gate diaries")
M.CFG.variant="B"
def hedged_b(res, burst, ybid, nbid):
    oo=orch(); oo.feed.burst_usd_signed=burst
    mm,nn=mkt(200, res=res)
    mm.status="HEDGED"; mm._minted=True
    mm.yes_filled=10; mm.no_filled=10; mm.yes_px=0.50; mm.no_px=0.50; mm.spent_usd=10.0
    run(oo.evaluate_tick(mm, nn, [[ybid,60.0]],YA,[[nbid,60.0]],NA))
    return mm
h1=hedged_b(2_000_004_000, +400_000.0, 0.60, 0.39)     # burst UP + YES bid 0.60 >= 0.55 -> dump NO
assert h1.status=="UNBALANCED" and h1.no_filled==0 and h1.yes_filled==10, (h1.status,h1.no_filled)
mu=[t for t in TRADELOG if t["kind"]=="MICRO_UNHEDGE" and t["mkt"]==h1.mid]
assert len(mu)==1 and abs(mu[0]["px"]-0.38)<1e-9, mu    # 0.39 walk - 0.01 honest haircut
h2=hedged_b(2_000_004_300, +400_000.0, 0.50, 0.49)     # burst UP but book DISAGREES (0.50<0.55) -> hold both
assert h2.status=="HEDGED" and h2.no_filled==10, (h2.status,h2.no_filled)
h3=hedged_b(2_000_004_600, 0.0, 0.50, 0.49)            # no burst -> hold
assert h3.status=="HEDGED"
assert not [t for t in TRADELOG if t["kind"]=="BURST_SHADOW" and t["mkt"] in (h1.mid,h2.mid,h3.mid)]  # no B-shadow in B
print("    PASS (confirmed burst dumps anti-leg @0.38 | disagreement holds | quiet holds)")

print("[10] VARIANT B ORPHAN: opposite burst dumps kept leg; same-direction never")
def orphan_b(res, burst):
    oo=orch(); oo.feed.burst_usd_signed=burst
    mm,nn=mkt(150, res=res)
    mm.status="UNBALANCED"; mm._minted=True
    mm.yes_filled=10; mm.no_filled=0; mm.yes_px=0.50; mm.spent_usd=10.0
    run(oo.evaluate_tick(mm, nn, [[0.45,60.0]],YA,[[0.54,60.0]],NA))
    return mm
o1=orphan_b(2_000_004_900, -500_000.0)   # holding YES, burst DOWN = opposite -> immediate dump
assert o1.status=="FLAT" and o1.yes_filled==0, (o1.status,o1.yes_filled)
od=[t for t in TRADELOG if t["kind"]=="ORPHAN_DUMP" and t["mkt"]==o1.mid]
assert len(od)==1 and abs(od[0]["px"]-0.44)<1e-9, od
o2=orphan_b(2_000_005_200, +500_000.0)   # same-direction burst -> ride on
assert o2.status=="UNBALANCED" and o2.yes_filled==10, (o2.status,o2.yes_filled)
M.CFG.variant="A"
print("    PASS (opposite burst -> ORPHAN_DUMP @0.44 | same-direction rides)")
print("ALL 10 MINT-MACHINE CASES PASS")
