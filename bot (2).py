"""Telegram downloader bot: link -> صوت / فيديو -> best quality under 50 MB."""
from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import shutil
import subprocess
import time
import uuid
from collections import defaultdict, deque

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    CallbackQuery,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

import downloader

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("bot")

TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
if not TOKEN:
    raise SystemExit("TELEGRAM_BOT_TOKEN is not set")

BASE_URL = (os.environ.get("WEBHOOK_BASE_URL") or os.environ.get("RENDER_EXTERNAL_URL") or "").rstrip("/")
PORT = int(os.environ.get("PORT", "8080"))
COOKIES_PATH = os.environ.get("COOKIES_FILE") or "/tmp/cookies.txt"
PROXY_URL = os.environ.get("PROXY_URL") or None
WARP_DIR = "/tmp/warp"
ALLOWED = {int(x) for x in os.environ.get("ALLOWED_USER_IDS", "").replace(" ", "").split(",") if x.isdigit()}
WORK_ROOT = os.environ.get("WORK_ROOT", "/tmp/tgdl")
RATE_MAX = int(os.environ.get("RATE_MAX", "12"))
RATE_WINDOW = 3600

os.makedirs(WORK_ROOT, exist_ok=True)

session = AiohttpSession(timeout=600)
bot = Bot(TOKEN, default=DefaultBotProperties(link_preview_is_disabled=True), session=session)
dp = Dispatcher()
router = Router()
dp.include_router(router)

PENDING: dict[str, dict] = {}
USAGE: dict[int, deque] = defaultdict(deque)
SEM = asyncio.Semaphore(2)

WELCOME = (
    "أهلًا يا صاحبي 👋\n\n"
    "ابعتلي أي لينك (يوتيوب، تيك توك، انستجرام، فيسبوك، تويتر، ساوند كلاود…) "
    "وهسألك تحبّه صوت ولا فيديو، وأنزّلهولك بأعلى جودة تسمح بيها تليجرام.\n\n"
    "/cookies — لو يوتيوب رفض السيرفر، ابعت ملف cookies.txt هنا.\n"
    "/id — رقم حسابك في تليجرام."
)


def _fmt_dur(sec: int) -> str:
    if not sec:
        return ""
    h, m, s = sec // 3600, (sec % 3600) // 60, sec % 60
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def _allowed(msg: Message) -> bool:
    if not ALLOWED:
        return True
    uid = msg.from_user.id if msg.from_user else 0
    if uid in ALLOWED:
        return True
    return False


def _rate_ok(uid: int) -> bool:
    now = time.time()
    q = USAGE[uid]
    while q and now - q[0] > RATE_WINDOW:
        q.popleft()
    if len(q) >= RATE_MAX:
        return False
    q.append(now)
    return True


async def _download_with_retry(url: str, kind: str, tmp: str, on_progress=None):
    """Try the download; if YouTube blocks the WARP IP, rotate it and retry."""
    last = None
    tries = 6
    for attempt in range(tries):
        try:
            return await asyncio.to_thread(
                downloader.download, url, kind, tmp,
                COOKIES_PATH if os.path.exists(COOKIES_PATH) else None, PROXY_URL, on_progress,
            )
        except downloader.DownloadError as e:
            last = e
            if "يوتيوب" not in str(e) or attempt == tries - 1:
                raise
            log.info("bot check hit, reconnecting WARP (%s/%s)", attempt + 1, tries - 1)
            if not await asyncio.to_thread(rotate_warp):
                log.info("rotation did not reach a working egress")
    raise last


async def _run_download(chat_id: int, job: dict, kind: str, status: Message) -> None:
    tmp = os.path.join(WORK_ROOT, uuid.uuid4().hex[:10])
    prog = {"done": 0, "total": 0, "stage": "بنجهز التنزيل"}

    def on_progress(done, total):
        prog["done"], prog["total"] = done, total

    async def ticker():
        last = ""
        while True:
            await asyncio.sleep(6)
            d, t = prog["done"], prog["total"]
            text = f"⬇️ بينزل… {int(d * 100 / t)}%" if t else "⬇️ بينزل…"
            if text != last:
                last = text
                try:
                    await status.edit_text(text)
                except Exception:
                    pass

    task = asyncio.create_task(ticker())
    try:
        async with SEM:
            result = await _download_with_retry(job["url"], kind, tmp, on_progress)
        task.cancel()
        try:
            await status.edit_text("⬆️ بيرفع الملف…")
        except Exception:
            pass

        caption = result.title
        if result.note:
            caption = f"{caption}\n\nℹ️ {result.note}"
        caption = caption[:1000]

        f = FSInputFile(result.path, filename=os.path.basename(result.path))
        if kind == "audio":
            await bot.send_audio(chat_id, f, caption=caption, title=result.title[:60],
                                 duration=result.duration or None)
        else:
            try:
                await bot.send_video(chat_id, f, caption=caption, duration=result.duration or None,
                                     height=result.height or None, supports_streaming=True)
            except Exception as e:
                log.warning("send_video failed (%s), sending as document", e)
                await bot.send_document(chat_id, FSInputFile(result.path,
                                                             filename=os.path.basename(result.path)),
                                        caption=caption)
        await status.delete()
    except downloader.DownloadError as e:
        task.cancel()
        try:
            await status.edit_text(f"❌ {e}")
        except Exception:
            await bot.send_message(chat_id, f"❌ {e}")
    except Exception as e:
        task.cancel()
        log.exception("download failed")
        try:
            await status.edit_text("❌ حصلت مشكلة وأنا بنزّل. جرّب تاني أو ابعت لينك تاني.")
        except Exception:
            pass
    finally:
        task.cancel()
        shutil.rmtree(tmp, ignore_errors=True)


@router.message(CommandStart())
async def on_start(msg: Message):
    if not _allowed(msg):
        await msg.answer("البوت ده خاص.")
        return
    await msg.answer(WELCOME)


@router.message(Command("id"))
async def on_id(msg: Message):
    await msg.answer(f"ID: {msg.from_user.id}")


@router.message(Command("cookies"))
async def on_cookies_cmd(msg: Message):
    await msg.answer("ابعت ملف cookies.txt (من إضافة Get cookies.txt LOCALLY) وأنا هستخدمه ليوتيوب.")


@router.message(F.document)
async def on_document(msg: Message):
    doc = msg.document
    name = (doc.file_name or "").lower()
    if not name.endswith(".txt"):
        await msg.answer("ابعت الملف بصيغة .txt")
        return
    if (doc.file_size or 0) > 2 * 1024 * 1024:
        await msg.answer("الملف كبير أوي.")
        return
    dest = os.path.join(WORK_ROOT, "cookies.txt")
    await bot.download(doc, destination=dest)
    global COOKIES_PATH
    COOKIES_PATH = dest
    await msg.answer("تمام، حفظت الكوكيز ✅ جرّب لينك يوتيوب دلوقتي.")


@router.message(F.text)
async def on_text(msg: Message):
    if not _allowed(msg):
        await msg.answer("البوت ده خاص.")
        return
    urls = downloader.URL_RE.findall(msg.text or "")
    if not urls:
        await msg.answer("ابعتلي لينك بس، وأنا هسألك صوت ولا فيديو.")
        return
    url = urls[0]
    if not _rate_ok(msg.from_user.id):
        await msg.answer("استخدمت البوت كتير في الساعة الأخيرة. جرّب بعد شوية.")
        return

    status = await msg.answer("🔎 بجيب تفاصيل اللينك…")
    try:
        info = await asyncio.to_thread(
            downloader.probe, url,
            COOKIES_PATH if os.path.exists(COOKIES_PATH) else None, PROXY_URL,
        )
    except downloader.DownloadError as e:
        await status.edit_text(f"❌ {e}")
        return
    except Exception:
        log.exception("probe failed")
        await status.edit_text("❌ حصلت مشكلة وأنا بقرا اللينك ده.")
        return

    job_id = uuid.uuid4().hex[:10]
    PENDING[job_id] = {"url": url, "ts": time.time()}
    if len(PENDING) > 300:
        for k in sorted(PENDING, key=lambda k: PENDING[k]["ts"])[:100]:
            PENDING.pop(k, None)

    kind = info.kind or "video"
    label = {"video": "🎬 فيديو", "audio": "🎵 صوت بس", "images": "🖼 صور + صوت"}.get(kind, "🎬 فيديو")
    dur = _fmt_dur(info.duration)
    lines = [f"🎯 {info.title[:200]}", f"النوع: {label}"]
    if info.uploader:
        lines.append(f"👤 {info.uploader[:80]}")
    if dur:
        lines.append(f"⏱ {dur}")

    if kind == "audio":
        await status.edit_text("\n".join(lines) + "\n\n⬇️ بنزّل الصوت…")
        await _run_download(msg.chat.id, PENDING.pop(job_id), "audio", status)
        return
    if kind == "images":
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="🖼 نزّل الصور + الصوت", callback_data=f"i:{job_id}"),
        ]])
    else:
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="🎵 صوت", callback_data=f"a:{job_id}"),
            InlineKeyboardButton(text="🎬 فيديو", callback_data=f"v:{job_id}"),
        ]])
        lines.append("\nتحب أنزّله صوت ولا فيديو؟")
    await status.edit_text("\n".join(lines), reply_markup=kb)


@router.callback_query(F.data.startswith(("a:", "v:", "i:")))
async def on_choice(cb: CallbackQuery):
    kind = {"a": "audio", "v": "video", "i": "images"}[cb.data[0]]
    job_id = cb.data.split(":", 1)[1]
    job = PENDING.get(job_id)
    if not job:
        await cb.answer("الاختيار ده انتهى، ابعت اللينك تاني.", show_alert=True)
        return
    await cb.answer("تمام، بنزّل")
    PENDING.pop(job_id, None)
    status = await cb.message.answer("⬇️ بينزل…")
    try:
        await cb.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass
    await _run_download(cb.message.chat.id, job, kind, status)


async def _health(request):
    from aiohttp import web
    return web.Response(text="ok")


async def _selftest(request):
    """Secret-gated diagnostic: run probe+download on this host and report JSON."""
    from aiohttp import web
    secret = hashlib.sha256(TOKEN.encode()).hexdigest()[:32]
    if request.match_info.get("secret") != secret:
        return web.Response(status=404, text="not found")
    url = request.query.get("url", "").strip()
    kind = request.query.get("kind", "video")
    if request.query.get("clients"):
        res = await asyncio.to_thread(downloader.try_clients, url,
                                      COOKIES_PATH if os.path.exists(COOKIES_PATH) else None)
        return web.json_response({"clients": res})
    if not url:
        return web.json_response({"error": "url required"})
    t0 = time.time()
    tmp = os.path.join(WORK_ROOT, "st-" + uuid.uuid4().hex[:6])
    try:
        try:
            info = await asyncio.to_thread(
                downloader.probe, url,
                COOKIES_PATH if os.path.exists(COOKIES_PATH) else None, PROXY_URL,
            )
        except Exception as e:
            return web.json_response({"stage": "probe", "error": str(e)[:300],
                                      "seconds": round(time.time() - t0, 1)})
        try:
            job = await _download_with_retry(url, kind, tmp)
        except Exception as e:
            return web.json_response({"stage": "download", "title": info.title,
                                      "error": str(e)[:300], "seconds": round(time.time() - t0, 1)})
        return web.json_response({"stage": "ok", "title": info.title, "kind": job.kind,
                                  "size_mb": round(job.size / 1048576, 1), "height": job.height,
                                  "note": job.note, "seconds": round(time.time() - t0, 1)})
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


WGCF_URL_API = "https://api.github.com/repos/ViRb3/wgcf/releases/latest"
WIREPROXY_TGZ = "https://github.com/windtf/wireproxy/releases/download/v1.1.3/wireproxy_linux_amd64.tar.gz"
TEST_VIDEO = "https://www.youtube.com/watch?v=jNQXAC9IVRw"
_WARP_PROC = None
_WARP_ROTATIONS = 0
_WARP_CONF = os.path.join(WARP_DIR, "wgcf-profile.conf")


def _ensure_warp_bins() -> bool:
    """Fetch wgcf + wireproxy into /tmp on first boot (keeps the image small)."""
    import json
    import re as _re
    import tarfile
    import urllib.request
    wgcf = os.path.join(WARP_DIR, "wgcf")
    wp = os.path.join(WARP_DIR, "wireproxy")
    try:
        if not os.path.exists(wgcf):
            req = urllib.request.Request(WGCF_URL_API, headers={"User-Agent": "curl/8"})
            with urllib.request.urlopen(req, timeout=30) as r:
                rel = json.loads(r.read().decode())
            url = next(a["browser_download_url"] for a in rel.get("assets", [])
                       if _re.search(r"linux_amd64$", a["name"]))
            urllib.request.urlretrieve(url, wgcf)
            os.chmod(wgcf, 0o755)
            log.info("downloaded wgcf")
        if not os.path.exists(wp):
            tgz = os.path.join(WARP_DIR, "wireproxy.tgz")
            urllib.request.urlretrieve(WIREPROXY_TGZ, tgz)
            with tarfile.open(tgz) as tf:
                member = next(m for m in tf.getmembers() if m.name.endswith("wireproxy"))
                member.name = "wireproxy"
                tf.extract(member, WARP_DIR)
            os.chmod(wp, 0o755)
            log.info("downloaded wireproxy")
    except Exception as e:
        log.warning("warp binaries unavailable: %s", e)
        return False
    return os.path.exists(wgcf) and os.path.exists(wp)


def _kill_wireproxy() -> None:
    global _WARP_PROC
    if _WARP_PROC is not None:
        try:
            _WARP_PROC.terminate()
            _WARP_PROC.wait(timeout=8)
        except Exception:
            try:
                _WARP_PROC.kill()
            except Exception:
                pass
        _WARP_PROC = None


def _start_wireproxy() -> bool:
    """Start wireproxy on the existing profile; each start gets a fresh WARP IP."""
    global _WARP_PROC, PROXY_URL
    wp = os.path.join(WARP_DIR, "wireproxy")
    _kill_wireproxy()
    try:
        _WARP_PROC = subprocess.Popen(
            [wp, "-c", _WARP_CONF],
            stdout=open(os.path.join(WARP_DIR, "wireproxy.log"), "wb"),
            stderr=subprocess.STDOUT)
    except Exception as e:
        log.warning("wireproxy start failed: %s", e)
        return False
    time.sleep(4)
    try:
        r = subprocess.run(["curl", "-s", "-m", "8", "--socks5-hostname",
                            "127.0.0.1:25344", "https://www.cloudflare.com/cdn-cgi/trace"],
                           capture_output=True, timeout=15)
        if b"ip=" in r.stdout:
            PROXY_URL = "socks5h://127.0.0.1:25344"
            ip = [l for l in r.stdout.decode("utf-8", "ignore").split("\n") if l.startswith("ip=")]
            log.info("WARP up %s", ip[0] if ip else "")
            return True
    except Exception as e:
        log.warning("WARP probe error: %s", e)
    return False


def _yt_ok() -> bool:
    """Does YouTube extraction work through the current WARP egress?"""
    if not PROXY_URL:
        return False
    try:
        import yt_dlp
        opts = dict(downloader.BASE)
        opts.update({"skip_download": True, "proxy": PROXY_URL, "quiet": True,
                     "extractor_retries": 0, "retries": 0, "socket_timeout": 15})
        with yt_dlp.YoutubeDL(opts) as ydl:
            ydl.extract_info(TEST_VIDEO, download=False)
        return True
    except Exception as e:
        log.info("youtube check failed: %s", str(e).split("\n")[0][:100])
        return False


def _register_warp() -> bool:
    wgcf = os.path.join(WARP_DIR, "wgcf")
    acct = os.path.join(WARP_DIR, "wgcf-account.toml")
    try:
        if os.path.exists(acct):
            os.remove(acct)
        subprocess.run([wgcf, "register", "--accept-tos"], cwd=WARP_DIR,
                       capture_output=True, timeout=60)
        subprocess.run([wgcf, "generate", "-p", _WARP_CONF], cwd=WARP_DIR,
                       capture_output=True, timeout=60)
    except Exception as e:
        log.warning("wgcf failed: %s", e)
        return False
    if not os.path.exists(_WARP_CONF):
        return False
    try:
        txt = open(_WARP_CONF, encoding="utf-8").read()
        if "[Socks5]" not in txt:
            with open(_WARP_CONF, "a", encoding="utf-8") as fh:
                fh.write("\n[Socks5]\nBindAddress = 127.0.0.1:25344\n")
    except Exception:
        return False
    return True


def start_warp(attempts: int = 8) -> str | None:
    """Bring up WARP and keep reconnecting until YouTube accepts the egress IP."""
    global PROXY_URL
    if os.environ.get("WARP_DISABLE"):
        log.info("WARP disabled")
        return PROXY_URL
    os.makedirs(WARP_DIR, exist_ok=True)
    if not _ensure_warp_bins():
        return PROXY_URL
    if not os.path.exists(_WARP_CONF) and not _register_warp():
        return PROXY_URL
    for i in range(attempts):
        if not _start_wireproxy():
            if i % 2 == 1:
                _register_warp()
            continue
        if _yt_ok():
            log.info("WARP egress accepted by YouTube (try %s)", i + 1)
            return PROXY_URL
        if i % 3 == 2:
            _register_warp()
    log.warning("no WARP egress accepted after %s tries", attempts)
    return PROXY_URL


def rotate_warp() -> bool:
    """Fast retry: reconnect WARP for a new egress IP, re-register every other time."""
    global PROXY_URL, _WARP_ROTATIONS
    if not PROXY_URL:
        return False
    _WARP_ROTATIONS += 1
    if _WARP_ROTATIONS % 3 == 0:
        _register_warp()
    if not _start_wireproxy():
        return False
    return _yt_ok()


async def main():
    log.info("starting; proxy=%s", PROXY_URL)
    if not BASE_URL:
        log.info("no WEBHOOK_BASE_URL -> long polling")
        await bot.delete_webhook(drop_pending_updates=True)
        asyncio.create_task(asyncio.to_thread(start_warp))
        await dp.start_polling(bot, allowed_updates=["message", "callback_query"])
        return

    from aiohttp import web
    from aiogram.webhook.aiohttp_server import SimpleRequestHandler, setup_application

    secret = hashlib.sha256(TOKEN.encode()).hexdigest()[:32]
    path = f"/tg/{secret}"
    app = web.Application()
    app.router.add_get("/", _health)
    app.router.add_get("/health", _health)
    app.router.add_get("/st/{secret}", _selftest)
    SimpleRequestHandler(dispatcher=dp, bot=bot, secret_token=secret).register(app, path=path)
    setup_application(app, dp, bot=bot)

    async def _set_webhook():
        for attempt in range(6):
            try:
                await bot.set_webhook(
                    url=f"{BASE_URL}{path}",
                    secret_token=secret,
                    drop_pending_updates=True,
                    allowed_updates=["message", "callback_query"],
                )
                log.info("webhook set to %s%s", BASE_URL, path)
                return True
            except Exception as e:
                log.warning("set_webhook attempt %s failed: %s", attempt + 1, e)
                await asyncio.sleep(5 * (attempt + 1))
        return False

    asyncio.create_task(_set_webhook())
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()
    log.info("listening on %s", PORT)
    asyncio.create_task(asyncio.to_thread(start_warp))
    await asyncio.Event().wait()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        pass
