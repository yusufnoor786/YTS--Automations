"""Deep reel diagnostics: why do some reels get views and others don't?

    python -m autopilot.diagnose      → writes state/diagnose.json + prints a table

For every bot-posted Instagram reel it pulls Instagram's own reel insights (views, reach, avg watch time,
skip rate, shares, saves, likes, comments) and joins them with what the bot knows about the post
(caption style, hashtag count, posting hour, trend elements, video length, source file).
"""
from __future__ import annotations

import json
from pathlib import Path

from .config import load
from .instagram import Instagram
from .ledger import Ledger
from .util import log, secret

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "state" / "diagnose.json"
METRICS = ["views", "reach", "likes", "comments", "shares", "saved", "total_interactions",
           "ig_reels_avg_watch_time", "ig_reels_video_view_total_time", "reels_skip_rate"]


def reel_insights(ig: Instagram, media_id: str) -> dict:
    out: dict = {}
    try:
        d = ig._req("GET", f"{media_id}/insights", metric=",".join(METRICS))
        for m in d.get("data", []):
            out[m["name"]] = (m.get("values") or [{}])[0].get("value")
    except Exception as e:  # noqa: BLE001 — some metrics may not exist for every reel; retry one by one
        for name in METRICS:
            try:
                d = ig._req("GET", f"{media_id}/insights", metric=name)
                out[name] = (d.get("data") or [{}])[0].get("values", [{}])[0].get("value")
            except Exception:  # noqa: BLE001
                out.setdefault("_missing", []).append(name)
        out["_note"] = str(e)[:120]
    try:
        m = ig._req("GET", media_id, fields="media_product_type,is_shared_to_feed,permalink,timestamp,caption")
        out["shared_to_feed"] = m.get("is_shared_to_feed")
        out["product"] = m.get("media_product_type")
    except Exception:  # noqa: BLE001
        pass
    return out


def main() -> int:
    cfg = load()
    ledger = Ledger()
    rows = []
    for niche in cfg.niches.values():
        ic = niche.instagram
        try:
            ig = Instagram(secret(ic["user_id_secret"]), secret(ic["token_secret"]))
        except Exception as e:  # noqa: BLE001
            log.warning("skip %s: %s", niche.key, e)
            continue
        for md5, v in ledger.videos.items():
            if v["niche"] != niche.key:
                continue
            pd = v["platforms"].get("instagram") or {}
            if pd.get("status") != "posted" or not pd.get("id"):
                continue
            ins = reel_insights(ig, pd["id"])
            cap = (v.get("caption") or {}).get("ig_caption", "")
            var = v.get("variant") or {}
            rows.append({
                "niche": niche.key, "at": pd.get("at", "")[:16], "file": v["name"], "url": pd.get("url"),
                "style": var.get("style"), "n_tags": cap.count("#"), "hour": var.get("hour"),
                "first_line": cap.split("\n")[0][:90], "trend": var.get("trend"), **ins})
    rows.sort(key=lambda r: (r["niche"], r["at"]))
    OUT.write_text(json.dumps(rows, indent=1, ensure_ascii=False), encoding="utf-8")
    hdr = "niche     | at               | views | reach | watch s | skip % | shr | sav | style      | tags | file"
    print(hdr)
    for r in rows:
        wt = r.get("ig_reels_avg_watch_time")
        print(f"{r['niche']:9} | {r['at']:16} | {str(r.get('views')):>5} | {str(r.get('reach')):>5} | "
              f"{(round(wt / 1000, 1) if isinstance(wt, (int, float)) else '—'):>7} | "
              f"{str(r.get('reels_skip_rate')):>6} | {str(r.get('shares')):>3} | {str(r.get('saved')):>3} | "
              f"{str(r['style']):10} | {r['n_tags']:>4} | {r['file'][:30]}")
    print("JSON:" + json.dumps(rows, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
