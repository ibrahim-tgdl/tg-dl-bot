"""yt-dlp wrapper: best quality that fits Telegram's bot upload limit."""
from __future__ import annotations

import os
import re
import time
import shutil
import subprocess
import uuid
from dataclasses import dataclass
from typing import Callable, Optional

import yt_dlp

MAX_UPLOAD = 48 * 1024 * 1024  # Bot API caps bot uploads at 50 MB; keep headroom
URL_RE = re.compile(r"https?://[^\s<>\"']+", re.I)
YT_RE = re.compile(r"(youtube\.com|youtu\.be)", re.I)

BASE = {
    "quiet": True,
    "no_warnings": True,
    "noplaylist": True,
    "noprogress": True,
    "restrictfilenames": True,
    "trim_file_name": 70,
    "retries": 3,
    "fragment_retries": 3,
    "socket_timeout": 25,
    "cachedir": False,
    "overwrites": True,
    "nocheckcertificate": True,
    "extractor_retries": 2,
    "concurrent_fragment_downloads": 4,
}

IMAGE_EXTS = {"jpg", "jpeg", "png", "webp", "gif", "avif"}


class DownloadError(Exception):
    pass


@dataclass
class MediaInfo:
    title: str
    duration: int
    uploader: str
    webpage_url: str
    is_live: bool
    kind: str = "video"  # video | audio | images


@dataclass
class Job:
    path: str
    title: str
    kind: str  # audio | video
    size: int
    duration: int
    width: int
    height: int
    note: str = ""


def _common_opts(cookiefile: Optional[str], proxy: Optional[str]) -> dict:
    opts = dict(BASE)
    if cookiefile and os.path.exists(cookiefile):
        opts["cookiefile"] = cookiefile
    if proxy:
        opts["proxy"] = proxy
    return opts


def _size(f: dict) -> Optional[int]:
    s = f.get("filesize") or f.get("filesize_approx")
    if s:
        return int(s)
    tbr = f.get("tbr") or f.get("vbr") or f.get("abr")
    dur = f.get("duration") or 0
    if tbr and dur:
        return int(float(tbr) * 1000 / 8 * float(dur))
    return None


def _best_audio(fmts: list) -> Optional[dict]:
    cands = [
        f for f in fmts
        if (f.get("vcodec") in (None, "none")) and (f.get("acodec") not in (None, "none"))
    ]
    if not cands:
        return None
    return max(cands, key=lambda f: (f.get("ext") == "m4a", f.get("abr") or f.get("tbr") or 0))


def _video_plans(info: dict, limit: int) -> list:
    """Candidate formats ordered best-first, filtered to what plausibly fits."""
    fmts = [dict(f, duration=f.get("duration") or info.get("duration"))
            for f in (info.get("formats") or [])]
    audio = _best_audio(fmts)
    a_size = _size(audio) if audio else 0

    by_h: dict = {}
    for f in fmts:
        if f.get("vcodec") in (None, "none"):
            continue
        h = f.get("height") or 0
        cur = by_h.get(h)
        score = (f.get("tbr") or 0, 1 if f.get("ext") == "mp4" else 0)
        if cur is None or score > (cur.get("tbr") or 0, 1 if cur.get("ext") == "mp4" else 0):
            by_h[h] = f

    plans = []
    for h in sorted(by_h, reverse=True):
        v = by_h[h]
        vs = _size(v)
        est = None if vs is None else vs + (a_size or 0)
        needs_audio = v.get("acodec") in (None, "none")
        if needs_audio and audio and audio.get("format_id") != v.get("format_id"):
            fmt = f"{v['format_id']}+{audio['format_id']}"
        else:
            fmt = v["format_id"]
        plans.append({"fmt": fmt, "height": h, "est": est})

    for f in fmts:  # progressive single-file fallbacks
        if f.get("vcodec") not in (None, "none") and f.get("acodec") not in (None, "none"):
            plans.append({"fmt": f["format_id"], "height": f.get("height") or 0, "est": _size(f)})

    fits = [p for p in plans if p["est"] is not None and p["est"] <= limit * 1.4]
    unknown = [p for p in plans if p["est"] is None]
    rest = [p for p in plans if p["est"] is not None and p["est"] > limit]

    if fits:
        order = sorted(fits, key=lambda p: -p["est"])
    else:
        order = sorted(unknown, key=lambda p: -p["height"])
    seen, out = set(), []
    for p in order + rest:
        if p["fmt"] in seen:
            continue
        seen.add(p["fmt"])
        out.append(p)
    return out


def probe(url: str, cookiefile: Optional[str] = None, proxy: Optional[str] = None) -> MediaInfo:
    opts = _common_opts(cookiefile, proxy)
    opts["skip_download"] = True
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=False)
    except yt_dlp.utils.DownloadError as e:
        meta = _oembed(url) if YT_RE.search(url) else None
        if meta:
            return MediaInfo(title=meta.get("title") or "يوتيوب", duration=0,
                             uploader=meta.get("author_name") or "",
                             webpage_url=url, is_live=False, kind="video")
        raise DownloadError(_friendly(e)) from e
    if info.get("_type") == "playlist":
        entries = [e for e in (info.get("entries") or []) if e]
        if not entries:
            raise DownloadError("مفيش حاجة أتاحها اللينك ده.")
        info = entries[0]
    if info.get("is_live"):
        raise DownloadError("ده بث مباشر، مش هينفع أنزّله.")
    return MediaInfo(
        title=(info.get("title") or "بدون عنوان").strip(),
        duration=int(info.get("duration") or 0),
        uploader=(info.get("uploader") or info.get("channel") or "").strip(),
        webpage_url=info.get("webpage_url") or url,
        is_live=False,
        kind=_detect_kind(info),
    )


def _detect_kind(info: dict) -> str:
    """video | audio | images, so the bot can say what it found."""
    entries = [e for e in (info.get("entries") or []) if e]
    if entries:
        imgs = sum(1 for e in entries if (e.get("ext") or "").lower() in IMAGE_EXTS)
        if imgs and imgs >= max(1, len(entries) // 2):
            return "images"
    fmts = info.get("formats") or []
    has_video = any(f.get("vcodec") not in (None, "none") for f in fmts)
    has_audio = any(f.get("acodec") not in (None, "none") for f in fmts)
    has_img = any((f.get("ext") or "").lower() in IMAGE_EXTS for f in fmts)
    if not has_video and has_img:
        return "images"
    if not has_video and has_audio:
        return "audio"
    return "video"


CLIENT_VARIANTS = [
    "youtube:player_client=tv",
    "youtube:player_client=tv_embedded",
    "youtube:player_client=android_vr",
    "youtube:player_client=android",
    "youtube:player_client=ios",
    "youtube:player_client=mweb",
    "youtube:player_client=web_embedded",
    "youtube:player_client=web_safari",
    "youtube:player_client=web_creator",
    "youtube:player_skip=webpage,configs",
]


def try_clients(url: str, cookiefile: Optional[str] = None) -> list:
    """Diagnostic: which yt-dlp YouTube clients get through from this host."""
    out = []
    for v in CLIENT_VARIANTS:
        opts = dict(BASE)
        opts.update({"skip_download": True, "extractor_args": {},
                     "extractor_retries": 0, "retries": 0})
        k, _, val = v.partition(":")
        key, _, value = val.partition("=")
        opts["extractor_args"] = {k: {key: [value]}}
        if cookiefile and os.path.exists(cookiefile):
            opts["cookiefile"] = cookiefile
        t0 = time.time()
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=False)
            fmts = len(info.get("formats") or [])
            out.append({"variant": v, "ok": True, "formats": fmts,
                        "seconds": round(time.time() - t0, 1)})
        except Exception as e:
            msg = str(e).split("\n")[0][:120]
            out.append({"variant": v, "ok": False, "error": msg,
                        "seconds": round(time.time() - t0, 1)})
    return out


def _oembed(url: str) -> Optional[dict]:
    """YouTube metadata without touching the player API (works from blocked IPs)."""
    try:
        import json as _json
        import urllib.parse
        import urllib.request
        u = "https://www.youtube.com/oembed?format=json&url=" + urllib.parse.quote(url, safe="")
        req = urllib.request.Request(u, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=15) as r:
            return _json.loads(r.read().decode("utf-8", "ignore"))
    except Exception:
        return None


def _friendly(err) -> str:
    msg = str(err)
    low = msg.lower()
    if "sign in to confirm" in low or "not a bot" in low:
        return ("يوتيوب رفض الاتصال دلوقتي (حجب مؤقت من عندهم). "
                "جرّب تاني بعد دقيقة، ولو فضل يرفض ابعت ملف cookies.txt بكلمة /cookies.")
    if "unsupported url" in low:
        return "اللينك ده مش مدعوم."
    if "private" in low:
        return "اللينك خاص (private)."
    if "unavailable" in low or "removed" in low:
        return "المحتوى مش متاح أو اتشال."
    if "geo" in low and "block" in low:
        return "المحتوى محجوب جغرافيًا."
    if "max-filesize" in low:
        return "الملف أكبر من حد تليجرام."
    return "مش عارف أنزّل اللينك ده: " + msg.split("\n")[0][:200]


def _mp3_bitrate(duration: int, limit: int) -> Optional[str]:
    if duration <= 0:
        return "192k"
    budget = limit * 0.92
    for br in (320, 256, 192, 160, 128, 96, 64):
        if duration * br * 1000 / 8 <= budget:
            return f"{br}k"
    return None


def _hook(cb: Optional[Callable]):
    def inner(d):
        if cb is None:
            return
        if d.get("status") == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            done = d.get("downloaded_bytes") or 0
            cb(done, total)
        elif d.get("status") == "finished":
            cb(1, 1)
    return inner


def _slideshow(imgs: list, audio: Optional[str], out_path: str, per_image: int = 3,
               max_dim: int = 1280, crf: int = 26) -> None:
    lst = out_path + ".txt"
    with open(lst, "w", encoding="utf-8") as fh:
        for p in imgs:
            fh.write("file '%s'\nduration %d\n" % (p.replace("'", "'\\''"), per_image))
        fh.write("file '%s'\n" % imgs[-1].replace("'", "'\\''"))
    vf = ("scale='if(gt(iw,ih),min(%d,iw),-2)':'if(gt(iw,ih),-2,min(%d,ih))',"
          "format=yuv420p" % (max_dim, max_dim))
    cmd = ["ffmpeg", "-y", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", lst]
    if audio:
        cmd += ["-i", audio]
    cmd += ["-vf", vf, "-r", "30", "-c:v", "libx264", "-preset", "veryfast", "-crf", str(crf)]
    if audio:
        cmd += ["-c:a", "aac", "-b:a", "128k", "-shortest"]
    cmd += [out_path]
    subprocess.run(cmd, check=True, timeout=1800)


def _download_images(url, info, title, opts, workdir) -> Job:
    """Photo post (TikTok/Instagram carousel): images + audio -> one mp4."""
    sub = os.path.join(workdir, "imgs")
    os.makedirs(sub, exist_ok=True)
    o = dict(opts)
    o.update({
        "format": "all",
        "ignore_no_formats_error": True,
        "noplaylist": False,
        "outtmpl": os.path.join(sub, "%(autonumber)03d.%(ext)s"),
    })
    try:
        with yt_dlp.YoutubeDL(o) as ydl:
            ydl.extract_info(url, download=True)
    except Exception:
        pass
    imgs = sorted(
        os.path.join(sub, f) for f in os.listdir(sub)
        if os.path.splitext(f)[1].lower().lstrip(".") in IMAGE_EXTS
    )
    if not imgs:
        raise DownloadError("مفيش صور أتاحها اللينك ده.")

    audio = None
    try:
        ao = dict(opts)
        ao.update({"format": "bestaudio/best",
                   "outtmpl": os.path.join(sub, "audio.%(ext)s")})
        with yt_dlp.YoutubeDL(ao) as ydl:
            ydl.extract_info(url, download=True)
        cands = [os.path.join(sub, f) for f in os.listdir(sub)
                 if f.startswith("audio.") and not f.endswith((".part", ".ytdl"))]
        if cands:
            audio = max(cands, key=os.path.getsize)
    except Exception:
        audio = None

    out = os.path.join(workdir, "slideshow.mp4")
    try:
        _slideshow(imgs, audio, out)
        if os.path.getsize(out) > MAX_UPLOAD:
            os.remove(out)
            _slideshow(imgs, audio, out, max_dim=720, crf=30)
    except Exception as e:
        raise DownloadError("مقدرتش أجمّع الصور في فيديو: " + str(e)[:120])
    if not os.path.exists(out):
        raise DownloadError("مقدرتش أجمّع الصور في فيديو.")
    size = os.path.getsize(out)
    if size > MAX_UPLOAD:
        raise DownloadError("الصور + الصوت أكبر من حد تليجرام 50 ميجا.")
    note = "صور + صوت، جمّعتهم في فيديو واحد." if audio else "صور، جمّعتهم في فيديو."
    return Job(path=out, title=title, kind="video", size=size, duration=0,
               width=0, height=0, note=note)


def download(
    url: str,
    kind: str,
    workdir: str,
    cookiefile: Optional[str] = None,
    proxy: Optional[str] = None,
    on_progress: Optional[Callable] = None,
) -> Job:
    """Download into workdir; returns a Job whose file fits under MAX_UPLOAD."""
    os.makedirs(workdir, exist_ok=True)
    opts = _common_opts(cookiefile, proxy)
    opts["outtmpl"] = os.path.join(workdir, "%(title).60s-%(id)s.%(ext)s")
    opts["progress_hooks"] = [_hook(on_progress)]

    try:
        with yt_dlp.YoutubeDL({**opts, "skip_download": True}) as ydl:
            info = ydl.extract_info(url, download=False)
    except yt_dlp.utils.DownloadError as e:
        raise DownloadError(_friendly(e)) from e
    if info.get("_type") == "playlist":
        entries = [e for e in (info.get("entries") or []) if e]
        if not entries:
            raise DownloadError("مفيش حاجة أتاحها اللينك ده.")
        info = entries[0]
    if info.get("is_live"):
        raise DownloadError("ده بث مباشر، مش هينفع أنزّله.")

    title = (info.get("title") or "media").strip()
    duration = int(info.get("duration") or 0)

    if kind == "audio":
        return _download_audio(url, title, duration, opts, workdir, on_progress)
    if kind == "images":
        return _download_images(url, info, title, opts, workdir)
    return _download_video(url, info, title, duration, opts, workdir)


def _download_audio(url, title, duration, opts, workdir, on_progress) -> Job:
    """Fast path: keep m4a/mp3 as-is; convert only when the source is opus/webm."""
    o = dict(opts)
    o.update({
        "format": "bestaudio[ext=m4a]/bestaudio[ext=mp3]/bestaudio/best",
        "outtmpl": os.path.join(workdir, "%(title).60s-%(id)s.%(ext)s"),
    })
    try:
        with yt_dlp.YoutubeDL(o) as ydl:
            ydl.extract_info(url, download=True)
    except yt_dlp.utils.DownloadError as e:
        raise DownloadError(_friendly(e)) from e

    files = [os.path.join(workdir, f) for f in os.listdir(workdir)]
    files = [f for f in files if not f.endswith((".part", ".ytdl"))]
    if not files:
        raise DownloadError("التنزيل خلص من غير ملف صوت.")
    path = max(files, key=os.path.getsize)
    ext = os.path.splitext(path)[1].lower()
    note = ""
    if ext not in (".m4a", ".mp3"):
        br = _mp3_bitrate(duration, MAX_UPLOAD)
        if br is None:
            raise DownloadError("الصوت أطول من إنه يتحمّل في حد تليجرام 50 ميجا.")
        mp3 = os.path.splitext(path)[0] + ".mp3"
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", path,
                        "-vn", "-c:a", "libmp3lame", "-b:a", br, mp3],
                       check=True, timeout=1800)
        os.remove(path)
        path = mp3
        if br != "320k":
            note = f"الصوت نزل بجودة {br.replace('k', ' kbps')} عشان يعدّي حد تليجرام (50 ميجا)."
    size = os.path.getsize(path)
    if size > MAX_UPLOAD:
        raise DownloadError("الملف أكبر من حد تليجرام حتى بأقل جودة صوت.")
    return Job(path=path, title=title, kind="audio", size=size, duration=duration,
               width=0, height=0, note=note)


def _download_video(url, info, title, duration, opts, workdir) -> Job:
    plans = _video_plans(info, MAX_UPLOAD)
    if not plans:
        raise DownloadError("مفيش فورمات فيديو متاح للينك ده.")
    last_err = None
    tried = 0
    for plan in plans:
        if tried >= 4:
            break
        tried += 1
        sub = os.path.join(workdir, uuid.uuid4().hex[:6])
        os.makedirs(sub, exist_ok=True)
        o = dict(opts)
        o.update({
            "format": plan["fmt"],
            "merge_output_format": "mp4",
            "max_filesize": MAX_UPLOAD,
            "outtmpl": os.path.join(sub, "%(title).60s-%(id)s.%(ext)s"),
        })
        try:
            with yt_dlp.YoutubeDL(o) as ydl:
                ydl.extract_info(url, download=True)
        except yt_dlp.utils.DownloadError as e:
            last_err = e
            shutil.rmtree(sub, ignore_errors=True)
            continue
        files = [os.path.join(sub, f) for f in os.listdir(sub)]
        files = [f for f in files if not f.endswith(".part")]
        if not files:
            shutil.rmtree(sub, ignore_errors=True)
            continue
        path = max(files, key=os.path.getsize)
        size = os.path.getsize(path)
        if size > MAX_UPLOAD:
            shutil.rmtree(sub, ignore_errors=True)
            continue
        if not path.lower().endswith(".mp4"):
            mp4 = os.path.splitext(path)[0] + ".mp4"
            try:
                subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", path,
                                "-c", "copy", mp4], check=True, timeout=600)
                os.remove(path)
                path = mp4
            except Exception:
                pass
        h = plan["height"] or 0
        note = ""
        best_h = max(p["height"] or 0 for p in plans)
        if h and best_h and h < best_h:
            note = (f"نزلتلك أعلى جودة تحت حد تليجرام 50 ميجا ({h}p). "
                    f"الجودة الأعلى ({best_h}p) أكبر من الحد.")
        elif not h:
            note = "نزلتلك أعلى جودة تحت حد تليجرام 50 ميجا."
        return Job(path=path, title=title, kind="video", size=size, duration=duration,
                   width=0, height=h, note=note)
    if last_err is not None:
        raise DownloadError(_friendly(last_err))
    raise DownloadError("مقدرتش أنزّل جودة تحت حد تليجرام 50 ميجا للفيديو ده.")
