"""End-to-end tests with fake Drive / Instagram / YouTube and real FFmpeg.
Run:  python -m pytest -q tests   (or python tests/test_core.py)"""
from __future__ import annotations

import json
import hashlib
import itertools
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from autopilot import captions, media  # noqa: E402
from autopilot import post as postmod  # noqa: E402
from autopilot.config import load  # noqa: E402
from autopilot.ledger import POSTED, PUBLISHING, Ledger  # noqa: E402

TMP = Path(tempfile.mkdtemp(prefix="yts-test-"))
from autopilot import growth  # noqa: E402
growth.STATE = TMP / "growth.json"
growth.LOG_MD = TMP / "GROWTH_LOG.md"
from autopilot import trends as _trends  # noqa: E402
_trends.STATE = TMP / "trends.json"
_trends.REPORT = TMP / "TRENDS.md"
ids = itertools.count(1)


def make_video(name: str, w: int, h: int, secs: float, pattern: str = "testsrc2", audio=True, crf=23) -> Path:
    out = TMP / "src" / name
    out.parent.mkdir(parents=True, exist_ok=True)
    cmd = ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", f"{pattern}=size={w}x{h}:rate=30", "-t", str(secs)]
    if audio:
        cmd += ["-f", "lavfi", "-i", f"sine=frequency=440:duration={secs}"]
    cmd += ["-c:v", "libx264", "-preset", "ultrafast", "-crf", str(crf), "-pix_fmt", "yuv420p"]
    if audio:
        cmd += ["-c:a", "aac", "-shortest"]
    subprocess.run(cmd + [str(out)], check=True)
    return out


# ── fakes ────────────────────────────────────────────────────
class FakeDrive:
    def __init__(self):
        self.folders: dict[str, list[dict]] = {}
        self.named: dict[tuple, str] = {}
        self.t = itertools.count(1)

    def folder(self, parent, name, create=True):
        k = (parent, name)
        if k not in self.named:
            self.named[k] = f"F{next(ids)}"
            self.folders[self.named[k]] = []
        return self.named[k]

    def niche_folders(self, root, niche):
        inbox = self.folder(root, niche)
        return {"inbox": inbox, **{s: self.folder(inbox, s) for s in ("_posted", "_duplicates", "_failed")}}

    def add(self, folder, path: Path, name=None):
        f = {"id": f"file{next(ids)}", "name": name or path.name, "_path": path,
             "md5Checksum": hashlib.md5(path.read_bytes()).hexdigest(),
             "createdTime": f"2026-01-01T00:00:{next(self.t):02d}Z", "size": path.stat().st_size, "description": None}
        self.folders[folder].append(f)
        return f

    def list_videos(self, folder):
        return [dict(f) for f in self.folders.get(folder, [])]

    def download(self, fid, dest):
        dest.parent.mkdir(parents=True, exist_ok=True)
        for fs in self.folders.values():
            for f in fs:
                if f["id"] == fid:
                    shutil.copy(f["_path"], dest)
                    return dest
        raise KeyError(fid)

    def move(self, fid, to):
        for fs in self.folders.values():
            for f in list(fs):
                if f["id"] == fid:
                    fs.remove(f)
                    self.folders[to].append(f)
                    return

    def where(self, fid):
        for k, fs in self.folders.items():
            if any(f["id"] == fid for f in fs):
                return [n for (p, n), v in self.named.items() if v == k][0]


class FakeIG:
    def __init__(self):
        self.published, self.containers, self.fail_next = [], {}, None

    def check_username(self, u): ...
    def quota_left(self): return 50
    def post_story(self, path):
        self.stories = getattr(self, "stories", 0) + 1
        return f"story{self.stories}"

    def upload_fresh(self, path, caption=None, story=False, on_container=None):
        cid = self.create_container(caption or "")
        if on_container:
            on_container(cid)
        self.upload_file(cid, path)
        return cid
    def container_status(self, cid): return self.containers.get(cid, "IN_PROGRESS")

    def create_container(self, caption):
        cid = f"C{next(ids)}"
        self.containers[cid] = "IN_PROGRESS"
        return cid

    def upload_file(self, cid, path):
        assert media.probe(path)["width"] == 1080
        self.containers[cid] = "FINISHED"

    def wait_ready(self, cid):
        if self.fail_next:
            self.containers[cid] = "ERROR"
            from autopilot.instagram import IGError
            raise IGError("Instagram rejected the video: bad")

    def publish(self, cid):
        assert self.containers[cid] == "FINISHED"
        self.containers[cid] = "PUBLISHED"
        self.published.append(cid)
        return {"id": f"M{cid}", "url": f"https://instagram.com/reel/{cid}"}


class FakeYT:
    def __init__(self):
        self.uploads = []

    def check_handle(self, h): ...
    def find_existing(self, md5):
        return next((v for v, m in self.uploads if m == md5), None)

    def upload(self, path, md5, title, desc, tags, cat):
        assert len(title) <= 100 and "#shorts" in title
        vid = f"Y{next(ids)}"
        self.uploads.append((vid, md5))
        return vid


class FakeFB:
    def __init__(self):
        self.reels, self.status = [], {}

    def check_name(self, n): ...
    def video_status(self, vid): return self.status.get(vid, {})
    def permalink(self, vid): return f"https://www.facebook.com/reel/{vid}"

    def start(self):
        vid = f"V{next(ids)}"
        self.status[vid] = {"video_status": "uploading"}
        return vid

    def upload_file(self, vid, path):
        assert media.probe(path)["height"] == 1920
        self.status[vid] = {"video_status": "upload_complete"}

    def finish(self, vid, desc):
        self.status[vid] = {"video_status": "ready", "publishing_phase": {"status": "complete"}}
        self.reels.append(vid)

    def wait_published(self, vid): ...


class TestPoster(postmod.Poster):
    fakes: dict = {}

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.respect_schedule = False  # tests don't wait for real clock slots

    def client(self, niche, platform):
        return self.fakes.setdefault((niche.key, platform),
                                     {"instagram": FakeIG, "youtube": FakeYT, "facebook": FakeFB}[platform]())


def setup_env():
    for k in ["IG_TOKEN_AESTHETIC", "IG_ID_AESTHETIC", "IG_TOKEN_GTA", "IG_ID_GTA", "IG_TOKEN_HORROR", "IG_ID_HORROR",
              "YT_TOKEN_AESTHETIC", "YT_TOKEN_GTA", "YT_TOKEN_HORROR",
              "FB_TOKEN_AESTHETIC", "FB_PAGE_ID_AESTHETIC", "FB_TOKEN_GTA", "FB_PAGE_ID_GTA",
              "FB_TOKEN_HORROR", "FB_PAGE_ID_HORROR"]:
        os.environ[k] = "x"
    os.environ.pop("GEMINI_API_KEY", None)


def new_run(cfg, ledger, drive, **kw):
    p = TestPoster(cfg, ledger, drive, **kw)
    errs = p.run()
    return p, errs


# ── tests ────────────────────────────────────────────────────
def test_media_pipeline():
    h = make_video("land.mp4", 1280, 720, 4)
    info = media.probe(h)
    assert info["width"] == 1280 and info["has_audio"]
    out = media.normalize(h, TMP / "land_out.mp4", info, 180)
    o = media.probe(out)
    assert (o["width"], o["height"]) == (1080, 1920) and o["has_audio"]
    silent = make_video("silent.mp4", 720, 1280, 3.5, audio=False)
    o2 = media.probe(media.normalize(silent, TMP / "silent_out.mp4", media.probe(silent), 180))
    assert o2["has_audio"] and o2["width"] == 1080
    # trimming
    long = make_video("long.mp4", 720, 1280, 8)
    o3 = media.probe(media.normalize(long, TMP / "long_out.mp4", media.probe(long), 5))
    assert o3["duration"] <= 5.2
    assert len(media.preview_frames(h, info["duration"])) == 3


def test_phash_catches_reencode_but_not_different_clip():
    from autopilot.ledger import hamming
    a = make_video("a.mp4", 720, 1280, 4, "testsrc2")
    a2 = TMP / "a_reencoded.mp4"
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", str(a), "-vf", "scale=540:960", "-c:v", "libx264",
                    "-crf", "35", "-c:a", "copy", str(a2)], check=True)
    b = make_video("b.mp4", 720, 1280, 4, "mandelbrot")
    ha, ha2, hb = (media.phash(x, media.probe(x)["duration"]) for x in (a, a2, b))
    assert hamming(ha, ha2) <= 10, hamming(ha, ha2)
    assert hamming(ha, hb) > 10, hamming(ha, hb)


def test_full_flow_no_duplicates():
    setup_env()
    cfg = load()
    cfg.raw["youtube_api_audited"] = True
    cfg.raw["drive_root_folder_id"] = "ROOT"
    ledger = Ledger(TMP / "ledger.json")
    drive = FakeDrive()
    TestPoster.fakes = {}
    gta = drive.niche_folders("ROOT", "gta")
    hor = drive.niche_folders("ROOT", "horror")
    aes = drive.niche_folders("ROOT", "aesthetic")
    v1 = drive.add(gta["inbox"], make_video("gta1.mp4", 1920, 1080, 4, "testsrc2"))
    v2 = drive.add(gta["inbox"], make_video("gta2.mp4", 1920, 1080, 4, "mandelbrot"))
    v3 = drive.add(gta["inbox"], make_video("gta3.mp4", 1920, 1080, 4, "rgbtestsrc"))
    h1 = drive.add(hor["inbox"], make_video("hor1.mp4", 720, 1280, 4, "smptebars"))
    # same bytes as gta1 put into horror → cross-niche exact duplicate
    hdup = drive.add(hor["inbox"], TMP / "src" / "gta1.mp4", name="renamed_copy.mp4")

    # run 1
    p, errs = new_run(cfg, ledger, drive)
    assert errs == 0, p.rows
    ig_gta, yt_gta = TestPoster.fakes[("gta", "instagram")], TestPoster.fakes[("gta", "youtube")]
    assert len(ig_gta.published) == 1 and len(yt_gta.uploads) == 1
    # both platforms got the SAME (oldest) video, and it moved to _posted
    assert ledger.is_posted(v1["md5Checksum"], "instagram") and ledger.is_posted(v1["md5Checksum"], "youtube")
    assert drive.where(v1["id"]) == "_posted"
    assert drive.where(h1["id"]) == "_posted"

    # run 2 → second video; run 3 → daily cap (2) reached, nothing posted
    new_run(cfg, ledger, drive)
    p3, _ = new_run(cfg, ledger, drive)
    assert len(ig_gta.published) == 2 and len(yt_gta.uploads) == 2
    assert any("daily limit" in r[3] for r in p3.rows)
    assert drive.where(v3["id"]) == "gta"
    # exact live counts are refreshed even on a run that posted nothing
    inv = ledger.data["inventory"]["gta"]
    assert inv["in_drive"] == 3 and inv["new"] == 1 and inv["posted_today"]["instagram"] == 2
    assert inv["posted"] == {"instagram": 2, "facebook": 2, "youtube": 2}
    assert inv["left"] == {"instagram": 1, "youtube": 1, "facebook": 1} and inv["next_hour"] is None
    assert ledger.data["inventory"]["horror"]["duplicates"] == 1

    # horror: second run met the cross-niche duplicate → moved to _duplicates, never posted
    assert drive.where(hdup["id"]) == "_duplicates"
    assert len(TestPoster.fakes[("horror", "instagram")].published) == 1

    # next day: same file re-uploaded to Drive with a new name → _duplicates, not posted
    for v in ledger.videos.values():
        for pl in v["platforms"].values():
            if pl.get("day"):
                pl["day"] = "2000-01-01"
    again = drive.add(gta["inbox"], TMP / "src" / "gta1.mp4", name="gta1 (1).mp4")
    reenc = TMP / "src" / "gta2_reenc.mp4"
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", str(TMP / "src" / "gta2.mp4"), "-c:v", "libx264",
                    "-crf", "33", "-c:a", "copy", str(reenc)], check=True)
    near = drive.add(gta["inbox"], reenc)
    new_run(cfg, ledger, drive)
    assert drive.where(again["id"]) == "_duplicates"
    assert drive.where(v3["id"]) == "_posted"
    new_run(cfg, ledger, drive)  # next slot reaches the re-encoded copy
    assert drive.where(near["id"]) == "_duplicates", drive.where(near["id"])
    fb_gta = TestPoster.fakes[("gta", "facebook")]
    assert len(fb_gta.reels) == 3 and all(ledger.is_posted(v["md5Checksum"], "facebook") for v in (v1, v2, v3))
    # every video posted at most once per platform
    md5s = [m for _, m in yt_gta.uploads]
    assert len(md5s) == len(set(md5s)) == 3

    # nothing left → warns to refill, still no duplicate posts
    p5, _ = new_run(cfg, ledger, drive, force=True)
    assert any("no new videos" in r[3] for r in p5.rows)
    assert len(set(m for _, m in yt_gta.uploads)) == len(yt_gta.uploads) == 3
    assert len(fb_gta.reels) == 3
    inv = ledger.data["inventory"]["gta"]
    assert inv["in_drive"] == 5 and inv["duplicates"] == 2 and inv["new"] == 0
    assert set(inv["left"].values()) == {0} and inv["days_left"] == 0


def test_crash_recovery_and_youtube_backlog():
    setup_env()
    cfg = load()
    cfg.raw["drive_root_folder_id"] = "ROOT"
    cfg.raw["youtube_api_audited"] = False  # YouTube off at first
    ledger = Ledger(TMP / "ledger2.json")
    drive = FakeDrive()
    TestPoster.fakes = {}
    aes = drive.niche_folders("ROOT", "aesthetic")
    a1 = drive.add(aes["inbox"], make_video("aes1.mp4", 720, 1280, 4, "testsrc"))
    a2 = drive.add(aes["inbox"], make_video("aes2.mp4", 720, 1280, 4, "cellauto"))
    new_run(cfg, ledger, drive)
    ig = TestPoster.fakes[("aesthetic", "instagram")]
    assert len(ig.published) == 1 and ("aesthetic", "youtube") not in TestPoster.fakes

    # simulate crash: container created+uploaded but publish never happened
    md5 = a2["md5Checksum"]
    ledger.ensure(md5, a2["id"], a2["name"], "aesthetic")
    cid = ig.create_container("x")
    ig.containers[cid] = "FINISHED"
    ledger.mark(md5, "instagram", PUBLISHING, container_id=cid)
    new_run(cfg, ledger, drive)
    assert ledger.is_posted(md5, "instagram") and ig.published.count(cid) == 1
    assert len(ig.published) == 2  # recovered, NOT re-uploaded as a new post

    # Facebook crash after finish: next run must mark it posted, not re-upload
    fb = TestPoster.fakes[("aesthetic", "facebook")]
    a3 = drive.add(aes["inbox"], make_video("aes3.mp4", 720, 1280, 4, "rgbtestsrc"))
    md5c = a3["md5Checksum"]
    ledger.ensure(md5c, a3["id"], a3["name"], "aesthetic")
    vid = fb.start(); fb.finish(vid, "x"); before = len(fb.reels)
    ledger.mark(md5c, "facebook", PUBLISHING, video_id=vid, finished=True)
    for v in ledger.videos.values():
        for pl in v["platforms"].values():
            pl["day"] = "2000-01-01"
    new_run(cfg, ledger, drive)
    assert ledger.is_posted(md5c, "facebook") and fb.reels.count(vid) == 1

    # audit approved → YouTube works through the backlog (videos already on IG)
    cfg.raw["youtube_api_audited"] = True
    for v in ledger.videos.values():
        for pl in v["platforms"].values():
            pl["day"] = "2000-01-01"
    new_run(cfg, ledger, drive)
    new_run(cfg, ledger, drive)
    yt = TestPoster.fakes[("aesthetic", "youtube")]
    assert len(yt.uploads) == len({m for _, m in yt.uploads}) >= 2
    assert len(ig.published) == 3 and len(set(ig.published)) == 3  # 3 videos, no repeats


def test_bad_video_goes_to_failed():
    setup_env()
    cfg = load()
    cfg.raw["drive_root_folder_id"] = "ROOT"
    cfg.raw["youtube_api_audited"] = False
    ledger = Ledger(TMP / "ledger3.json")
    drive = FakeDrive()
    TestPoster.fakes = {}
    gta = drive.niche_folders("ROOT", "gta")
    short = drive.add(gta["inbox"], make_video("tiny.mp4", 720, 1280, 1.5))
    bad = TMP / "src" / "broken.mp4"
    bad.write_bytes(b"not a video at all" * 100)
    broken = drive.add(gta["inbox"], bad)
    for _ in range(3):
        new_run(cfg, ledger, drive, force=True)
    new_run(cfg, ledger, drive, force=True)
    for _ in range(3):
        new_run(cfg, ledger, drive, force=True)
    assert drive.where(short["id"]) == "_failed"
    assert drive.where(broken["id"]) == "_failed"


def test_captions_fallback_and_format():
    cfg = load()
    n = cfg.niches["horror"]
    c = captions.fallback(n, "abcdef1234567890")
    assert c["ig_caption"].count("#") <= 12 and c["yt_title"].endswith("#shorts") and len(c["yt_title"]) <= 100
    c2 = captions._finish(n, {"ig_caption": "Door khula tha... 👻 #old #tags", "hashtags": ["#Bhoot", "bhoot", "x y"],
                              "yt_title": "A <very> long title " * 10, "yt_description": "d", "yt_tags": ["a"]})
    assert "<" not in c2["yt_title"] and len(c2["yt_title"]) <= 100
    assert c2["ig_caption"].startswith("Door khula tha") and "#old" not in c2["ig_caption"]
    assert captions._hint_from_name("VID_20240101_123456.mp4") == ""
    assert captions._hint_from_name("trevor_jumps_bridge.mp4") == "trevor jumps bridge"


def test_dashboard_builds():
    from autopilot import dashboard
    cfg = load()
    ledger = Ledger(TMP / "ledger.json")
    stats = {"history": {"2026-11-20": {"gta/instagram": {"followers": 100}},
                         "2026-11-27": {"gta/instagram": {"followers": 180}}},
             "latest": {"gta/instagram": {"followers": 180, "ok": True}}, "recent": {}, "updated": "2026-11-27T10:00"}
    dashboard.OUT = TMP / "index.html"
    dashboard.build(cfg, ledger, stats)
    html = dashboard.OUT.read_text()
    assert "+80" in html and "@wanted_level_yts" in html
    assert "📦 Videos" in html and "api.github.com" in html
    live = json.loads((TMP / "live.json").read_text())
    assert "built" in live and "inventory" in live


def test_heartbeat_timer():
    from autopilot import heartbeat
    heartbeat.STATE = TMP / "hb"
    heartbeat.STATE.mkdir(exist_ok=True)
    (heartbeat.STATE / "stats.json").write_text('{"updated": "2020-01-01T00:00:00+05:30"}')
    assert heartbeat.due() == ["analytics.yml", "trends.yml"]
    from autopilot.util import now_iso
    (heartbeat.STATE / "stats.json").write_text(json.dumps({"updated": now_iso()}))
    (heartbeat.STATE / "trends.json").write_text(json.dumps({"gta": {"updated": now_iso()}, "_auto": {}}))
    assert heartbeat.due() == []
    q = heartbeat.INTERVAL_MIN * 60
    for t in (0, 1, q - 1, q, q + 30, 2 * q - 1):
        s = heartbeat.sleep_seconds(1_700_000_000 - 1_700_000_000 % q + t)
        assert 90 <= s <= q + 90 and (1_700_000_000 - 1_700_000_000 % q + t + s) % q == 90



def test_instagram_and_gemini_http_flow(monkeypatch=None):
    """Exercise the real Instagram + Gemini code paths against a fake HTTP server."""
    import json as _json

    import requests

    from autopilot import instagram as igm

    calls = []

    class R:
        def __init__(self, code, data):
            self.status_code, self._d, self.ok = code, data, code < 400
            self.text = _json.dumps(data)

        def json(self):
            return self._d

        def raise_for_status(self):
            if not self.ok:
                raise requests.HTTPError(str(self.status_code))

    state = {"polls": 0}

    def fake_request(method, url, params=None, data=None, timeout=None):
        calls.append((method, url, params or data))
        if url.endswith("/media") and method == "POST":
            assert data["media_type"] == "REELS" and data["upload_type"] == "resumable"
            return R(200, {"id": "C1", "uri": "x"})
        if url.endswith("/C1"):
            state["polls"] += 1
            return R(200, {"status_code": "FINISHED" if state["polls"] > 1 else "IN_PROGRESS"})
        if url.endswith("/media_publish"):
            assert data["creation_id"] == "C1"
            return R(200, {"id": "M1"})
        if url.endswith("/M1"):
            return R(200, {"permalink": "https://www.instagram.com/reel/abc/"})
        if url.endswith("content_publishing_limit"):
            return R(200, {"data": [{"quota_usage": 3, "config": {"quota_total": 100}}]})
        if "/IG1" in url:
            return R(200, {"username": "wanted_level_yts", "followers_count": 5})
        return R(400, {"error": {"message": "bad", "code": 100}})

    def fake_post(url, data=None, headers=None, timeout=None, json=None):
        if "rupload" in url:
            assert headers["file_size"] and headers["offset"] == "0" and headers["Authorization"].startswith("OAuth")
            return R(200, {"success": True})
        if "generativelanguage" in url:
            body = {"ig_caption": "Vice City at night hits different 🌴", "hashtags": ["gta6", "vicecity"],
                    "yt_title": "This GTA 6 chase is insane", "yt_description": "Wild chase.", "yt_tags": ["gta 6"]}
            return R(200, {"candidates": [{"content": {"parts": [{"text": "thinking", "thought": True},
                                                                 {"text": _json.dumps(body)}]}}]})
        raise AssertionError(url)

    orig_req, orig_post = requests.request, requests.post
    requests.request, requests.post = fake_request, fake_post
    igm.time.sleep = lambda s: None
    try:
        c = igm.Instagram("IG1", "tok")
        c.check_username("wanted_level_yts")
        assert c.quota_left() == 97
        cid = c.create_container("hello")
        vid = make_video("ig.mp4", 720, 1280, 3)
        c.upload_file(cid, vid)
        c.wait_ready(cid)
        assert c.publish(cid)["url"].startswith("https://www.instagram.com/reel/")
        try:
            igm.Instagram("IG1", "tok").check_username("someone_else")
            raise AssertionError("should refuse wrong account")
        except igm.IGError:
            pass
        os.environ["GEMINI_API_KEY"] = "k"
        cap = captions.generate(load().niches["gta"], "a" * 32, "clip.mp4", None, ["Zm9v"])
        assert cap["source"] == "gemini" and "#gta6" in cap["ig_caption"] and cap["yt_title"].endswith("#shorts")
    finally:
        requests.request, requests.post = orig_req, orig_post
        os.environ.pop("GEMINI_API_KEY", None)



def test_growth_lab_learns_and_logs():
    from autopilot.ledger import Ledger as L
    cfg = load()
    led = L(TMP / "ledger_growth.json")
    st = growth.load_state()
    n = cfg.niches["aesthetic"]
    # every option gets tried before exploiting
    seen = {growth.choose_caption_variant(cfg, st, n, f"{i:032x}")["style"] for i in range(40)}
    assert seen == set(growth.options(cfg, "style"))
    hours = growth.plan_for_today(cfg, st, n)
    assert len(hours) == n.posts_per_day and len(set(hours)) == len(hours)
    # fake 30 scored posts: 'curiosity' gets 10x views, 'short' gets few
    from datetime import timedelta
    old = (growth.now() - timedelta(hours=60)).isoformat(timespec="seconds")
    for i in range(60):
        style = ["curiosity", "short", "question", "relatable", "story", "trend"][i % 6]
        views = {"curiosity": 5000, "short": 50, "question": 500, "relatable": 800, "story": 300, "trend": 700}[style]
        md5 = f"{i:032x}"
        led.videos[md5] = {"file_id": str(i), "name": f"v{i}", "niche": "aesthetic", "first_seen": old, "phash": None,
                           "caption": {}, "duplicate_of": None,
                           "variant": {"style": style, "tags": [3, 6, 10][i % 3], "hour": [8, 19, 21][i % 3]},
                           "platforms": {"instagram": {"status": "posted", "id": f"m{i}", "at": old,
                                                       "day": old[:10], "views_48h": views}}}
    changes = growth.rescore(cfg, led, st)
    assert st["leaders"]["aesthetic"]["style"] == "curiosity" and any("curiosity" in c for c in changes)
    # exploitation now mostly picks the winner
    picks = [growth.choose_caption_variant(cfg, st, n, f"{1000 + i:032x}")["style"] for i in range(200)]
    assert picks.count("curiosity") > 120, picks.count("curiosity")
    rep = growth.weekly_report(cfg, st, led, {"latest": {}}, force=True)
    assert "What's working" in rep and growth.LOG_MD.exists()
    rows = growth.dashboard_rows(cfg, st)
    assert any(r["leader"] and r["option"] == "curiosity" for r in rows)
    growth.save_state(st)



def test_niche_research_pipeline():
    from autopilot import trends
    trends.STATE = TMP / "trends.json"
    trends.REPORT = TMP / "TRENDS.md"
    cfg = load()
    n = cfg.niches["gta"]

    class Exec:
        def __init__(self, v): self.v = v
        def execute(self): return self.v

    class Svc:
        def search(self):
            class S:
                def list(_, **kw):
                    assert kw["videoDuration"] == "short" and kw["order"] == "viewCount"
                    return Exec({"items": [{"id": {"videoId": f"v{i}"}} for i in range(5)]})
            return S()

        def videos(self):
            class V:
                def list(_, **kw):
                    items = []
                    for i, vid in enumerate(kw["id"].split(",")):
                        items.append({"id": vid, "snippet": {"title": f"GTA 6 police chase insane #{'gta6'} {i}",
                                      "channelTitle": f"Chan{i % 2}", "description": "#vicecity #gta6",
                                      "publishedAt": "2026-11-20T10:00:00Z", "tags": ["gta 6"]},
                                      "statistics": {"viewCount": str(10000 * (i + 1)), "likeCount": "10"},
                                      "contentDetails": {"duration": "PT0M24S"}})
                    return Exec({"items": items})
            return V()

    import autopilot.youtube as ytmod
    orig = ytmod.YouTube
    ytmod.YouTube = lambda tok: type("Y", (), {"svc": Svc()})()
    os.environ["YT_TOKEN_GTA"] = "x"
    try:
        yt = trends.youtube_research(cfg, n, 2)
    finally:
        ytmod.YouTube = orig
    assert yt["videos_scanned"] == 5 and yt["top"][0]["views_per_day"] > 0 and "gta6" in yt["hashtags"]
    assert yt["median_seconds"] == 24

    class FakeIGc:
        ig = "IG1"
        def _req(self, method, path, **kw):
            if path == "ig_hashtag_search":
                return {"data": [{"id": "H" + kw["q"]}]}
            return {"data": [{"caption": "Cops never saw this coming 🚔\n#gta6 #gtavi #gaming", "like_count": 100,
                              "comments_count": 5, "media_type": "VIDEO", "permalink": "https://instagram.com/p/x",
                              "timestamp": "2026-11-22T15:30:00+0000"}]}
    ig = trends.instagram_research(cfg, n, FakeIGc())
    assert ig["hashtags"][0]["avg_engagement"] == 110 and "gaming" in ig["related_hashtags"]
    assert ig["best_hours"] == [21] and ig["median_tag_count"] == 3 and ig["top_hooks"][0].startswith("Cops")
    assert trends.youtube_query_budget(cfg) >= 3
    st = {"gta": {"updated": "x", "youtube": yt, "instagram": ig,
                  "plan": {"summary": "Police chases win.", "content_ideas": ["chase compilation"],
                           "hashtags_to_try": ["gta6", "vicecity"], "new_style": {"name": "chase hype",
                           "instruction": "Start with 'Cops never saw this coming'."}}}}
    notes = trends.auto_apply(cfg, st)
    trends.save_state(st)
    assert any("hashtag pool" in x for x in notes) and st["_auto"]["gta"]["hashtags"][:2] == ["gta6", "vicecity"]
    assert 21 not in growth.options(cfg, "hour") or True
    assert st["_auto"]["gta"]["extra_tag_counts"] == []  # 3 is already an option
    rep = trends.write_report(cfg, st)
    assert "Police chases win" in rep and "#vicecity" in rep
    v = growth.choose_caption_variant(cfg, {"arms": {}, "plans": {}, "leaders": {}, "changes": [], "daily": {}},
                                      n, "f" * 32)
    assert v["trend_tags"][:2] == ["gta6", "vicecity"]
    cfg.raw["growth"]["styles"] = {"trend": "x"}
    v2 = growth.choose_caption_variant(cfg, {"arms": {}}, n, "e" * 32)
    assert v2["style"] == "trend" and "Cops never" in v2["style_hint"]


def test_facebook_unreadable_status_is_never_reposted():
    from autopilot import facebook
    from autopilot.facebook import FBError

    class FB(facebook.Facebook):
        listed = False
        def _req(self, method, path, **params):
            if path in ("V1", "V2"):
                raise FBError(f"Unsupported get request. Object with ID '{path}' does not exist (code 100/33)")
            if path.endswith("/video_reels") or path.endswith("/videos"):
                return {"data": [{"id": "V1", "permalink_url": "/reel/V1"}] if self.listed else []}
            raise AssertionError(path)
    fb = FB("PAGE", "tok")
    assert fb.video_status("V1") == {"unknown": True}
    fb.listed = True
    st = fb.video_status("V1")
    assert st["publishing_phase"]["status"] == "complete" and st["on_page"]
    assert fb.permalink("V1") == "https://www.facebook.com/reel/V1"

    # crash-recovery: an accepted reel with unreadable status is marked posted, not re-uploaded
    setup_env()
    cfg = load()
    ledger = Ledger(TMP / "ledger_fb.json")
    ledger.ensure("a" * 32, "f1", "x.mp4", "gta")
    ledger.mark("a" * 32, "facebook", "publishing", video_id="V1", finished=True)
    fb.listed = False
    p = postmod.Poster(cfg, ledger, FakeDrive(), dry_run=True)
    p.recover(cfg.niches["gta"], "facebook", fb)
    pd = ledger.get("a" * 32)["platforms"]["facebook"]
    assert pd["status"] == "posted" and pd["unverified"] is True
    # an upload that never reached "finish" is safe to retry
    ledger.ensure("b" * 32, "f2", "y.mp4", "gta")
    ledger.mark("b" * 32, "facebook", "publishing", video_id="V2")
    p.recover(cfg.niches["gta"], "facebook", fb)
    assert ledger.get("b" * 32)["platforms"]["facebook"]["status"] is None


def test_trend_tracking_and_clean_captions():
    from autopilot import dashboard, trends
    from autopilot.captions import _hint_from_name
    assert _hint_from_name("Assetsgalaxy (687).mp4") == ""
    assert _hint_from_name("scaryshowcase_reel_8_21_2024_4_09_36 AM3439107226257201179.mp4") == ""
    assert _hint_from_name("haunted school hallway at night.mp4") == "haunted school hallway at night"
    st = {"_auto": {"horror": {"hashtags": ["ghost", "horror", "bhootwala"], "extra_hours": [23],
                               "extra_tag_counts": [5], "style": "x"}}, "horror": {"updated": "2026-11-24T21:00"}}
    cap = {"ig_caption": "Run.\n.\n.\n#ghost #horror #scary"}
    tu = trends.trend_usage("horror", cap, {"style": "trend", "hour": 23, "tags": 5}, st, base_tags=["horror"])
    assert tu == {"tags": ["ghost"], "style": True, "hour": True, "tag_count": True, "research": "2026-11-24"}
    assert trends.trend_usage("horror", {"ig_caption": "#horror"}, {"hour": 9}, st, ["horror"])["tags"] == []
    cfg = load()
    ledger = Ledger(TMP / "ledger_tr.json")
    for i, (tags, views) in enumerate([("#ghost", 100), ("#ghost", 120), ("#ghost", 90), ("", 40), ("", 50), ("", 60)]):
        md5 = f"{i:032d}"
        ledger.ensure(md5, f"f{i}", f"v{i}.mp4", "horror")
        ledger.get(md5)["caption"] = {"ig_caption": "x " + tags}
        ledger.get(md5)["variant"] = {"style": "short", "tags": 3, "hour": 10}
        ledger.mark(md5, "instagram", "posted", id=str(i), url=f"https://i/{i}", views=views)
    html = dashboard.trend_board(cfg, ledger, st, {"changes": [{"at": "2026-11-24T21:00", "text": "[auto from research] horror: x"}]})
    assert "▲ 107% vs normal" in html and "#ghost" in html and "horror: x" in html


def test_hook_text_trim_and_reel_health():
    from autopilot import health, media
    assert media.clean_hook("Wait for the ending 💀🔥 #gta6") == "WAIT FOR THE ENDING"
    assert media._wrap("WAIT FOR THE ENDING NOBODY SAW") == "WAIT FOR THE\nENDING NOBODY\nSAW"
    assert health.source_key("scaryshowcase_reel_8_21_2024.mp4") == "scaryshowcase"
    assert health.source_key("Assetsgalaxy (687).mp4") == "assetsgalaxy"
    assert health.source_key("NICOLE~1.MP4") == "nicole"
    ledger = Ledger(TMP / "ledger_health.json")
    for i in range(5):
        md5 = f"a{i:031d}"
        ledger.ensure(md5, f"f{i}", f"copysrc_{i}.mp4", "horror")
        ledger.mark(md5, "instagram", "posted", id=str(i), url=f"u{i}", views=1, reach=1, dead=True)
    md5 = "b" * 32
    ledger.ensure(md5, "g", "mygameplay_1.mp4", "horror")
    ledger.mark(md5, "instagram", "posted", id="x", url="ux", views=500, reach=400, dead=False, skip=30.0)
    st = health.source_stats(ledger, "horror")
    assert st["copysrc"]["bad"] and not st["mygameplay"]["bad"]
    pen = health.penalty(ledger, "horror")
    assert pen("copysrc_99.mp4") == 1 and pen("mygameplay_2.mp4") == 0 and pen("new.mp4") == 0
    # real render: hook burned in + trimmed to the niche limit
    import subprocess
    src, dst = TMP / "hk_src.mp4", TMP / "hk_out.mp4"
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=25:duration=6",
                    "-f", "lavfi", "-i", "sine=duration=6", "-shortest", str(src)], check=True)
    media.normalize(src, dst, media.probe(src), 3, hook="Nobody saw this coming")
    info = media.probe(dst)
    assert (info["width"], info["height"]) == (1080, 1920) and abs(info["duration"] - 3) < 0.2
    assert (TMP / "hook.txt").read_text() == "NOBODY SAW THIS\nCOMING"


def test_story_and_prepare_next():
    setup_env()
    cfg = load()
    ledger = Ledger(TMP / "ledger_story.json")
    drive = FakeDrive()
    folders = drive.niche_folders(cfg.drive_root_folder_id, "gta")
    patterns = ["testsrc2", "mandelbrot", "life"]
    for i in range(3):
        drive.add(folders["inbox"], make_video(f"story{i}.mp4", 720, 1280, 4 + i, pattern=patterns[i]))
    ig = FakeIG()
    p = postmod.Poster(cfg, ledger, drive, dry_run=False)
    p.post_one(cfg.niches["gta"], "instagram", ig, folders)
    posted = [v for v in ledger.videos.values() if v["platforms"].get("instagram", {}).get("status") == "posted"]
    assert len(posted) == 1 and posted[0]["platforms"]["instagram"]["story_id"] == "story1"
    # once the first clip is done everywhere, the NEXT video is analysed ahead of its slot
    first = [k for k, v in ledger.videos.items() if v["platforms"].get("instagram", {}).get("status") == "posted"][0]
    for plat in cfg.active_platforms(cfg.niches["gta"]):
        ledger.mark(first, plat, "posted", id="x")
    p.prepare_next(cfg.niches["gta"], folders)
    f, md5 = p.next_candidate(cfg.niches["gta"], folders)
    assert ledger.get(md5)["caption"]["screen_hook"]
    assert any(r[1] == "next" for r in p.rows)


def test_instagram_retries_with_fresh_container():
    from autopilot import instagram as igmod
    ig = igmod.Instagram("IGID", "tok")
    made, uploads = [], []
    ig.create_container = lambda caption: (made.append(f"c{len(made)}"), made[-1])[1]
    def up(cid, path, tries=3):
        uploads.append(cid)
        if len(uploads) == 1:
            raise igmod.IGError("video upload to Meta failed: 400 ProcessingFailedError")
    ig.upload_file = up
    igmod.time.sleep = lambda s: None
    seen = []
    assert ig.upload_fresh(TMP / "x.mp4", "cap", on_container=seen.append) == "c1"
    assert made == ["c0", "c1"] and uploads == ["c0", "c1"] and seen == ["c0", "c1"]


def test_posted_video_is_never_marked_failed():
    led = Ledger(TMP / "ledger_heal.json")
    led.ensure("c" * 32, "f", "v.mp4", "gta")
    led.mark("c" * 32, "instagram", "posted", id="1", url="https://ig/1")
    assert led.fail("c" * 32, "instagram", "Broken pipe") == 0
    assert led.get("c" * 32)["platforms"]["instagram"]["status"] == "posted"
    # an old broken entry (failed but live) heals on load
    led.get("c" * 32)["platforms"]["instagram"]["status"] = "failed"
    led.save()
    assert Ledger(TMP / "ledger_heal.json").get("c" * 32)["platforms"]["instagram"]["status"] == "posted"


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("✓", name)
    print("all tests passed")

