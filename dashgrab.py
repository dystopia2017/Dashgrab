#!/usr/bin/env python3
"""
dashgrab - grab a DASH video (bilibili.com style) from a web page using a real browser.

What it does
  1. Loads your cookies.txt (Netscape format, e.g. exported from Firefox) into
     Chromium so the page treats you as logged in (needed for 1080p+).
  2. Opens the page and reads the stream list: window.__playinfo__, or the
     playurl API response the player makes.
  3. Picks the best video stream (optionally capped with -q, codec with --codec)
     and the best audio stream.
  4. Downloads both with ranged fetch() calls *inside the page*, so Referer and
     Origin are the site's own. Resumable: re-run the same command to continue.
  5. Muxes video + audio with ffmpeg (-c copy).

Usage
  python dashgrab.py "https://www.bilibili.com/video/BV1xxxxxxxxx" --cookies cookies.txt
  python dashgrab.py URL --cookies cookies.txt -q 1080 --codec hevc -o D:\\videos
  python dashgrab.py URL --profile profile --headed      # log in once by hand instead

Requires: pip install playwright ; playwright install chromium ; ffmpeg on PATH.
"""
import argparse
import asyncio
import base64
import json
import math
import os
import random
import re
import shutil
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path
from urllib.parse import parse_qs, parse_qsl, unquote, urlencode, urlparse

from playwright.async_api import async_playwright

JS_RANGE = """
async ([url, start, end, timeoutMs]) => {
  const ctl = new AbortController();
  const timer = setTimeout(() => ctl.abort(), timeoutMs);   // covers connecting AND reading the body
  try {
    const r = await fetch(url, {credentials: 'omit', headers: {Range: `bytes=${start}-${end}`}, signal: ctl.signal});
    if (r.status !== 200 && r.status !== 206) {
      let body = '';
      try { body = (await r.text()).slice(0, 200); } catch (e) {}
      return {status: r.status, body};
    }
    const cr = r.headers.get('content-range') || '';
    // No Blob / FileReader here: blobs pile up in the browser's blob store and are only freed
    // when the garbage collector gets to them. Read straight into memory and encode by hand.
    const buf = new Uint8Array(await r.arrayBuffer());
    const parts = [];
    for (let i = 0; i < buf.length; i += 0x8000)
      parts.push(String.fromCharCode.apply(null, buf.subarray(i, i + 0x8000)));
    return {status: r.status, b64: btoa(parts.join('')), cr, size: buf.length};
  } catch (e) {
    return {status: 0, error: ctl.signal.aborted ? 'stalled: no data for ' + Math.round(timeoutMs / 1000) + 's, aborted' : String(e)};
  } finally { clearTimeout(timer); }
}
"""
JS_PLAYINFO = "() => window.__playinfo__ || null"
JS_PLAY = "document.querySelectorAll('video').forEach(v => { v.muted = true; v.play().catch(() => {}); })"
JS_PAUSE = "document.querySelectorAll('video').forEach(v => { try { v.pause(); } catch (e) {} })"

QUALITY_NAMES = {127: "8K", 126: "Dolby Vision", 125: "HDR", 120: "4K", 116: "1080P60",
                 112: "1080P+", 80: "1080P", 74: "720P60", 64: "720P", 32: "480P", 16: "360P"}
CODEC_NAMES = {7: "avc", 12: "hevc", 13: "av1"}


def log(*a):
    print(*a, flush=True)


class Dbg:
    def __init__(self, path, verbose):
        self.f = open(path, "a", encoding="utf-8")
        self.verbose = verbose
        self.stats = Counter()

    def __call__(self, msg):
        line = time.strftime("%H:%M:%S ") + msg
        self.f.write(line + "\n")
        self.f.flush()
        if self.verbose:
            print("\r" + line + " " * 8, flush=True)


# --------------------------------------------------------------------------
# cookies
# --------------------------------------------------------------------------
def load_cookies(path, keys=("bilibili", "bilivideo", "hdslb", "b23.tv")):
    """Netscape cookies.txt -> Playwright cookie dicts (only domains containing one of `keys`)."""
    out, now = [], time.time()
    for line in Path(path).read_text(encoding="utf-8", errors="ignore").splitlines():
        line = line.strip()
        if not line:
            continue
        http_only = False
        if line.startswith("#HttpOnly_"):
            line, http_only = line[len("#HttpOnly_"):], True
        elif line.startswith("#"):
            continue
        f = line.split("\t")
        if len(f) < 7:
            continue
        domain, _, cpath, secure, exp, name, value = f[:7]
        if keys and not any(k in domain for k in keys):
            continue
        c = {"name": name, "value": value, "domain": domain, "path": cpath or "/",
             "secure": secure.upper() == "TRUE", "httpOnly": http_only}
        try:
            e = int(float(exp))
            if e > 10_000_000_000:  # milliseconds
                e //= 1000
            if 0 < e < now:
                continue  # expired
            if e > 0:
                c["expires"] = e
        except ValueError:
            pass
        out.append(c)
    return out


# --------------------------------------------------------------------------
# stream selection
# --------------------------------------------------------------------------
def find_dash(o):
    if isinstance(o, dict):
        if isinstance(o.get("video"), list) and o["video"] and "audio" in o:
            return o
        for v in o.values():
            r = find_dash(v)
            if r:
                return r
    elif isinstance(o, list):
        for v in o:
            r = find_dash(v)
            if r:
                return r
    return None


def urls_of(s):
    base = s.get("baseUrl") or s.get("base_url")
    backups = s.get("backupUrl") or s.get("backup_url") or []
    return [u for u in [base, *backups] if u]


def vdesc(v):
    return (f"{QUALITY_NAMES.get(v.get('id'), v.get('id'))} {v.get('width')}x{v.get('height')} "
            f"{CODEC_NAMES.get(v.get('codecid'), v.get('codecs'))} {v.get('bandwidth', 0) // 1000}kbps")


def pick_video(videos, max_height, codec):
    vs = [v for v in videos if not max_height or (v.get("height") or 0) <= max_height] or videos
    best_id = max(v.get("id", 0) for v in vs)
    top = [v for v in vs if v.get("id", 0) == best_id]
    if codec != "best":
        pref = [v for v in top if CODEC_NAMES.get(v.get("codecid")) == codec]
        if pref:
            top = pref
    return max(top, key=lambda v: v.get("bandwidth", 0))


def pick_audio(audios):
    return max(audios, key=lambda a: a.get("bandwidth", 0)) if audios else None


# --------------------------------------------------------------------------
# ranged download inside the page
# --------------------------------------------------------------------------
class Ctx:
    def __init__(self, page, timeout_ms=60000):
        self.page = page
        self.timeout_ms = timeout_ms

    async def rng(self, url, start, end):
        try:
            return await asyncio.wait_for(
                self.page.main_frame.evaluate(JS_RANGE, [url, start, end, self.timeout_ms]),
                self.timeout_ms / 1000 + 20)
        except asyncio.TimeoutError:
            return {"status": 0, "error": "browser page did not answer (hung)"}
        except Exception as e:
            return {"status": 0, "error": str(e)}


async def get_chunk(ctx, urls, start, end, retries, label, dbg, exact=True):
    """Fetch bytes start..end (inclusive). Returns (data, first_response, why).

    exact=True: a short body is never accepted. Truncated transfers are common on the
    CDN (status 206 but fewer bytes than asked), so the missing remainder is requested
    again, resuming mid-chunk, until the whole range has arrived or retries run out.
    Partial progress does not use up a retry.
    exact=False: return whatever the first successful response contains (used for the
    first chunk, whose real size isn't known yet)."""
    want = end - start + 1
    buf = bytearray()
    first = None
    last = ""
    attempt = 0
    while attempt < retries:
        pos = start + len(buf)
        hard, progressed = True, False
        for u in list(urls):
            t0 = time.time()
            r = await ctx.rng(u, pos, end)
            st = r.get("status")
            ms = int((time.time() - t0) * 1000)
            host = urlparse(u).netloc
            dbg.stats[st] += 1
            if st in (200, 206) and "b64" in r and not (st == 200 and pos > 0):
                d = base64.b64decode(r["b64"])
                if first is None:
                    first = r
                if urls[0] != u:
                    urls.remove(u)
                    urls.insert(0, u)
                if not exact:
                    return d, first, None
                buf += d[: want - len(buf)]
                if len(buf) >= want:
                    if attempt or pos != start:
                        dbg(f"{label} bytes={start}-{end}: complete (attempt {attempt + 1})")
                    return bytes(buf), first, None
                dbg(f"{label} bytes={start}-{end}: short body from {host}: got {len(d)} bytes, "
                    f"{want - len(buf)} still missing, requesting the rest")
                last = f"short body ({len(buf)}/{want} bytes) from {host}"
                progressed, hard = bool(d), False
                break
            last = f"{host} status={st} {ms}ms " + (r.get("body") or r.get("error") or "").replace("\n", " ")[:160]
            if st == 0:
                last += " [no HTTP response: network drop, or an error reply without CORS headers, e.g. an expired link]"
            dbg(f"{label} bytes={pos}-{end} attempt {attempt + 1}/{retries}: {last}")
            if st not in (403, 404, 416):
                hard = False
        if progressed:
            attempt = 0
            continue
        if hard:
            break
        attempt += 1
        await asyncio.sleep(1.5 * attempt)
    return None, first, last


def url_expiry(u):
    """bilibili CDN links are signed and carry deadline=<unix time>; return it or None."""
    try:
        d = int((parse_qs(urlparse(u).query).get("deadline") or [""])[0])
        return d if d > 1_000_000_000 else None
    except ValueError:
        return None


async def download_stream(ctx, urls, path, args, dbg, refresh=None):
    """`refresh` (optional coroutine) returns fresh URLs for this stream; it is called between
    retry rounds, because the signed CDN links expire after roughly two hours."""
    label = path.name
    if path.exists() and path.stat().st_size > 0:
        log(f"  {label}: already downloaded, skipping")
        return True
    chunk = args.chunk_mb * 1024 * 1024
    part = path.with_name(path.name + ".part")
    side = path.with_name(path.name + ".done")
    urls = list(urls)
    exp = url_expiry(urls[0])
    if exp:
        msg = f"download link valid until {time.strftime('%H:%M:%S', time.localtime(exp))}"
        dbg(f"{label}: {msg}")
        if args.verbose:
            log(f"  {msg}")

    async def do_refresh():
        if not refresh:
            return False
        try:
            fresh = await refresh()
        except Exception as e:
            fresh = None
            dbg(f"{label}: link refresh error: {e}")
        if not fresh:
            log(f"  {label}: could not refresh the download links")
            return False
        urls[:] = fresh
        e2 = url_expiry(fresh[0])
        log(f"  {label}: got fresh download links" +
            (f" (valid until {time.strftime('%H:%M:%S', time.localtime(e2))})" if e2 else ""))
        dbg(f"{label}: refreshed links, hosts={[urlparse(u).netloc for u in fresh]}")
        return True

    if exp and refresh and time.time() > exp - 60:
        log(f"  {label}: download link expired or about to; getting fresh ones first")
        await do_refresh()

    done, total = set(), None
    if part.exists() and side.exists():
        try:
            head, *rest = side.read_text().split()
            kv = dict(x.split("=") for x in head.split(","))
            if int(kv["chunk"]) == chunk:
                total = int(kv["total"])
                done = {int(x) for x in rest}
                log(f"  {label}: resuming, {len(done)} chunks already done")
        except Exception:
            done, total = set(), None
    if total is None:
        part.unlink(missing_ok=True)
        side.unlink(missing_ok=True)

    t0, nbytes = time.time(), 0

    def progress(n_done, n_total):
        mb = nbytes / 1e6
        sp = mb / max(time.time() - t0, 0.1)
        pct = f"{100 * n_done // n_total}%" if n_total else "?"
        print(f"\r  {label}: {pct}  {sp:.1f} MB/s" + " " * 10, end="", flush=True)

    # -- first chunk (also tells us the total size) --
    if total is None:
        data = r = None
        for attempt in range(3 if refresh else 1):
            data, r, why = await get_chunk(ctx, urls, 0, chunk - 1, args.retries, label, dbg, exact=False)
            if data is not None or attempt == (2 if refresh else 0):
                break
            log(f"\n  {label}: first chunk failed ({why}); trying fresh download links")
            if not await do_refresh():
                break
        if data is None:
            log(f"\n  {label}: FAILED on first chunk: {why}")
            return False
        nbytes += len(data)
        m = re.search(r"/(\d+)$", r.get("cr", ""))
        if r["status"] == 200 and not m:
            # server ignored Range and sent the whole file
            part.write_bytes(data)
            part.replace(path)
            print()
            return True
        if m:
            total = int(m.group(1))
            need = min(chunk, total)
            if len(data) < need:  # truncated first response: fetch the remainder
                rest, _, why = await get_chunk(ctx, urls, len(data), need - 1, args.retries, label, dbg)
                if rest is None:
                    log(f"\n  {label}: FAILED completing first chunk: {why}")
                    return False
                data += rest
                nbytes += len(rest)
            data = data[:need]
        with part.open("w+b") as f:
            f.write(data)
        if total is None:
            # Content-Range not readable (CORS): fetch sequentially until a short/416 chunk
            dbg(f"{label}: no Content-Range visible, sequential mode")
            idx, size = 1, len(data)
            with part.open("r+b") as f:
                while size == chunk:
                    s = idx * chunk
                    d, _, why = await get_chunk(ctx, urls, s, s + chunk - 1, args.retries, label, dbg, exact=False)
                    if d is None:
                        if "status=416" in (why or ""):
                            break
                        log(f"\n  {label}: FAILED at {s}: {why}")
                        return False
                    nbytes += len(d)
                    f.seek(s)
                    f.write(d)
                    size = len(d)
                    idx += 1
                    progress(idx, 0)
            part.replace(path)
            print()
            return True
        with part.open("r+b") as f:
            f.truncate(total)
        side.write_text(f"chunk={chunk},total={total}\n0\n")
        done = {0}

    n_chunks = math.ceil(total / chunk)
    sem = asyncio.Semaphore(args.concurrency)
    failed = []
    consec = 0                                   # consecutive failed chunks (circuit breaker)
    trip = max(6, 2 * args.concurrency)

    async def one(i):
        nonlocal nbytes, consec
        s, e = i * chunk, min((i + 1) * chunk, total) - 1
        if consec >= trip:                       # everything is failing: stop hammering, recover
            failed.append((i, "skipped after repeated failures"))
            return
        async with sem:
            if consec >= trip:
                failed.append((i, "skipped after repeated failures"))
                return
            d, _, why = await get_chunk(ctx, urls, s, e, args.retries, label, dbg)
            if args.delay:
                await asyncio.sleep(args.delay)
        if d is None:
            consec += 1
            failed.append((i, why))
            return
        if len(d) != e - s + 1:
            consec += 1
            failed.append((i, f"short chunk {len(d)} != {e - s + 1}"))
            return
        consec = 0
        nbytes += len(d)
        with part.open("r+b") as f:
            f.seek(s)
            f.write(d)
        with side.open("a") as sf:
            sf.write(f"{i}\n")
        done.add(i)
        progress(len(done), n_chunks)

    # Work in batches. Between batches the page is reloaded: that frees whatever the browser
    # has piled up, and fetches fresh signed links. A failing batch is retried after a pause.
    batch_n = max(1, int(args.reload_gb * 2**30) // chunk) if args.reload_gb > 0 else n_chunks
    pending = [i for i in range(n_chunks) if i not in done]
    bad_rounds = 0
    while pending:
        batch, rest = pending[:batch_n], pending[batch_n:]
        failed.clear()
        consec = 0
        await asyncio.gather(*(one(i) for i in batch))
        print()
        bad = sorted(i for i, _ in failed)
        pending = bad + rest
        if not pending:
            break
        if bad:
            bad_rounds += 1
            if bad_rounds > args.rounds:
                break
            wait = 3 * bad_rounds
            first = next((w for _, w in failed if "skipped" not in (w or "")), failed[0][1])
            log(f"  {label}: {len(bad)} chunks failed (e.g. chunk {bad[0]}: {first}); "
                f"pausing {wait}s, then reloading the page and retrying (attempt {bad_rounds}/{args.rounds})")
            await asyncio.sleep(wait)
            await do_refresh()
        else:
            bad_rounds = 0
            log(f"  {label}: reloading the page to free browser memory (every {args.reload_gb:g} GiB)")
            await do_refresh()
    if pending:
        log(f"  {label}: {len(pending)} chunks still failing after {args.rounds} retry attempts, "
            f"e.g. chunk {pending[0]}")
        log("  Progress is saved. Re-run the same command to resume.")
        return False
    if part.stat().st_size != total:
        log(f"  {label}: size mismatch ({part.stat().st_size} != {total})")
        return False
    part.replace(path)
    side.unlink(missing_ok=True)
    return True


# --------------------------------------------------------------------------
# misc
# --------------------------------------------------------------------------
def safe_name(s):
    s = re.sub(r"_?哔哩哔哩.*$", "", s or "")
    s = re.sub(r"[_\- ]*bilibili$", "", s, flags=re.I)
    s = re.sub(r"[^\w .\-]", "", s, flags=re.UNICODE)
    s = re.sub(r"\s+", " ", s).strip(" .")
    return s[:100] or time.strftime("video_%Y%m%d_%H%M%S")


def file_name(url):
    return re.sub(r'[<>:"/\\|?*]', "_", unquote(Path(urlparse(url).path).name) or "stream.m4s")


def mux(folder, vfile, afile, out_name):
    ff = shutil.which("ffmpeg")
    if not ff:
        log("ffmpeg not found on PATH - skipping mux. Streams are in", folder)
        return None
    cmd = [ff, "-y", "-hide_banner", "-loglevel", "error", "-i", vfile]
    if afile:
        cmd += ["-i", afile]
    cmd += ["-c", "copy", out_name]
    res = subprocess.run(cmd, cwd=folder, capture_output=True, text=True)
    if res.returncode == 0:
        return folder / out_name
    log("ffmpeg failed:", res.stderr.strip()[-400:])
    return None


PAGELIST_API = "https://api.bilibili.com/x/player/pagelist"

JS_PARTS = """
async ([api, bvid]) => {
  try {
    const st = window.__INITIAL_STATE__;
    const vd = st && st.videoData;
    if (vd && Array.isArray(vd.pages) && vd.pages.length)
      return {title: vd.title || '',
              parts: vd.pages.map(p => ({page: p.page, part: p.part || p.title || '', cid: p.cid}))};
  } catch (e) {}
  if (bvid) {
    try {
      const r = await fetch(api + '?bvid=' + encodeURIComponent(bvid), {credentials: 'include'});
      const j = await r.json();
      if (j && Array.isArray(j.data) && j.data.length)
        return {title: '', parts: j.data.map(p => ({page: p.page, part: p.part || '', cid: p.cid}))};
    } catch (e) {}
  }
  return null;
}
"""


def parse_parts(spec, total):
    """'all' | '3' | '2-5' | '1,3,7-9'  ->  sorted list of part numbers within 1..total."""
    out = set()
    for tok in spec.replace(" ", "").split(","):
        if not tok:
            continue
        if tok.lower() == "all":
            out.update(range(1, total + 1))
            continue
        m = re.fullmatch(r"(\d+)(?:-(\d+))?", tok)
        if not m:
            raise ValueError(f"bad --parts value: {tok!r} (use e.g. 3, 2-5, 1,3,7-9 or all)")
        a = int(m.group(1))
        b = int(m.group(2) or a)
        out.update(range(a, b + 1))
    return sorted(n for n in out if 1 <= n <= total)


def part_url(url, n):
    u = urlparse(url)
    q = [(k, v) for k, v in parse_qsl(u.query, keep_blank_values=True) if k != "p"] + [("p", str(n))]
    return u._replace(query=urlencode(q)).geturl()


async def load_stream(page, url, found, args):
    """Open `url` and wait for the DASH stream list. Returns the dash dict or None."""
    found.clear()
    log(f"Opening {url}")
    try:
        await page.goto(url, wait_until="domcontentloaded", timeout=60000)
    except Exception as e:
        log("  (page load warning:", str(e).splitlines()[0], ")")
    dash = None
    deadline, last = time.time() + args.timeout, 0
    while time.time() < deadline and not dash:
        await asyncio.sleep(0.5)
        try:
            pi = await page.evaluate(JS_PLAYINFO)
            dash = find_dash(pi) if pi else None
        except Exception:
            pass
        if not dash and found:
            dash = found[0]
        if not dash and time.time() - last > 5:
            last = time.time()
            try:
                await page.evaluate(JS_PLAY)
            except Exception:
                pass
    if dash:
        try:
            await page.evaluate(JS_PAUSE)
        except Exception:
            pass
    return dash


def match_stream(streams, old):
    """Find the same stream (same quality id + codec) in a freshly loaded stream list."""
    same = [s for s in streams or [] if s.get("id") == old.get("id") and s.get("codecid") == old.get("codecid")]
    same = same or [s for s in streams or [] if s.get("id") == old.get("id")]
    return max(same, key=lambda s: s.get("bandwidth", 0)) if same else None


async def grab_one(page, args, dash, folder, name, info_name, url, found):
    """Pick streams, download, mux and clean up one video. Returns an exit code."""
    videos = dash["video"]
    audios = dash.get("audio") or []
    log("Video streams:")
    for v in sorted(videos, key=lambda x: (x.get("id", 0), x.get("bandwidth", 0)), reverse=True):
        log("   ", vdesc(v))
    log("Audio streams:", ", ".join(f"id{a.get('id')} {a.get('bandwidth', 0) // 1000}kbps" for a in audios) or "none")
    v = pick_video(videos, args.quality, args.codec)
    a = pick_audio(audios)
    log("Chosen video:", vdesc(v))
    top = max(x.get("height") or 0 for x in videos)
    if top and top < 1080 and not args.quality:
        log(f"Note: highest offered is {top}p. For 1080p+ you must be logged in (cookies / --profile).")

    existing = folder / f"{name}.{args.ext}"
    if existing.exists() and existing.stat().st_size > 0 and not args.force:
        log(f"Already downloaded: {existing}  (use --force to download again)")
        return 0
    folder.mkdir(parents=True, exist_ok=True)
    dbg = Dbg(folder / "dashgrab.log", args.verbose)
    dbg(f"--- run: {url}  ->  {name}")
    dbg(f"video: {vdesc(v)} urls={[urlparse(u).netloc for u in urls_of(v)]}")
    (folder / info_name).write_text(json.dumps(dash, ensure_ascii=False, indent=1), encoding="utf-8")

    ctx = Ctx(page, int(args.chunk_timeout * 1000))
    vfile = file_name(urls_of(v)[0])
    afile = file_name(urls_of(a)[0]) if a else None
    log(f"Downloading to {folder}")
    async def refresh_links(old, key):
        d = await load_stream(page, url, found, args)
        s = match_stream(d.get(key) if d else None, old)
        return urls_of(s) if s else None

    ok = await download_stream(ctx, urls_of(v), folder / vfile, args, dbg,
                               refresh=lambda: refresh_links(v, "video"))
    if ok and a:
        ok = await download_stream(ctx, urls_of(a), folder / afile, args, dbg,
                                   refresh=lambda: refresh_links(a, "audio"))
    dbg(f"status counts: {dict(dbg.stats)}")
    if not ok:
        log(f"Status counts: {dict(dbg.stats)}   Details: {folder / 'dashgrab.log'}")
        return 2
    if args.no_mux:
        log("Done (no mux).")
        return 0
    out = mux(folder, vfile, afile, f"{name}.{args.ext}")
    if out and out.exists() and out.stat().st_size > 0:
        log("Saved", out)
        if not args.keep:
            removed = []
            for fn in (vfile, afile):
                if fn and (folder / fn).exists():
                    (folder / fn).unlink()
                    removed.append(fn)
            log("Removed", ", ".join(removed), "(use --keep to leave the .m4s files)")
        return 0
    log("Mux did not produce a file; the .m4s streams are kept in", folder)
    return 3


async def process_url(page, args, found):
    qs = parse_qs(urlparse(args.url).query)
    pv = (qs.get("p") or [""])[0]
    url_p = int(pv) if pv.isdigit() else None

    dash = await load_stream(page, args.url, found, args)
    if not dash:
        log("No DASH stream info found. If the page shows a login/verification step, try "
            "--headed (and --profile DIR). Region-locked or paid videos can also hide streams.")
        return 1
    title = await page.title()
    m = re.search(r"(BV\w+|av\d+)", args.url)
    vid = m.group(1) if m else ""

    info = None
    try:
        info = await page.evaluate(JS_PARTS, [PAGELIST_API, vid if vid.startswith("BV") else ""])
    except Exception:
        pass
    parts = (info or {}).get("parts") or []
    total = len(parts)

    if total <= 1:  # ordinary single video
        name = safe_name(args.name or title) + (f" {vid}" if vid and not args.name else "")
        return await grab_one(page, args, dash, Path(args.out) / name, name, "playinfo.json", args.url, found)

    # ---- multi-part video (bilibili "分P"): one BV id, several parts -------------
    if args.parts:
        selected = parse_parts(args.parts, total)
    elif url_p:
        selected = [url_p] if 1 <= url_p <= total else []
    else:
        selected = list(range(1, total + 1))
    if not selected:
        log(f"No valid parts selected (video has {total} parts).")
        return 1

    base = args.name or info.get("title")
    if not base:
        # only the page title is available; drop a trailing "P<n> <part name>" if present
        base = safe_name(title)
        base = re.sub(r"\s+P\d+(?:\s+.*)?$", "", base).strip() or base
    series = safe_name(base)
    folder = Path(args.out) / f"{series} {vid}".strip()
    w = max(2, len(str(total)))
    log(f"Multi-part video: {total} parts. Downloading {len(selected)}: "
        f"{', '.join(str(n) for n in selected)}")
    log(f"Folder: {folder}")

    loaded_p, cached = (url_p or 1), dash
    results, did_work = [], False
    for k, n in enumerate(selected, 1):
        name = f"{series} ({n:0{w}d} of {total:0{w}d})"
        label = parts[n - 1].get("part") if n - 1 < len(parts) else ""
        log(f"\n--- part {n} of {total}" + (f": {label}" if label else "") + f"  [{k}/{len(selected)}]")
        existing = folder / f"{name}.{args.ext}"
        if existing.exists() and existing.stat().st_size > 0 and not args.force:
            log(f"Already downloaded: {existing.name}")
            results.append(0)
            continue
        if cached is not None and loaded_p == n:
            d, cached = cached, None
        else:
            if did_work:
                wait = args.sleep * random.uniform(1.0, 1.25)
                log(f"Sleeping {wait:.0f}s before the next part...")
                await asyncio.sleep(wait)
            d = await load_stream(page, part_url(args.url, n), found, args)
        did_work = True
        if not d:
            log(f"No stream info for part {n}.")
            results.append(1)
            continue
        results.append(await grab_one(page, args, d, folder, name, f"playinfo_{n:0{w}d}.json",
                                      part_url(args.url, n), found))

    bad = [n for n, c in zip(selected, results) if c != 0]
    log(f"\nParts finished: {len(selected) - len(bad)} ok, {len(bad)} failed"
        + (f" (parts {', '.join(str(n) for n in bad)}; re-run to retry only those)" if bad else ""))
    return 0 if not bad else 2


async def run(args):
    async with async_playwright() as p:
        launch_args = ["--disable-blink-features=AutomationControlled"]
        if args.no_sandbox:
            launch_args.append("--no-sandbox")
        kw = dict(headless=not args.headed, args=launch_args)
        if args.exe:
            kw["executable_path"] = args.exe

        browser = None
        if args.profile:
            ctxb = await p.chromium.launch_persistent_context(
                args.profile, viewport={"width": 1280, "height": 720},
                **({"user_agent": args.ua} if args.ua else {}), **kw)
            page = ctxb.pages[0] if ctxb.pages else await ctxb.new_page()
        else:
            browser = await p.chromium.launch(**kw)
            ua = args.ua or (
                f"Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                f"(KHTML, like Gecko) Chrome/{browser.version} Safari/537.36")
            ctxb = await browser.new_context(user_agent=ua, viewport={"width": 1280, "height": 720})
            page = await ctxb.new_page()

        try:
            if args.cookies:
                keys = tuple(k for k in args.cookie_filter.split(",") if k)
                cookies = load_cookies(args.cookies, keys)
                added = 0
                for c in cookies:
                    try:
                        await ctxb.add_cookies([c])
                        added += 1
                    except Exception as e:
                        log(f"  skipped cookie {c['name']}@{c['domain']}: {str(e).splitlines()[0]}")
                has = any(c["name"] == "SESSDATA" for c in cookies)
                log(f"Loaded {added} cookies from {args.cookies} (SESSDATA: {'yes' if has else 'NO - not logged in'})")

            found = []

            def on_response(resp):
                if "playurl" in resp.url and resp.request.resource_type in ("xhr", "fetch"):
                    async def h():
                        try:
                            d = find_dash(await resp.json())
                            if d:
                                found.append(d)
                        except Exception:
                            pass
                    asyncio.ensure_future(h())

            ctxb.on("response", on_response)
            return await process_url(page, args, found)
        finally:
            try:
                await ctxb.close()
                if browser:
                    await browser.close()
            except Exception:
                pass


def queue_file(arg):
    """Return a Path if `arg` is an existing text file (queue mode), else None (it's a URL)."""
    if arg.lower().startswith(("http://", "https://")):
        return None
    try:
        p = Path(arg)
        return p if p.is_file() else None
    except (OSError, ValueError):
        return None


def read_queue(path):
    urls, seen = [], set()
    for n, raw in enumerate(path.read_text(encoding="utf-8-sig", errors="ignore").splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if not line.lower().startswith(("http://", "https://")):
            log(f"  line {n}: not a URL, skipped: {line[:80]}")
            continue
        if line in seen:
            log(f"  line {n}: duplicate, skipped: {line[:80]}")
            continue
        seen.add(line)
        urls.append(line)
    return urls


async def run_queue(args, qpath, urls):
    done_path = qpath.with_name(qpath.name + ".done")
    failed_path = qpath.with_name(qpath.stem + ".failed.txt")
    done = set()
    if done_path.exists() and not args.force:
        done = set(done_path.read_text(encoding="utf-8", errors="ignore").split())
    todo = [u for u in urls if u not in done]
    log(f"Queue {qpath}: {len(urls)} URLs, {len(urls) - len(todo)} already done, {len(todo)} to go")
    if args.name:
        log("  (--name is ignored in queue mode)")

    results = []
    for n, url in enumerate(todo, 1):
        log(f"\n=== [{n}/{len(todo)}] {url}")
        a = argparse.Namespace(**vars(args))
        a.url, a.name = url, None
        try:
            code = await run(a)
        except Exception as e:
            log(f"  ERROR: {e}")
            code = 99
        results.append((url, code))
        if code == 0:
            with done_path.open("a", encoding="utf-8") as f:
                f.write(url + "\n")
        if n < len(todo):
            wait = args.sleep * random.uniform(1.0, 1.25)
            log(f"Sleeping {wait:.0f}s before the next one (Ctrl+C to stop)...")
            await asyncio.sleep(wait)

    ok = [u for u, c in results if c == 0]
    failed = [(u, c) for u, c in results if c != 0]
    log(f"\nQueue finished: {len(ok)} succeeded, {len(failed)} failed")
    if failed:
        for u, c in failed:
            log(f"  FAILED (code {c}): {u}")
        failed_path.write_text("\n".join(u for u, _ in failed) + "\n", encoding="utf-8")
        log(f"Failed URLs saved to {failed_path} (re-run the queue to retry only these)")
        return 2
    failed_path.unlink(missing_ok=True)
    return 0


def press_any_key():
    """Wait for a key press so a double-clicked/closing console window stays readable."""
    if not sys.stdin or not sys.stdin.isatty():
        return
    print("\nPress any key to exit...", end="", flush=True)
    try:
        if sys.platform == "win32":
            import msvcrt
            msvcrt.getch()
        else:
            import termios
            import tty
            fd = sys.stdin.fileno()
            old = termios.tcgetattr(fd)
            try:
                tty.setraw(fd)
                sys.stdin.read(1)
            finally:
                termios.tcsetattr(fd, termios.TCSADRAIN, old)
    except (EOFError, KeyboardInterrupt, OSError):
        pass
    print()


def main():
    ap = argparse.ArgumentParser(description="Grab a DASH (bilibili) video from a web page with Playwright.")
    ap.add_argument("url", help="video page URL, or a text file with one URL per line (queue mode; "
                                "blank lines and lines starting with # are ignored)")
    ap.add_argument("--sleep", type=float, default=10.0,
                    help="seconds to wait between videos in a queue and between parts of a multi-part "
                         "video (a random 0-25%% is added; default 10)")
    ap.add_argument("--parts", help="multi-part videos: which parts, e.g. 3, 2-5, 1,3,7-9 or all "
                                    "(default: all parts, unless the URL has ?p=N, then just that part)")
    ap.add_argument("-o", "--out", help="output directory (default: current directory)")
    ap.add_argument("-n", "--name", help="output name (default: page title + BV id)")
    ap.add_argument("-q", "--quality", type=int, help="max height, e.g. 1080 (default: best available)")
    ap.add_argument("--codec", choices=["avc", "hevc", "av1", "best"], default="avc",
                    help="preferred codec at the chosen quality (default avc = most compatible)")
    ap.add_argument("--cookies", help="Netscape cookies.txt (default: cookies.txt in the current directory, "
                                      "then next to this script)")
    ap.add_argument("--no-cookies", action="store_true", help="run without cookies (low quality unless --profile is logged in)")
    ap.add_argument("--cookie-filter", default="bilibili,bilivideo,hdslb,b23.tv",
                    help="only load cookies whose domain contains one of these (comma list; empty = all)")
    ap.add_argument("-c", "--concurrency", type=int, default=4, help="parallel chunk fetches")
    ap.add_argument("--chunk-mb", type=int, default=8)
    ap.add_argument("--reload-gb", type=float, default=1.0,
                    help="reload the page after this many GiB downloaded, to free browser memory "
                         "and refresh the links (0 = never; default 1)")
    ap.add_argument("--chunk-timeout", type=float, default=60.0,
                    help="seconds a single chunk request may take before it is aborted and retried (default 60)")
    ap.add_argument("--retries", type=int, default=4)
    ap.add_argument("--delay", type=float, default=0.0, help="seconds each worker waits after a request")
    ap.add_argument("--timeout", type=int, default=45, help="seconds to wait for stream info")
    ap.add_argument("--headed", action="store_true", help="show the browser window")
    ap.add_argument("--profile", help="persistent browser profile dir (keeps logins)")
    ap.add_argument("--exe", help="path to a Chrome/Chromium executable")
    ap.add_argument("--ua", help="override the User-Agent")
    ap.add_argument("--no-sandbox", action="store_true", help="needed when running as root/in containers")
    ap.add_argument("--no-mux", action="store_true", help="only download; skip ffmpeg")
    ap.add_argument("--keep", action="store_true", help="keep the .m4s files after muxing (default: delete them)")
    ap.add_argument("--force", action="store_true", help="download again even if the final file already exists")
    ap.add_argument("--rounds", type=int, default=3, help="extra retry rounds for chunks that keep failing")
    ap.add_argument("--ext", default="mp4", help="output container (mp4, mkv, ...)")
    ap.add_argument("-v", "--verbose", action="store_true", help="echo every failed attempt (always in dashgrab.log)")
    args = ap.parse_args()

    args.out = args.out or os.getcwd()

    if args.no_cookies:
        args.cookies = None
    else:
        if args.cookies:
            found = Path(args.cookies) if Path(args.cookies).is_file() else None
            searched = [args.cookies]
        else:
            searched = [Path.cwd() / "cookies.txt", Path(__file__).resolve().parent / "cookies.txt"]
            found = next((c for c in searched if c.is_file()), None)
        if found is None and not args.profile:
            print("cookies.txt not found, so the download would be limited to low quality.")
            print("Looked in: " + ", ".join(str(s) for s in searched))
            print("Export your bilibili cookies from Firefox as cookies.txt and put it in this folder,")
            print("or pass --cookies PATH, or use --no-cookies / --profile to continue without it.")
            press_any_key()
            sys.exit(1)
        args.cookies = str(found) if found else None

    qpath = queue_file(args.url)
    try:
        if qpath:
            urls = read_queue(qpath)
            if not urls:
                print(f"No URLs found in {qpath}")
                sys.exit(1)
            code = asyncio.run(run_queue(args, qpath, urls))
        else:
            code = asyncio.run(run(args))
    except KeyboardInterrupt:
        print("\nInterrupted. Progress is saved; run the same command again to continue.")
        code = 130
    sys.exit(code)


if __name__ == "__main__":
    main()
