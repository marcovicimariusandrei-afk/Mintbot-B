import asyncio, csv, os
COLUMNS = ["mid","resolution_ts","utc_hour","winner","pnl","salvage","norm_z60_at_unhedge","norm_obi_at_unhedge","ttr_at_unhedge","umbrella_sigma_min","umbrella_at_unhedge","terminal_pin_distance","pregate_secs","pre_cvd_std","pre_cvd_delta","pre_btc_var_bps2","lowest_held_px"]
MAX_BYTES = int(os.environ.get("FEATURE_LOG_MAX_MB","50"))*1024*1024
class FeatureLogger:
    def __init__(self, path):
        self.base=path; self._q=asyncio.Queue() if path else None; self._task=None; self._started=False
    def _active_path(self):
        stem,ext=os.path.splitext(self.base); c=[self.base]+[f"{stem}_{i:03d}{ext}" for i in range(2,1000)]; last=self.base
        for p in c:
            if not os.path.exists(p): return last if (os.path.exists(last) and os.path.getsize(last)<MAX_BYTES) else p
            last=p
            if os.path.getsize(p)<MAX_BYTES: return p
        return last
    def _ensure_task(self):
        if self.base and not self._started:
            try: self._task=asyncio.get_event_loop().create_task(self._drain()); self._started=True
            except RuntimeError: pass
    def log(self,row):
        if not self.base: return
        self._ensure_task()
        try: self._q.put_nowait(row)
        except Exception: pass
    async def _drain(self):
        while True:
            row=await self._q.get()
            try:
                p=self._active_path(); new=(not os.path.exists(p)) or os.path.getsize(p)==0
                with open(p,"a",newline="") as f:
                    w=csv.DictWriter(f,fieldnames=COLUMNS,extrasaction="ignore")
                    if new: w.writeheader()
                    w.writerow({k:row.get(k) for k in COLUMNS})
            except Exception: pass
            finally: self._q.task_done()
