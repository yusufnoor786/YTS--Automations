"""Captions, titles and hashtags written by Gemini (free tier), with a safe fallback."""
from __future__ import annotations

import json
from pathlib import Path
import time
import re

import requests

from .util import has_secret, log, retry, secret

API = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"

FALLBACK = {
    "aesthetic": ["soft life, soft heart ✨", "romanticize your little moments 🤍", "glowing in my own lane 🌸",
                  "main character energy, quietly ✨", "this is your sign to slow down 🤍"],
    "gta": ["Vice City is calling 🔥 would you do this?", "GTA 6 hits different 🎮", "5 stars in 5 seconds 🚔",
            "Rate this move 1-10 👇", "Leonida never sleeps 🌴"],
    "horror": ["Don't watch this alone 👻", "Would you survive this? 🕯️", "Darr ke aage... 😱",
               "Turn the lights on before you scroll 👁️", "Something is wrong here... 👻"],
}
GENERIC = ["Wait for it 👀", "Watch till the end 🔥", "Would you try this? 👇"]


JUNK_WORDS = re.compile(r"(?i)^(assets?galaxy|assets?|galaxy|scary ?showcase|showcase|reel|reels|video|vid|img|clip|copy|"
                        r"final|download|downloaded|snaptik|ssstik|savefrom|tiktok|ig|insta|instagram|yt|youtube|"
                        r"shorts?|am|pm|hd|fhd|4k|1080p?|720p?|edit|edited|new|part|mp4|mov)$")


def _hint_from_name(name: str) -> str:
    """Use the file name only when it reads like a real title (never stock-site names, dates or ids)."""
    stem = re.sub(r"\.[A-Za-z0-9]{2,4}$", "", name)
    words = [w for w in re.split(r"[\s_\-.()\[\]~]+", stem)
             if w and not any(c.isdigit() for c in w) and not JUNK_WORDS.match(w) and len(w) > 1]
    text = " ".join(words).strip()
    if len(words) < 2:
        return ""
    letters = sum(c.isalpha() for c in text)
    # ignore camera / random names like VID_20240101_123456 or a3f9c0...
    if letters < 4 or re.fullmatch(r"(?i)(vid|img|video|snaptik|ssstik|download|copy)?[\s\da-f]*", text):
        return ""
    return text[:150]


def _clean_tags(tags, limit: int) -> list[str]:
    out, seen = [], set()
    for t in tags:
        t = re.sub(r"[^\w]", "", str(t).lstrip("#")).lower()
        if t and t not in seen:
            seen.add(t)
            out.append(t)
    return out[:limit]


def _finish(niche, data: dict, n_tags: int = 12) -> dict:
    base_tags = niche.hashtags
    ig_tags = _clean_tags(list(data.get("hashtags") or []) + base_tags, max(1, int(n_tags)))
    ig_caption = (data.get("ig_caption") or "").strip()
    ig_caption = re.sub(r"(\s#\w+)+\s*$", "", ig_caption)  # we add hashtags ourselves
    ig_full = (ig_caption + "\n.\n.\n" + " ".join("#" + t for t in ig_tags))[:2200]

    title = re.sub(r"[<>]", "", (data.get("yt_title") or ig_caption or "Wait for it").strip())
    title = re.sub(r"\s*#shorts\b", "", title, flags=re.I)
    title = (title[:88].rstrip() + " #shorts")[:100]
    desc = re.sub(r"[<>]", "", (data.get("yt_description") or ig_caption).strip())
    yt_tags = _clean_tags(list(data.get("yt_tags") or []) + base_tags + ["shorts"], 15)
    desc = (desc + "\n\n" + " ".join("#" + t for t in yt_tags[:5]))[:4900]
    hook = (data.get("screen_hook") or "").strip() or (data.get("yt_title") or ig_caption).split("\n")[0]
    try:
        best_start = max(0.0, float(data.get("best_start") or 0))
    except (TypeError, ValueError):
        best_start = 0.0
    return {"ig_caption": ig_full, "yt_title": title, "yt_description": desc, "yt_tags": yt_tags,
            "screen_hook": hook[:80], "summary": str(data.get("summary") or "")[:200], "best_start": best_start,
            "source": data.get("_source", "gemini"), "v": PROMPT_V}


def fallback(niche, md5: str, n_tags: int = 12, extra_tags=()) -> dict:
    lines = FALLBACK.get(niche.key, GENERIC)
    line = lines[int(md5[:8], 16) % len(lines)]
    return _finish(niche, {"ig_caption": line, "yt_title": line, "yt_description": line, "_source": "fallback",
                           "hashtags": list(extra_tags)[:4]}, n_tags)


FILES = "https://generativelanguage.googleapis.com"
PROMPT_V = 2  # bump when the prompt improves: prepared-but-unposted videos get re-written once


def upload_video(path: Path) -> tuple[str, str] | None:
    """Upload a clip to the Gemini Files API so the model can watch it. Returns (uri, name)."""
    key = secret("GEMINI_API_KEY")
    size = path.stat().st_size
    r = requests.post(f"{FILES}/upload/v1beta/files", timeout=60, headers={
        "x-goog-api-key": key, "X-Goog-Upload-Protocol": "resumable", "X-Goog-Upload-Command": "start",
        "X-Goog-Upload-Header-Content-Length": str(size), "X-Goog-Upload-Header-Content-Type": "video/mp4",
        "Content-Type": "application/json"}, json={"file": {"display_name": "clip"}})
    r.raise_for_status()
    url = r.headers["X-Goog-Upload-URL"]
    with open(path, "rb") as fh:
        r = requests.post(url, data=fh, timeout=300, headers={
            "Content-Length": str(size), "X-Goog-Upload-Offset": "0", "X-Goog-Upload-Command": "upload, finalize"})
    r.raise_for_status()
    f = r.json()["file"]
    for _ in range(40):  # wait until Google has processed the video
        if f.get("state") == "ACTIVE":
            return f["uri"], f["name"]
        if f.get("state") == "FAILED":
            return None
        time.sleep(3)
        f = requests.get(f"{FILES}/v1beta/{f['name']}", headers={"x-goog-api-key": key}, timeout=30).json()
    return None


def delete_video(name: str) -> None:
    try:
        requests.delete(f"{FILES}/v1beta/{name}", headers={"x-goog-api-key": secret("GEMINI_API_KEY")}, timeout=30)
    except Exception:  # noqa: BLE001
        pass


@retry(times=3, wait=15)
def _call(model: str, parts: list[dict]) -> dict:
    r = requests.post(
        API.format(model=model),
        headers={"x-goog-api-key": secret("GEMINI_API_KEY"), "Content-Type": "application/json"},
        json={"contents": [{"role": "user", "parts": parts}],
              "generationConfig": {"responseMimeType": "application/json"}},
        timeout=180,
    )
    if r.status_code in (429, 500, 503):
        raise requests.RequestException(f"Gemini {r.status_code}")
    r.raise_for_status()
    cand = r.json()["candidates"][0]["content"]["parts"]
    text = "".join(p.get("text", "") for p in cand if not p.get("thought"))
    text = re.sub(r"^```(?:json)?|```$", "", text.strip()).strip()
    return json.loads(text)


def generate(niche, md5: str, file_name: str, description: str | None, frames_b64: list[str],
             model: str = "gemini-flash-latest", variant: dict | None = None, video: Path | None = None) -> dict:
    variant = variant or {}
    n_tags = int(variant.get("tags", 12))
    extra = variant.get("trend_tags") or []
    if not has_secret("GEMINI_API_KEY"):
        return fallback(niche, md5, n_tags, extra)
    hint = " ".join(x for x in [(description or "").strip(), _hint_from_name(file_name)] if x)
    recent_hooks = ", ".join(f'"{h}"' for h in (variant.get("recent_hooks") or [])[:6]) or "none"
    prompt = f"""You write viral short-video captions for an Instagram Reels page and its matching YouTube Shorts channel.
Page: {niche.label}
Voice and style: {niche.style}
{"What the uploader says the clip is about: " + hint if hint else "Look at the frames to understand the clip."}

Look at the attached frames from the video. Write in the page's voice. Hook in the first 5 words.
Caption style for this post (follow it): {variant.get("style_hint", "your best viral style")}
{("Hashtags trending in this niche this week (use the ones that fit): " + ", ".join(variant.get("trend_tags") or [])) if variant.get("trend_tags") else ""}
{("Openings of this week's most-liked posts in the niche (inspiration only, never copy): " + " | ".join(variant.get("trend_hooks") or [])) if variant.get("trend_hooks") else ""}
No fake claims, no clickbait lies, don't mention "frames" or "video clip". Max 2 emojis per line.
Never mention file names, websites, apps, watermarks or where the clip was downloaded from.
Return ONLY JSON with these keys:
  "screen_hook": 3-6 punchy words shown BIG on screen in the first 2 seconds so people stop scrolling.
                 RULES: plain words, no emojis/hashtags; name the SPECIFIC thing in this clip (the object, place,
                 action or feeling) — e.g. "GREEN LIGHTS OVER THE CLOUDS", "HE CRASHED IN 2 SECONDS";
                 it must be TRUE to the clip: never promise an ending, twist or reveal that isn't in it
                 (no "wait for the ending"/"watch till the end" unless the best part really comes late);
                 don't start with the same words as these recent hooks: {recent_hooks},
  "ig_caption": 1-3 short lines, ends with a question or call to comment, NO hashtags,
  "hashtags": {max(n_tags, 3)} relevant niche hashtags without '#', most specific first,
  "yt_title": max 70 characters, curiosity hook, no hashtags,
  "yt_description": 1-2 sentences,
  "yt_tags": 8-12 search keywords."""
    uploaded = None
    if video is not None:
        try:
            uploaded = upload_video(video)
        except Exception as e:  # noqa: BLE001
            log.warning("could not upload the clip for the AI to watch: %s", e)
    video_prompt = (prompt.replace("Look at the attached frames from the video.",
                                   "WATCH THE WHOLE VIDEO (with sound). Find what actually happens and the most "
                                   "surprising / satisfying moment; build the hook and caption on that.")
                    .replace("Return ONLY JSON with these keys:", """Return ONLY JSON with these keys:
  "summary": one sentence: what happens in the video (write this FIRST, then make the hook and caption match it),
  "best_start": second (number) where the most gripping part starts — 0 if the video is best from the start,""")
                    .replace("Look at the frames to understand the clip.", ""))
    with_video = ([{"file_data": {"mime_type": "video/mp4", "file_uri": uploaded[0]}}, {"text": video_prompt}]
                  if uploaded else None)
    with_frames = [{"text": prompt}] + [{"inline_data": {"mime_type": "image/jpeg", "data": f}} for f in frames_b64]
    text_only = [{"text": prompt.replace("Look at the attached frames from the video. ", "")
                  .replace("Look at the frames to understand the clip.", "Write a caption that fits the page.")}]
    attempts = [(m, with_video) for m in dict.fromkeys([model, "gemini-flash-lite-latest"])] if with_video else []
    attempts += [(m, with_frames) for m in dict.fromkeys([model, "gemini-flash-lite-latest"])]
    attempts += [(m, text_only) for m in dict.fromkeys(["gemini-flash-lite-latest", model])]
    try:
        for m, parts in attempts:
            kind = "video" if parts is with_video else "frames" if parts is with_frames else "text"
            try:
                out = _finish(niche, _call(m, parts), n_tags)
                out["source"] = {"video": "gemini-video", "frames": "gemini", "text": "gemini-text"}[kind]
                return out
            except Exception as e:  # noqa: BLE001
                log.warning("Gemini (%s, %s) caption failed: %s", m, kind, e)
        return fallback(niche, md5, n_tags, extra)
    finally:
        if uploaded:
            delete_video(uploaded[1])
