"""FFmpeg helpers: probe, perceptual hash, preview frames, and 9:16 normalisation."""
from __future__ import annotations

import base64
import json
import re
import subprocess
from pathlib import Path

from .util import log

W, H = 1080, 1920


class MediaError(RuntimeError):
    pass


def _run(cmd: list[str], **kw) -> subprocess.CompletedProcess:
    p = subprocess.run(cmd, capture_output=True, **kw)
    if p.returncode != 0:
        err = p.stderr.decode("utf-8", "ignore")[-800:] if isinstance(p.stderr, bytes) else str(p.stderr)[-800:]
        raise MediaError(f"{cmd[0]} failed: {err}")
    return p


def probe(path: Path) -> dict:
    p = _run(["ffprobe", "-v", "error", "-print_format", "json", "-show_streams", "-show_format", str(path)])
    info = json.loads(p.stdout)
    v = next((s for s in info["streams"] if s["codec_type"] == "video"), None)
    if not v:
        raise MediaError("file has no video stream")
    a = any(s["codec_type"] == "audio" for s in info["streams"])
    dur = float(info["format"].get("duration") or v.get("duration") or 0)
    w, h = int(v["width"]), int(v["height"])
    rot = 0
    for sd in v.get("side_data_list", []) or []:
        if "rotation" in sd:
            rot = abs(int(float(sd["rotation"])))
    rot = rot or abs(int(v.get("tags", {}).get("rotate", 0) or 0))
    if rot in (90, 270):
        w, h = h, w
    return {"width": w, "height": h, "duration": dur, "has_audio": a}


def _gray_frame(path: Path, t: float, w: int, h: int) -> bytes:
    p = _run(["ffmpeg", "-v", "error", "-ss", f"{t:.2f}", "-i", str(path), "-frames:v", "1",
              "-vf", f"scale={w}:{h}:flags=area,format=gray", "-f", "rawvideo", "-"])
    if len(p.stdout) < w * h:
        raise MediaError("could not read frame")
    return p.stdout[: w * h]


def phash(path: Path, duration: float) -> list[int]:
    """dHash of 3 frames (20/50/80 %) → 3 × 64-bit ints. Survives re-encoding, renaming, resizing."""
    out = []
    for frac in (0.2, 0.5, 0.8):
        px = _gray_frame(path, max(0.0, duration * frac), 9, 8)
        bits = 0
        for row in range(8):
            for col in range(8):
                bits = (bits << 1) | (px[row * 9 + col] > px[row * 9 + col + 1])
        out.append(bits)
    return out


def preview_frames(path: Path, duration: float, n: int = 3) -> list[str]:
    """Small JPEG frames as base64 so Gemini can 'see' the video for captions."""
    frames = []
    for i in range(n):
        t = duration * (i + 1) / (n + 1)
        p = _run(["ffmpeg", "-v", "error", "-ss", f"{t:.2f}", "-i", str(path), "-frames:v", "1",
                  "-vf", "scale=360:-2", "-q:v", "5", "-f", "image2", "-c:v", "mjpeg", "-"])
        frames.append(base64.b64encode(p.stdout).decode())
    return frames


FONTS = ["/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
         "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
         "/usr/share/fonts/TTF/DejaVuSans-Bold.ttf", "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
         "C:/Windows/Fonts/arialbd.ttf"]


def _font() -> str | None:
    return next((f for f in FONTS if Path(f).exists()), None)


def clean_hook(text: str, max_words: int = 7) -> str:
    """On-screen hook: plain Latin text only (the font has no emoji), max ~7 words."""
    t = re.sub(r"#\w+", "", text or "")
    t = "".join(c for c in t if ord(c) < 0x2000 and (c.isalnum() or c in " ?!.,'’-:&"))
    t = re.sub(r"\s+", " ", t).strip(" .,-:")
    return " ".join(t.split()[:max_words]).upper()


def _wrap(text: str, width: int = 16) -> str:
    lines, cur = [], ""
    for w_ in text.split():
        if cur and len(cur) + 1 + len(w_) > width:
            lines.append(cur)
            cur = w_
        else:
            cur = (cur + " " + w_).strip()
    if cur:
        lines.append(cur)
    return "\n".join(lines[:3])


def _ffmpeg_has_text_align() -> bool:
    try:
        out = subprocess.run(["ffmpeg", "-hide_banner", "-h", "filter=drawtext"], capture_output=True,
                             text=True, timeout=20).stdout
        return "text_align" in out
    except Exception:  # noqa: BLE001
        return False


_TEXT_ALIGN = _ffmpeg_has_text_align()


def _hook_filter(hook: str, workdir: Path, seconds: float = 2.8) -> str | None:
    font = _font()
    hook = clean_hook(hook)
    if not font or not hook:
        return None
    tf = workdir / "hook.txt"
    tf.write_text(_wrap(hook), encoding="utf-8")
    fade = f"if(lt(t,{seconds - 0.4}),1,max(0,({seconds}-t)/0.4))"
    return (f"drawtext=fontfile='{font}':textfile='{tf.as_posix()}':reload=0:fontsize=78:fontcolor=white:"
            f"line_spacing=14:borderw=7:bordercolor=black@0.85:box=1:boxcolor=black@0.35:boxborderw=26:"
            f"x=(w-text_w)/2:y=h*0.20:alpha='{fade}':enable='lt(t,{seconds})'" + (":text_align=C" if _TEXT_ALIGN else ""))


def proxy(src: Path, dst: Path, max_seconds: float = 90) -> Path:
    """Small 480p copy (with sound) for the AI to watch — a few MB instead of the full file."""
    _run(["ffmpeg", "-y", "-v", "error", "-i", str(src), "-t", str(max_seconds),
          "-vf", "scale=-2:480,fps=15", "-c:v", "libx264", "-preset", "veryfast", "-crf", "32",
          "-c:a", "aac", "-b:a", "64k", "-ac", "1", "-movflags", "+faststart", str(dst)])
    return dst


def story_version(src: Path, dst: Path, max_seconds: float = 59) -> Path:
    """The posted reel as a Story: same video + a 'new reel' banner at the bottom, max 59s."""
    font = _font()
    vf = "null"
    if font:
        tf = dst.parent / "story.txt"
        tf.write_text("NEW REEL ON MY PROFILE", encoding="utf-8")
        vf = (f"drawtext=fontfile='{font}':textfile='{tf.as_posix()}':fontsize=56:fontcolor=white:"
              f"box=1:boxcolor=black@0.55:boxborderw=24:x=(w-text_w)/2:y=h*0.82")
    _run(["ffmpeg", "-y", "-v", "error", "-i", str(src), "-t", str(max_seconds), "-vf", vf,
          "-c:v", "libx264", "-preset", "veryfast", "-crf", "22", "-pix_fmt", "yuv420p",
          "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", str(dst)])
    return dst


def normalize(src: Path, dst: Path, info: dict, max_seconds: float, hook: str | None = None,
              start: float = 0.0) -> Path:
    """Convert to 1080×1920 H.264/AAC MP4 that both Instagram Reels and YouTube Shorts accept.
    Non-vertical clips get a blurred background instead of black bars. An optional hook line is shown
    big on screen for the first ~3 seconds (that's when viewers decide to stay or scroll)."""
    w, h = info["width"], info["height"]
    vertical = abs((w / h) - (W / H)) < 0.02
    draw = _hook_filter(hook, dst.parent) if hook else None
    if vertical:
        vf = f"scale={W}:{H}:flags=lanczos,setsar=1" + (f",{draw}" if draw else "")
        fc = None
    else:
        fc = (f"[0:v]split=2[a][b];"
              f"[a]scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},boxblur=20:2[bg];"
              f"[b]scale={W}:{H}:force_original_aspect_ratio=decrease[fg];"
              f"[bg][fg]overlay=(W-w)/2:(H-h)/2,setsar=1" + (f",{draw}" if draw else "") + "[v]")
    start = max(0.0, min(float(start or 0), info["duration"] - max_seconds)) if info["duration"] > max_seconds else 0.0
    cmd = ["ffmpeg", "-y", "-v", "error"] + (["-ss", f"{start:.2f}"] if start > 0.05 else []) + ["-i", str(src)]
    if not info["has_audio"]:
        cmd += ["-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=44100"]
    if fc:
        cmd += ["-filter_complex", fc, "-map", "[v]"]
    else:
        cmd += ["-vf", vf, "-map", "0:v:0"]
    cmd += ["-map", "0:a:0" if info["has_audio"] else "1:a:0"]
    if info["duration"] > max_seconds:
        log.warning("Clip is %.0fs — trimming to %ds", info["duration"], max_seconds)
        cmd += ["-t", str(max_seconds)]
    if not info["has_audio"]:
        cmd += ["-shortest"]
    cmd += ["-c:v", "libx264", "-preset", "veryfast", "-crf", "21", "-profile:v", "high", "-pix_fmt", "yuv420p",
            "-fpsmax", "60", "-c:a", "aac", "-b:a", "128k", "-ar", "44100", "-ac", "2",
            "-movflags", "+faststart", str(dst)]
    _run(cmd)
    return dst
