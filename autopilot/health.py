"""Reel health: which reels Instagram refused to show (reach < 10 after 24h) and which video sources cause it.

A "source" is the file-name family (e.g. "scaryshowcase", "assetsgalaxy", "nicole") — usually the
place the clips came from. Sources whose reels keep dying are moved to the back of the posting queue.
"""
from __future__ import annotations

import re

MIN_POSTS = 4        # judge a source only after this many checked reels
BAD_RATE = 0.7       # ≥70% dead → push its videos to the back of the queue


def source_key(name: str) -> str:
    stem = re.sub(r"\.[A-Za-z0-9]{2,4}$", "", name or "").lower()
    m = re.match(r"[a-z]+", stem)
    return m.group(0) if m else "other"


def reel_rows(ledger, niche_key: str) -> list[dict]:
    rows = []
    for v in ledger.videos.values():
        if v["niche"] != niche_key:
            continue
        pd = (v.get("platforms") or {}).get("instagram") or {}
        if pd.get("status") != "posted":
            continue
        rows.append({"source": source_key(v["name"]), "dead": pd.get("dead"), "views": pd.get("views"),
                     "reach": pd.get("reach"), "skip": pd.get("skip"), "watch_s": pd.get("watch_s"),
                     "shares": pd.get("shares"), "url": pd.get("url"), "at": pd.get("at", ""),
                     "hook": ((v.get("variant") or {}).get("edit") or {}).get("hook")})
    return rows


def source_stats(ledger, niche_key: str) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for r in reel_rows(ledger, niche_key):
        s = out.setdefault(r["source"], {"posts": 0, "checked": 0, "dead": 0, "views": []})
        s["posts"] += 1
        if r["dead"] is not None:
            s["checked"] += 1
            s["dead"] += 1 if r["dead"] else 0
        if r["views"] is not None:
            s["views"].append(r["views"])
    for s in out.values():
        s["dead_rate"] = s["dead"] / s["checked"] if s["checked"] else None
        s["avg_views"] = sum(s["views"]) / len(s["views"]) if s["views"] else None
        s["bad"] = s["checked"] >= MIN_POSTS and (s["dead_rate"] or 0) >= BAD_RATE
    return out


def penalty(ledger, niche_key: str):
    """Sort key part: 1 for videos from sources Instagram keeps blocking, else 0."""
    stats = source_stats(ledger, niche_key)
    bad = {k for k, s in stats.items() if s["bad"]}
    return lambda name: 1 if source_key(name) in bad else 0
