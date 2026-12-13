#!/usr/bin/env python3
"""
mp3grab - download every DJ set / show linked from an archive page.

    python mp3grab.py https://infrared.fm/archive/dj/louise-plus-one
    python mp3grab.py sets.txt                 # text file, one page URL per line
    python mp3grab.py URL --list               # only list what would be downloaded
    python mp3grab.py URL --inspect            # diagnostics (see below)

How it works
  1. Opens the page in a real Chromium (Playwright), scrolls to load lazy content
     and collects every link that looks like a show page (--show-pattern).
     If the page you give is itself a show page, it is treated as a single show.
  2. Opens each show page and looks for the audio file in several ways:
       <audio>/<source>, <a href=*.mp3> / download links, og:audio meta,
       URLs inside page scripts/JSON, and audio responses seen on the network
       (also after pressing a Play / Download button if nothing was found).
     Live-radio streams are ignored (--ignore).
  3. Downloads each file with Range requests (8 MB chunks), resumable (.part),
     skips files already finished, names them "YYYY-MM-DD Title.mp3".

If it reports "no audio found" for a show, run with --inspect and send me the
mp3grab-inspect.txt it writes: it lists every candidate URL and every
non-image network request the page made.
"""
import argparse, asyncio, json, os, re, sys, time
from urllib.parse import urljoin, urlparse, unquote

AUDIO_EXT = r"\.(?:mp3|m4a|aac|ogg|opus|wav|flac)"
AUDIO_URL_RE = re.compile(r"https?:(?:\\?/){2}[^\s\"'<>)]+?" + AUDIO_EXT + r"(?:\?[^\s\"'<>\\)]*)?", re.I)
DATE_RE = re.compile(r"(\d{4})[-_.](\d{2})[-_.](\d{2})")

JS_COLLECT = r"""
() => {
  const out = [];
  const add = (u, why) => { if (u) out.push([u, why]); };
  document.querySelectorAll('audio').forEach(a => { add(a.currentSrc || a.src, 'audio'); });
  document.querySelectorAll('audio source, video source, source[type^="audio"]').forEach(s => add(s.src, 'source'));
  document.querySelectorAll('a[href]').forEach(a => {
    const h = a.href;
    if (/\.(mp3|m4a|aac|ogg|opus|wav|flac)(\?|#|$)/i.test(h)) add(h, 'link');
    else if (a.hasAttribute('download')) add(h, 'download-attr');
  });
  document.querySelectorAll('meta[property="og:audio"],meta[property="og:audio:url"],meta[name="twitter:player:stream"]')
    .forEach(m => add(m.content, 'meta'));
  document.querySelectorAll('[data-src],[data-url],[data-audio],[data-file],[data-href]').forEach(e => {
    for (const k of ['src','url','audio','file','href']) { const v = e.dataset[k]; if (v && /\.(mp3|m4a|aac|ogg|opus|wav|flac)/i.test(v)) add(v, 'data-attr'); }
  });
  return out;
}
"""

JS_LINKS = "() => [...document.querySelectorAll('a[href]')].map(a => [a.href, (a.textContent||'').trim().slice(0,120)])"
JS_META = "() => ({title: (document.querySelector('meta[property=\"og:title\"]')||{}).content || document.title || '', h1: (document.querySelector('h1')||{}).innerText || ''})"


def log(*a):
    print(*a, flush=True)


def safe(s, n=120):
    s = re.sub(r'[<>:"/\\|?*\x00-\x1f]', " ", s)
    s = re.sub(r"\s+", " ", s).strip(" .")
    return s[:n].strip(" .") or "untitled"


def is_audio_url(u):
    return bool(re.search(AUDIO_EXT + r"(?:[?#]|$)", urlparse(u).path + ("?" if urlparse(u).query else ""), re.I)) or \
        bool(re.search(AUDIO_EXT + r"(?:\?|$)", u, re.I))


def clean_candidate(u):
    return u.replace("\\/", "/").replace("\\u0026", "&").replace("&amp;", "&").strip()


def load_cookies(path, ctx_cookies):
    """Netscape cookies.txt -> playwright cookies (all domains kept)."""
    n = 0
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.rstrip("\n")
            if line.startswith("#HttpOnly_"):
                line = line[len("#HttpOnly_"):]
            if not line or line.startswith("#"):
                continue
            p = line.split("\t")
            if len(p) < 7:
                continue
            dom, _, path_, secure, exp, name, val = p[:7]
            c = {"name": name, "value": val, "domain": dom, "path": path_, "secure": secure.upper() == "TRUE"}
            try:
                e = int(exp)
                if e > 0:
                    c["expires"] = e
            except ValueError:
                pass
            ctx_cookies.append(c)
            n += 1
    return n


class Grabber:
    def __init__(self, a):
        self.a = a
        self.ignore = re.compile(a.ignore, re.I) if a.ignore else None
        self.show_re = re.compile(a.show_pattern, re.I)
        self.seen_audio = {}  # audio url -> output file
        self.archive_path = None
        self.archive = set()

    def load_archive(self, outdir):
        a = self.a
        if a.no_archive:
            return
        self.archive_path = os.path.abspath(a.archive or os.path.join(outdir, "archive.txt"))
        if os.path.exists(self.archive_path):
            with open(self.archive_path, encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if line and not line.startswith("#"):
                        self.archive.add(line.split("\t")[0])
            log(f"archive: {len(self.archive)} finished show(s) in {self.archive_path}")

    def add_archive(self, show_url, filename):
        if not self.archive_path or show_url in self.archive:
            return
        self.archive.add(show_url)
        with open(self.archive_path, "a", encoding="utf-8") as f:
            f.write(f"{show_url}\t{filename}\n")

    # ---------------------------------------------------------------- browser
    async def start(self, pw):
        a = self.a
        kw = {"headless": not a.headed, "args": ["--no-sandbox"] if a.no_sandbox else []}
        if a.exe:
            kw["executable_path"] = a.exe
        if a.profile:
            self.ctx = await pw.chromium.launch_persistent_context(a.profile, **kw)
            self.browser = None
        else:
            self.browser = await pw.chromium.launch(**kw)
            self.ctx = await self.browser.new_context()
        if a.cookies and os.path.exists(a.cookies):
            cs = []
            log(f"loaded {load_cookies(a.cookies, cs)} cookies from {a.cookies}")
            try:
                await self.ctx.add_cookies(cs)
            except Exception as e:
                log("  (some cookies rejected:", str(e)[:100], ")")
        if self.ignore:  # never open live streams: they never finish
            await self.ctx.route(self.ignore, lambda r: r.abort())

    async def stop(self):
        await self.ctx.close()
        if self.browser:
            await self.browser.close()

    async def goto(self, page, url):
        for i in range(3):
            try:
                await page.goto(url, wait_until="domcontentloaded", timeout=60000)
                try:
                    await page.wait_for_load_state("networkidle", timeout=8000)
                except Exception:
                    pass
                return True
            except Exception as e:
                log(f"   load problem ({str(e)[:80]}), retry {i+1}/3")
                await asyncio.sleep(2)
        return False

    # ---------------------------------------------------------------- listing
    async def collect_shows(self, url):
        page = await self.ctx.new_page()
        if not await self.goto(page, url):
            await page.close()
            return []
        # scroll / click "load more" until the number of links stops growing
        last, stable = -1, 0
        for _ in range(60):
            await page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
            await page.wait_for_timeout(700)
            for sel in ("text=/^\\s*(load|show|view) more\\s*$/i", "button:has-text('Load more')", "a:has-text('Load more')"):
                try:
                    el = page.locator(sel).first
                    if await el.count() and await el.is_visible():
                        await el.click(timeout=1500)
                        await page.wait_for_timeout(800)
                except Exception:
                    pass
            n = await page.evaluate("document.querySelectorAll('a[href]').length")
            stable = stable + 1 if n == last else 0
            last = n
            if stable >= 3:
                break
        links = await page.evaluate(JS_LINKS)
        # pagination: ?page=N / "next" links
        here = urlparse(url)
        shows, seen = [], set()
        for href, text in links:
            href = href.split("#")[0]
            if not self.show_re.search(href) or href.rstrip("/") == url.rstrip("/"):
                continue
            if href in seen:
                continue
            seen.add(href)
            shows.append((href, text))
        nxt = None
        for href, text in links:
            if re.fullmatch(r"(next|next page|older|›|»|>)", text.strip(), re.I):
                nxt = href
        await page.close()
        return shows, nxt

    # ---------------------------------------------------------------- one show
    async def find_audio(self, url, inspect=False):
        page = await self.ctx.new_page()
        net = []  # (url, ctype, length)

        async def on_resp(r):
            try:
                h = r.headers
                ct = h.get("content-type", "")
                cl = h.get("content-length", "")
                net.append((r.url, ct, cl, r.status))
            except Exception:
                pass

        page.on("response", lambda r: asyncio.ensure_future(on_resp(r)))
        popups, dl_urls = [], []

        def on_new_page(p):
            popups.append(p)
            p.on("download", lambda d: dl_urls.append(d.url))
            p.on("response", lambda r: asyncio.ensure_future(on_resp(r)))

        self.ctx.on("page", on_new_page)
        page.on("download", lambda d: dl_urls.append(d.url))
        ok = await self.goto(page, url)
        if not ok:
            await page.close()
            return None, None, [], net
        await page.wait_for_timeout(1500)

        def cands_from_net():
            out = []
            for u, ct, cl, st in net:
                if st in (200, 206) and (ct.lower().startswith("audio/") or is_audio_url(u)
                                         or (ct.lower() == "application/octet-stream" and is_audio_url(u))):
                    out.append((u, "network"))
            return out

        async def gather():
            c = []
            for u, why in await page.evaluate(JS_COLLECT):
                c.append((clean_candidate(u), why))
            html = await page.content()
            for m in AUDIO_URL_RE.finditer(html):
                c.append((clean_candidate(m.group(0)), "page-source"))
            c += cands_from_net()
            for p in popups:  # new tab opened by a Download button
                try:
                    if p.url.startswith("http") and p is not page:
                        c.append((p.url, "popup"))
                except Exception:
                    pass
            c += [(u, "popup") for u in dl_urls]
            res, seen = [], set()
            for u, why in c:
                if not u.startswith("http"):
                    u = urljoin(url, u)
                if self.ignore and self.ignore.search(u):
                    continue
                if u in seen or u.startswith("blob:"):
                    continue
                seen.add(u)
                res.append((u, why))
            return res

        # 1) click the Download button(s): the site opens the real file URL in a new tab
        clicked = False
        for sel in ("a:has-text('Download')", "button:has-text('Download')", "text=/^\\s*download/i",
                    "[aria-label*='ownload' i]", "[title*='ownload' i]"):
            try:
                el = page.locator(sel).first
                if await el.count():
                    await el.click(timeout=3000)
                    clicked = True
                    await page.wait_for_timeout(2500)
                    break
            except Exception:
                pass
        cands = await gather()
        # 2) nothing yet: try Play buttons so the player requests the file
        if not cands:
            for sel in ("button:has-text('Play')", "[aria-label*='play' i]", "[class*='play' i]"):
                try:
                    el = page.locator(sel).first
                    if await el.count():
                        await el.click(timeout=2000)
                        await page.wait_for_timeout(2500)
                        cands = await gather()
                        if cands:
                            break
                except Exception:
                    pass
        meta = await page.evaluate(JS_META)
        self.ctx.remove_listener("page", on_new_page)
        for p in popups:
            try:
                await p.close()
            except Exception:
                pass
        if inspect:
            self.dump = (await page.content())
        await page.close()
        # prefer: real file links > network audio > the rest
        rank = {"popup": 0, "download-attr": 0, "link": 0, "source": 1, "audio": 1, "network": 2, "meta": 3, "data-attr": 3, "page-source": 4}
        cands.sort(key=lambda x: rank.get(x[1], 9))
        return (cands[0][0] if cands else None), meta, cands, net

    # ---------------------------------------------------------------- download
    async def download(self, aurl, out, referer):
        a = self.a
        part = out + ".part"
        headers = {"Referer": referer}
        req = self.ctx.request

        async def fetch(extra):
            for i in range(a.retries + 1):
                try:
                    r = await req.get(aurl, headers={**headers, **extra}, timeout=a.timeout * 1000)
                    if r.status in (200, 206, 416):
                        return r
                    log(f"   HTTP {r.status} (try {i+1})")
                except Exception as e:
                    log(f"   {str(e)[:90]} (try {i+1})")
                await asyncio.sleep(min(2 * (i + 1), 10))
            return None

        have = os.path.getsize(part) if os.path.exists(part) else 0
        # probe size
        r = await fetch({"Range": f"bytes={have}-{have + a.chunk_mb * 1048576 - 1}"})
        if r is None:
            return False
        total = None
        if r.status == 206:
            m = re.search(r"/(\d+)\s*$", r.headers.get("content-range", ""))
            total = int(m.group(1)) if m else None
        elif r.status == 416:  # already complete?
            if have:
                os.replace(part, out)
                return True
            return False
        else:  # server ignored Range: take the whole body
            body = await r.body()
            with open(part, "wb") as f:
                f.write(body)
            os.replace(part, out)
            return True

        t0, start_have = time.time(), have
        with open(part, "ab" if have else "wb") as f:
            if have:
                f.seek(have)
            body = await r.body()
            f.write(body)
            have += len(body)
            while total is None or have < total:
                r = await fetch({"Range": f"bytes={have}-{have + a.chunk_mb * 1048576 - 1}"})
                if r is None:
                    return False
                if r.status == 416:
                    break
                body = await r.body()
                if not body:
                    break
                f.write(body)
                have += len(body)
                sp = (have - start_have) / max(time.time() - t0, 0.1) / 1048576
                print(f"\r   {have/1048576:8.1f}/{(total or 0)/1048576:.1f} MB  {sp:5.1f} MB/s", end="", flush=True)
        print()
        if total and have < total:
            return False
        os.replace(part, out)
        return True

    # ---------------------------------------------------------------- naming
    def make_name(self, show_url, meta, aurl):
        """Use the file's own name from the URL (it already holds show name + date + time)."""
        base = unquote(os.path.basename(urlparse(aurl).path))
        stem, ext = os.path.splitext(base)
        if not re.fullmatch(r"\.\w{2,5}", ext or ""):
            stem, ext = base, ".mp3"
        return safe(stem or "audio", 200) + ext.lower()

    # ---------------------------------------------------------------- main loop
    async def run_page(self, url, outdir):
        a = self.a
        log(f"\n== {url}")
        res = await self.collect_shows(url)
        shows, nxt = res if res else ([], None)
        pages = 1
        while nxt and nxt not in (url,) and pages < 50 and a.follow_next:
            log(f"   next page: {nxt}")
            r2 = await self.collect_shows(nxt)
            more, nxt2 = r2 if r2 else ([], None)
            known = {s[0] for s in shows}
            new = [s for s in more if s[0] not in known]
            if not new:
                break
            shows += new
            nxt, pages = nxt2, pages + 1
        if not shows:
            log("   no show links found - treating this URL as a single show page")
            shows = [(url, "")]
        log(f"   {len(shows)} show(s) found")
        done_before = [x for x in shows if x[0] in self.archive]
        if done_before:
            shows = [x for x in shows if x[0] not in self.archive]
            log(f"   {len(done_before)} already in archive, skipped; {len(shows)} new")
        if a.limit:
            shows = shows[: a.limit]
        if a.list:
            for h, t in shows:
                log("   ", h)
            return 0, 0, []
        ok = fail = 0
        failed = []
        for i, (surl, _) in enumerate(shows, 1):
            log(f"\n[{i}/{len(shows)}] {surl}")
            aurl, meta, cands, net = await self.find_audio(surl, inspect=a.inspect)
            if a.inspect:
                self.write_inspect(surl, meta, cands, net)
                if i >= a.inspect_n:
                    break
                continue
            if not aurl:
                log("   no audio found on this page (run with --inspect)")
                fail += 1
                failed.append(surl)
                continue
            if aurl in self.seen_audio:
                log(f"   same file as {self.seen_audio[aurl]}, skipping")
                continue
            name = self.make_name(surl, meta, aurl)
            out = os.path.join(outdir, name)
            n = 2
            while os.path.exists(out) and self.seen_audio.get(aurl) != out and os.path.exists(out + ".url") \
                    and open(out + ".url").read().strip() != aurl:
                out = os.path.join(outdir, os.path.splitext(name)[0] + f" ({n})" + os.path.splitext(name)[1])
                n += 1
            if os.path.exists(out) and not os.path.exists(out + ".part"):
                log(f"   exists: {os.path.basename(out)}")
                self.seen_audio[aurl] = out
                self.add_archive(surl, os.path.basename(out))
                ok += 1
                continue
            log(f"   {aurl}\n   -> {os.path.basename(out)}")
            if await self.download(aurl, out, surl):
                with open(out + ".url", "w") as f:
                    f.write(aurl)
                self.seen_audio[aurl] = out
                self.add_archive(surl, os.path.basename(out))
                ok += 1
                log("   done")
            else:
                fail += 1
                failed.append(surl)
                log("   FAILED (re-run to resume)")
            if i < len(shows):
                await asyncio.sleep(a.sleep)
        return ok, fail, failed

    def write_inspect(self, surl, meta, cands, net):
        path = os.path.join(self.a.out, "mp3grab-inspect.txt")
        with open(path, "a", encoding="utf-8") as f:
            f.write(f"=== {surl}\nmeta: {json.dumps(meta)}\n\nCANDIDATES:\n")
            for u, why in cands:
                f.write(f"  [{why}] {u}\n")
            f.write("\nNETWORK (non-image):\n")
            for u, ct, cl, st in net:
                if ct.startswith("image/") or ct.startswith("font/"):
                    continue
                f.write(f"  {st} {ct or '-'} len={cl or '-'} {u[:200]}\n")
            f.write("\nAUDIO-ish / button text in HTML:\n")
            html = getattr(self, "dump", "")
            for m in re.finditer(r"<(?:a|button|audio|source|iframe)\b[^>]*>", html, re.I):
                t = m.group(0)
                if re.search(r"download|play|audio|mp3|source|iframe|mixcloud|soundcloud", t, re.I):
                    f.write("  " + t[:300] + "\n")
            f.write("\n")
        log(f"   inspect data appended to {path}")


def read_targets(arg):
    if os.path.isfile(arg):
        with open(arg, encoding="utf-8") as f:
            return [l.strip() for l in f if l.strip() and not l.lstrip().startswith("#")]
    return [arg]


async def amain(a):
    from playwright.async_api import async_playwright
    a.out = os.path.abspath(a.out or os.getcwd())
    os.makedirs(a.out, exist_ok=True)
    if a.cookies is None and os.path.exists("cookies.txt"):
        a.cookies = "cookies.txt"
    g = Grabber(a)
    g.load_archive(a.out)
    tot_ok = tot_fail = 0
    failed = []
    async with async_playwright() as pw:
        await g.start(pw)
        try:
            for t in read_targets(a.target):
                ok, fail, f = await g.run_page(t, a.out)
                tot_ok += ok
                tot_fail += fail
                failed += f
        finally:
            await g.stop()
    if failed:
        p = os.path.join(a.out, "mp3grab.failed.txt")
        open(p, "w").write("\n".join(failed) + "\n")
        log(f"\nfailed pages written to {p} (use it as the input file to retry)")
    elif not a.list and not a.inspect:
        p = os.path.join(a.out, "mp3grab.failed.txt")
        if os.path.exists(p):
            os.remove(p)
    log(f"\nfinished: {tot_ok} ok, {tot_fail} failed")
    return 1 if tot_fail else 0


def main():
    p = argparse.ArgumentParser(description="Download all DJ sets/shows linked from an archive page.")
    p.add_argument("target", help="archive page URL, a show page URL, or a text file with URLs")
    p.add_argument("-o", "--out", help="output folder (default: current folder)")
    p.add_argument("--list", action="store_true", help="only list the show pages found")
    p.add_argument("--inspect", action="store_true", help="write diagnostics for the first shows to mp3grab-inspect.txt, no download")
    p.add_argument("--inspect-n", type=int, default=2, help="how many shows --inspect looks at (default 2)")
    p.add_argument("--limit", type=int, default=0, help="only the first N shows")
    p.add_argument("--show-pattern", default=r"/archive/show/", help="regex a link must match to count as a show page")
    p.add_argument("--ignore", default=r"live\.mp3", help="regex of URLs to ignore (live streams)")
    p.add_argument("--archive", help="archive file of finished shows (default: archive.txt in the output folder)")
    p.add_argument("--no-archive", action="store_true", help="ignore and do not write the archive file")
    p.add_argument("--no-next", dest="follow_next", action="store_false", help="don't follow 'next page' links")
    p.add_argument("--sleep", type=float, default=3, help="seconds between shows (default 3)")
    p.add_argument("--chunk-mb", type=int, default=8)
    p.add_argument("--retries", type=int, default=4)
    p.add_argument("--timeout", type=int, default=90, help="per-request timeout seconds")
    p.add_argument("--cookies", help="Netscape cookies.txt (default: ./cookies.txt if present)")
    p.add_argument("--headed", action="store_true", help="show the browser window")
    p.add_argument("--exe", help="path to Chrome/Chromium executable")
    p.add_argument("--no-sandbox", action="store_true")
    p.add_argument("--profile", help="persistent browser profile folder")
    a = p.parse_args()
    try:
        sys.exit(asyncio.run(amain(a)))
    except KeyboardInterrupt:
        log("\ninterrupted - re-run the same command to resume")
        sys.exit(130)


if __name__ == "__main__":
    main()
