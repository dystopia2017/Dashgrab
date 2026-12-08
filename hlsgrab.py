#!/usr/bin/env python3
"""
hlsgrab - grab an HLS (m3u8) video from a web page using a real browser.

What it does
  1. Opens the page in Chromium (Playwright), pokes the player, and records
     the .m3u8 request the page makes.
  2. If it is a master playlist, picks a quality (best by default).
  3. Downloads every segment (and init segment / key) with fetch() *inside the
     page*, so Cloudflare sees the browser's own TLS fingerprint, cookies,
     Origin and Referer.
  4. Keeps the original segment filenames, writes a local m3u8 that points at
     them, strips fake image headers (PNG etc.) from disguised segments, and
     muxes with ffmpeg.

Usage
  python hlsgrab.py "https://site.com/video-page"
  python hlsgrab.py URL -o D:\\videos -q 720 --headed
  python hlsgrab.py URL --host c.surrit.com        # extra hosts to try per segment
  python hlsgrab.py URL --m3u8 "https://cdn/x/video.m3u8"   # skip detection

Re-running the same command resumes: files already on disk are skipped.
Requires: pip install playwright ; playwright install chromium ; ffmpeg on PATH.
"""
import argparse
import asyncio
import base64
import re
import shutil
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path
from urllib.parse import unquote, urljoin, urlparse

from playwright.async_api import async_playwright

JS_FETCH = """
async ([url, binary]) => {
  try {
    const r = await fetch(url, {credentials: 'omit'});
    if (!r.ok) {
      let body = '';
      try { body = (await r.text()).slice(0, 300); } catch (e) {}
      return {status: r.status, body, ct: r.headers.get('content-type') || '',
              retry: r.headers.get('retry-after') || '', mit: r.headers.get('cf-mitigated') || ''};
    }
    if (!binary) return {status: r.status, text: await r.text()};
    const blob = await r.blob();
    const b64 = await new Promise((res, rej) => {
      const fr = new FileReader();
      fr.onload = () => res(String(fr.result).split(',', 2)[1] || '');
      fr.onerror = () => rej(fr.error);
      fr.readAsDataURL(blob);
    });
    return {status: r.status, b64};
  } catch (e) { return {status: 0, error: String(e)}; }
}
"""

JS_PLAY = "document.querySelectorAll('video').forEach(v => { v.muted = true; v.play().catch(() => {}); })"
JS_PAUSE = "document.querySelectorAll('video').forEach(v => { try { v.pause(); } catch (e) {} })"

PLAY_SELECTORS = [
    "button[aria-label*='play' i]", ".vjs-big-play-button", ".plyr__control--overlaid",
    ".jw-icon-display", ".play-button", ".play", "video", "#player",
]


def log(*a):
    print(*a, flush=True)


# --------------------------------------------------------------------------
# playlist helpers
# --------------------------------------------------------------------------
def first_comp(path):
    parts = [p for p in path.split("/") if p]
    return parts[0] if parts else ""


def swap_host(url, netloc):
    p = urlparse(url)
    return url if p.netloc == netloc else p._replace(netloc=netloc).geturl()


def parse_master(text, base):
    variants = []
    lines = [l.strip() for l in text.splitlines()]
    for i, l in enumerate(lines):
        if not l.startswith("#EXT-X-STREAM-INF:"):
            continue
        attrs = l.split(":", 1)[1]
        bw = re.search(r"(?:^|,)BANDWIDTH=(\d+)", attrs)
        res = re.search(r"RESOLUTION=(\d+)x(\d+)", attrs)
        uri = next((x for x in lines[i + 1:] if x and not x.startswith("#")), None)
        if uri:
            variants.append({
                "url": urljoin(base, uri),
                "bandwidth": int(bw.group(1)) if bw else 0,
                "height": int(res.group(2)) if res else 0,
            })
    return variants


def pick_variant(variants, quality):
    if quality:
        le = [v for v in variants if v["height"] and v["height"] <= quality]
        if le:
            return max(le, key=lambda v: (v["height"], v["bandwidth"]))
    return max(variants, key=lambda v: (v["height"], v["bandwidth"]))


def localize(text, base):
    """Rewrite a media playlist so every URI is a local filename.
    Returns (new_text, assets) where assets = [(abs_url, local_name, kind)]."""
    out, assets = [], []
    names, taken, seen = {}, {}, set()

    def name_for(url):
        if url in names:
            return names[url]
        n = unquote(Path(urlparse(url).path).name) or "file"
        n = re.sub(r'[<>:"/\\|?*]', "_", n)
        if n in taken and taken[n] != url:
            n = f"{len(names):05d}_{n}"
        names[url] = n
        taken[n] = url
        return n

    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            out.append(raw)
            continue
        if line.startswith("#"):
            tag = line.split(":", 1)[0]
            if tag in ("#EXT-X-KEY", "#EXT-X-MAP"):
                m = re.search(r'URI="([^"]*)"', line)
                if m and not m.group(1).startswith("data:"):
                    url = urljoin(base, m.group(1))
                    n = name_for(url)
                    if n not in seen:
                        seen.add(n)
                        assets.append((url, n, "key" if tag == "#EXT-X-KEY" else "map"))
                    line = line.replace(m.group(0), f'URI="{n}"')
            out.append(line)
        else:
            url = urljoin(base, line)
            n = name_for(url)
            if n not in seen:
                seen.add(n)
                assets.append((url, n, "seg"))
            out.append(n)
    return "\n".join(out) + "\n", assets


# --------------------------------------------------------------------------
# disguised-segment cleaning
# --------------------------------------------------------------------------
def clean_segment(data):
    """Strip junk (e.g. a fake PNG header) in front of MPEG-TS or fMP4 data."""
    n = len(data)

    def ts_at(i):
        k = min(4, (n - i) // 188 - 1)
        return k >= 1 and data[i] == 0x47 and all(data[i + 188 * j] == 0x47 for j in range(1, k + 1))

    if ts_at(0) or data[4:8] in (b"ftyp", b"styp", b"moof", b"moov", b"sidx"):
        return data
    for i in range(min(n, 16384)):
        if data[i] == 0x47 and ts_at(i):
            return data[i:]
    for tag in (b"ftyp", b"styp", b"moof"):
        j = data.find(tag, 0, 16384)
        if j >= 4:
            return data[j - 4:]
    return data


# --------------------------------------------------------------------------
# in-page fetching
# --------------------------------------------------------------------------
class Ctx:
    def __init__(self, page, frame):
        self.page, self.frame = page, frame

    async def js(self, url, binary):
        for target in (self.frame, self.page.main_frame):
            try:
                return await target.evaluate(JS_FETCH, [url, binary])
            except Exception as e:  # frame detached etc.
                err = str(e)
        return {"status": 0, "error": err}


async def fetch_text(ctx, url):
    r = await ctx.js(url, False)
    if r.get("status") != 200:
        raise RuntimeError(f"{url} -> {r.get('status')} {r.get('error', '')}")
    return r["text"]


class Dbg:
    """Writes every non-200 attempt to hlsgrab.log; echoes to console with -v."""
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


async def fetch_bytes(ctx, url, hosts, retries, fname, dbg):
    """Returns (data, None) on success or (None, reason) on failure."""
    last = ""
    for attempt in range(retries):
        hard = True
        for h in list(hosts):
            t0 = time.time()
            r = await ctx.js(swap_host(url, h), True)
            s = r.get("status")
            ms = int((time.time() - t0) * 1000)
            dbg.stats[s] += 1
            if s == 200 and "b64" in r:
                if hosts[0] != h:  # remember what worked
                    hosts.remove(h)
                    hosts.insert(0, h)
                if attempt:
                    dbg(f"{fname}: ok via {h} on attempt {attempt + 1}")
                return base64.b64decode(r["b64"]), None
            extra = " ".join(x for x in (
                r.get("ct", ""),
                f"retry-after={r['retry']}" if r.get("retry") else "",
                f"cf-mitigated={r['mit']}" if r.get("mit") else "",
                (r.get("body") or r.get("error") or "").replace("\n", " ")[:160]) if x)
            last = f"{h} status={s} {ms}ms {extra}"
            dbg(f"{fname} attempt {attempt + 1}/{retries}: {last}")
            if s not in (403, 404):
                hard = False
        if hard:
            return None, last  # every host refuses; retrying won't help
        await asyncio.sleep(1.5 * (attempt + 1))
    return None, last


# --------------------------------------------------------------------------
# muxing
# --------------------------------------------------------------------------
def mux(folder, out_name, encrypted, log_fn=log):
    ff = shutil.which("ffmpeg")
    if not ff:
        log_fn("ffmpeg not found on PATH - skipping mux. Segments and local.m3u8 are in the folder.")
        return None
    base_opts = ["-allowed_extensions", "ALL", "-protocol_whitelist", "file,crypto,data"]
    for extra in (["-extension_picky", "0"], []):
        cmd = [ff, "-y", "-hide_banner", "-loglevel", "error", *base_opts, *extra,
               "-i", "local.m3u8", "-c", "copy", out_name]
        res = subprocess.run(cmd, cwd=folder, capture_output=True, text=True)
        if res.returncode == 0:
            return folder / out_name
        if "Unrecognized option" in res.stderr and extra:
            continue  # older ffmpeg without -extension_picky
        err = res.stderr.strip()
        break
    log_fn("ffmpeg playlist mux failed:", err[-400:] if err else "unknown error")

    if encrypted:
        log_fn("Playlist is encrypted, so plain concatenation won't work.")
        return None
    # fallback: binary-concatenate in playlist order, then remux
    log_fn("Falling back to concatenation + remux...")
    order = []
    for line in (folder / "local.m3u8").read_text().splitlines():
        line = line.strip()
        m = re.search(r'#EXT-X-MAP:.*URI="([^"]+)"', line)
        if m:
            order.append(m.group(1))
        elif line and not line.startswith("#"):
            order.append(line)
    joined = folder / "joined.tmp"
    with joined.open("wb") as w:
        for n in order:
            w.write((folder / n).read_bytes())
    res = subprocess.run([ff, "-y", "-hide_banner", "-loglevel", "error", "-i", str(joined),
                          "-c", "copy", str(folder / out_name)], capture_output=True, text=True)
    joined.unlink(missing_ok=True)
    if res.returncode == 0:
        return folder / out_name
    log_fn("ffmpeg remux failed:", res.stderr.strip()[-400:])
    return None


# --------------------------------------------------------------------------
# main flow
# --------------------------------------------------------------------------
def safe_name(s):
    s = re.sub(r"[^\w .\-]", "", s or "", flags=re.UNICODE)
    s = re.sub(r"\s+", " ", s).strip(" .")
    return s[:100] or time.strftime("video_%Y%m%d_%H%M%S")


async def poke(page):
    for fr in page.frames:
        try:
            await fr.evaluate(JS_PLAY)
        except Exception:
            pass
    for sel in PLAY_SELECTORS:
        try:
            await page.locator(sel).first.click(timeout=600, force=True)
            break
        except Exception:
            continue
    try:
        vp = page.viewport_size or {"width": 1280, "height": 720}
        await page.mouse.click(vp["width"] / 2, vp["height"] / 2)
    except Exception:
        pass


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

        captured = []          # [(url, frame)]
        seen_hosts = set()     # (netloc, first path component) of non-playlist requests

        def on_request(req):
            u = req.url
            pr = urlparse(u)
            if ".m3u8" in pr.path.lower():
                try:
                    fr = req.frame
                except Exception:
                    fr = page.main_frame
                if all(u != c[0] for c in captured):
                    captured.append((u, fr))
            else:
                seen_hosts.add((pr.netloc, first_comp(pr.path)))

        ctxb.on("request", on_request)

        log(f"Opening {args.url}")
        try:
            await page.goto(args.url, wait_until="domcontentloaded", timeout=60000)
        except Exception as e:
            log("  (page load warning:", str(e).splitlines()[0], ")")

        if args.m3u8:
            captured.append((args.m3u8, page.main_frame))
        else:
            deadline = time.time() + args.timeout
            last = 0
            while not captured and time.time() < deadline:
                await asyncio.sleep(0.5)
                if time.time() - last > 4:
                    await poke(page)
                    last = time.time()
            if not captured:
                log("No .m3u8 request seen. Try --headed (and click play / pass a Cloudflare "
                    "check yourself), --profile DIR to keep cookies, a longer --timeout, "
                    "or --m3u8 URL if you already know it.")
                await ctxb.close()
                return 1
        await asyncio.sleep(args.settle)  # let master + first segments show up
        for fr in page.frames:
            try:
                await fr.evaluate(JS_PAUSE)
            except Exception:
                pass

        title = await page.title()
        log(f"Playlists seen: {len(captured)}")
        for u, _ in captured:
            log("  ", u)

        # classify playlists
        chosen_url, chosen_text, chosen_frame = None, None, None
        masters = []
        medias = []
        for u, fr in captured:
            ctx = Ctx(page, fr)
            try:
                t = await fetch_text(ctx, u)
            except Exception as e:
                log("  could not read", u, "-", e)
                continue
            (masters if "#EXT-X-STREAM-INF" in t else medias).append((u, t, fr))
        if masters:
            mu, mt, mf = masters[0]
            variants = parse_master(mt, mu)
            if not variants:
                log("Master playlist had no variants.")
                await ctxb.close()
                return 1
            v = pick_variant(variants, args.quality)
            log(f"Variants: {sorted({x['height'] for x in variants if x['height']}) or 'unknown heights'}"
                f" -> using {v['height'] or '?'}p ({v['bandwidth']} bps)")
            chosen_url, chosen_frame = v["url"], mf
            chosen_text = await fetch_text(Ctx(page, mf), chosen_url)
        elif medias:
            chosen_url, chosen_text, chosen_frame = medias[-1]
            if len(medias) > 1:
                log("Several media playlists seen; using the last one. Override with --m3u8.")
        else:
            log("Could not read any playlist.")
            await ctxb.close()
            return 1

        ctx = Ctx(page, chosen_frame)
        if "#EXT-X-BYTERANGE" in chosen_text:
            log("Warning: playlist uses byte ranges; this tool downloads whole files only.")

        # output folder
        name = safe_name(args.name or title)
        folder = Path(args.out) / name
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "original.m3u8").write_text(chosen_text)
        local_text, assets = localize(chosen_text, chosen_url)
        (folder / "local.m3u8").write_text(local_text)
        encrypted = bool(re.search(r"#EXT-X-KEY:(?!.*METHOD=NONE)", chosen_text))
        log(f"{len(assets)} files -> {folder}")

        # host order: user hosts, hosts the player itself used, then the playlist's own
        orig = urlparse(chosen_url)
        hosts = list(args.host)
        for netloc, comp in sorted(seen_hosts):
            if comp == first_comp(orig.path) and netloc != orig.netloc and netloc not in hosts:
                hosts.append(netloc)
        if orig.netloc not in hosts:
            hosts.append(orig.netloc)
        log("Host order:", ", ".join(hosts))

        dbg = Dbg(folder / "hlsgrab.log", args.verbose)
        dbg(f"--- run: {args.url}")
        dbg(f"playlist={chosen_url} files={len(assets)} hosts={hosts} "
            f"concurrency={args.concurrency} retries={args.retries} delay={args.delay}")

        async def diag(tag):
            """Cookie + page health snapshot, to spot expired clearance or a dead page."""
            try:
                cks = await ctxb.cookies()
                parts = []
                for c in cks:
                    exp = c.get("expires", -1)
                    exp_s = time.strftime("%H:%M:%S", time.localtime(exp)) if exp and exp > 0 else "session"
                    parts.append(f"{c['name']}@{c['domain']} exp={exp_s}")
                dbg(f"[{tag}] now={time.strftime('%H:%M:%S')} cookies: " + "; ".join(parts))
            except Exception as e:
                dbg(f"[{tag}] could not read cookies: {e}")
            try:
                info = await page.evaluate("document.title + ' | ' + location.href")
                dbg(f"[{tag}] page alive: {info}")
            except Exception as e:
                dbg(f"[{tag}] PAGE NOT RESPONDING: {e}")

        sem = asyncio.Semaphore(args.concurrency)
        done = stripped = 0
        failed = []
        first_fail = []

        async def one(url, fname, kind):
            nonlocal done, stripped
            path = folder / fname
            if path.exists() and path.stat().st_size > 0:
                done += 1
                return
            async with sem:
                data, why = await fetch_bytes(ctx, url, hosts, args.retries, fname, dbg)
                if args.delay:
                    await asyncio.sleep(args.delay)
            if data is None:
                failed.append(fname)
                print(f"\r  FAILED {fname}: {why}" + " " * 10, flush=True)
                if not first_fail:
                    first_fail.append(1)
                    await diag(f"first failure at {done} done")
            else:
                if kind != "key" and not args.raw:
                    c = clean_segment(data)
                    if len(c) != len(data):
                        stripped += 1
                    data = c
                tmp = path.with_name(path.name + ".part")
                tmp.write_bytes(data)
                tmp.replace(path)
                done += 1
            print(f"\r  {done}/{len(assets)} done, {len(failed)} failed", end="", flush=True)

        t0 = time.time()
        await asyncio.gather(*(one(*a) for a in assets))
        print()
        log(f"Downloaded in {time.time() - t0:.0f}s" + (f", stripped fake header from {stripped} files" if stripped else ""))
        dbg(f"status counts: {dict(dbg.stats)}")
        if failed:
            await diag("end")
            log(f"Status counts across all attempts: {dict(dbg.stats)}")
            log(f"Details: {folder / 'hlsgrab.log'}")
        await ctxb.close()
        if browser:
            await browser.close()

    if failed:
        failed.sort(key=lambda n: [int(x) if x.isdigit() else x for x in re.split(r"(\d+)", n)])
        log(f"{len(failed)} files failed: {failed}")
        log("Not muxing. Re-run the same command to retry only these (try --host <alt host> too).")
        return 2

    if args.no_mux:
        log("Done (no mux). Playlist:", folder / "local.m3u8")
        return 0
    out = mux(folder, f"{name}.{args.ext}", encrypted)
    if out:
        log("Saved", out)
        return 0
    log("Mux did not complete; segments and local.m3u8 are kept in", folder)
    return 3


def main():
    ap = argparse.ArgumentParser(description="Grab an HLS video from a web page with Playwright.")
    ap.add_argument("url", help="page that plays the video")
    ap.add_argument("-o", "--out", default="downloads", help="output directory (default ./downloads)")
    ap.add_argument("-n", "--name", help="output name (default: page title)")
    ap.add_argument("-q", "--quality", type=int, help="max height, e.g. 720 (default: best)")
    ap.add_argument("--m3u8", help="playlist URL, skips detection")
    ap.add_argument("--host", action="append", default=[], metavar="NETLOC",
                    help="extra host to try for each file first (repeatable), e.g. c.surrit.com")
    ap.add_argument("-c", "--concurrency", type=int, default=4)
    ap.add_argument("--retries", type=int, default=4)
    ap.add_argument("--delay", type=float, default=0.0, help="seconds each worker waits after a request (rate limiting)")
    ap.add_argument("-v", "--verbose", action="store_true", help="echo every failed attempt (always logged to hlsgrab.log)")
    ap.add_argument("--timeout", type=int, default=60, help="seconds to wait for a playlist")
    ap.add_argument("--settle", type=float, default=3.0, help="seconds to keep watching after the first playlist")
    ap.add_argument("--headed", action="store_true", help="show the browser window")
    ap.add_argument("--profile", help="persistent browser profile dir (keeps cookies)")
    ap.add_argument("--exe", help="path to a Chrome/Chromium executable")
    ap.add_argument("--ua", help="override the User-Agent")
    ap.add_argument("--no-sandbox", action="store_true", help="needed when running as root/in containers")
    ap.add_argument("--raw", action="store_true", help="don't strip fake headers from segments")
    ap.add_argument("--no-mux", action="store_true", help="only download; skip ffmpeg")
    ap.add_argument("--ext", default="mp4", help="output container (mp4, mkv, ...)")
    args = ap.parse_args()
    sys.exit(asyncio.run(run(args)))


if __name__ == "__main__":
    main()
