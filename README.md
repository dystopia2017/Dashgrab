# Browser Media Grab

Three small command-line tools that download streaming video and audio by driving a **real Chromium browser** with [Playwright](https://playwright.dev/). The files are fetched from *inside* the page, so the requests carry the browser's own cookies, headers and TLS fingerprint. That is what lets them get through sites that return `403` or Cloudflare errors to `curl`, `yt-dlp` or `ffmpeg`.

| Tool | For | Typical sites |
|------|-----|---------------|
| [`dashgrab.py`](#dashgrabpy) | DASH (one big video file plus one audio file, fetched with byte ranges), with login cookies, queues and multi-part videos | bilibili.com |
| [`hlsgrab.py`](#hlsgrabpy) | HLS (`.m3u8` playlists with many small segments), including segments disguised as `.jpeg` / `.png` | Players built on hls.js and similar |
| [`mp3grab.py`](#mp3grabpy) | Every audio set linked from an archive page, downloaded as `.mp3` files | DJ-set archives such as infrared.fm |

> **Use responsibly.** Only download content you have the right to download, and respect each site's terms of service and applicable copyright law. These tools are provided as-is, without warranty.

## Requirements

- Python 3.9 or newer (developed and tested on 3.13)
- [Playwright for Python](https://playwright.dev/python/) (tested with 1.63) and its Chromium build
- [ffmpeg](https://ffmpeg.org/) on your `PATH` (used by `dashgrab.py` and `hlsgrab.py` to merge the downloaded pieces into an `.mp4`; `mp3grab.py` does not need it)

```bash
pip install -r requirements.txt
playwright install chromium
```

Check that `ffmpeg -version` works in the same terminal. You can use an installed Chrome instead of Playwright's Chromium with `--exe "C:\Program Files\Google\Chrome\Application\chrome.exe"`.

---

## dashgrab.py

```bash
python dashgrab.py "https://www.bilibili.com/video/BV1xxxxxxxxx/"
```

### Cookies (needed for higher qualities)

Bilibili only offers 1080p and above to logged-in accounts. Export your cookies in **Netscape `cookies.txt` format** from the browser you are logged in with (for example with a "cookies.txt" extension for Firefox or Chrome), and put the file next to where you run the command. `dashgrab.py` loads `./cookies.txt` automatically (then `cookies.txt` next to the script). Use `--cookies PATH` for a different file.

Only bilibili-related cookies are loaded; the rest of the file is ignored. If no cookie file is found it says so and waits for a key press, because the result would be low quality. Pass `--no-cookies` to continue anyway, or use `--profile DIR` with `--headed` and log in once by hand instead.

> **`cookies.txt` is your login.** Never commit it or share it. The included `.gitignore` already excludes it.

### What it does

- Reads the stream list from the page (`window.__playinfo__` or the player's `playurl` response) and picks the best video and audio. `-q 1080` caps the height, and `--codec avc|hevc|av1|best` picks the codec (default `avc`, the most compatible).
- Downloads both files in 8 MB byte-range chunks with `fetch()` inside the page, several at a time, then merges them with ffmpeg and deletes the `.m4s` pieces (`--keep` leaves them).
- **Resumable:** progress is saved per chunk. Re-run the same command, or press Ctrl+C to stop cleanly and carry on later. A finished video is detected and skipped (`--force` downloads it again).
- **Robust against flaky CDNs:** truncated responses are completed from where they stopped, stalled requests are aborted after 60 s (`--chunk-timeout`), and when many chunks fail in a row it pauses, reloads the page and retries with fresh signed links. It also reloads the page every 1 GiB (`--reload-gb`) to free browser memory.

### Several videos: queue files

Give it a text file instead of a URL and it runs every URL in it, one after another, sleeping between them (`--sleep`, default 10 s):

```text
# queue.txt  (blank lines and lines starting with # are ignored)
https://www.bilibili.com/video/BV1xxxxxxxxx/
https://www.bilibili.com/video/BV1yyyyyyyyy/
```

```bash
python dashgrab.py queue.txt
```

Finished URLs are recorded in `queue.txt.done` and failed ones in `queue.failed.txt`, so re-running the same command only retries what is left. Your queue file is never modified.

### Multi-part videos (playlists)

Some pages hold several parts under one BV id (`?p=1`, `?p=2`, ...). By default **all parts are downloaded**, in order:

```text
Series Title BV1xxxxxxxxx/
    Series Title (01 of 12).mp4
    Series Title (02 of 12).mp4
    ...
```

A URL that ends in `?p=4` downloads just that part. `--parts 2-5` or `--parts 1,3,7-9` picks specific ones.

### Options

| Option | Meaning |
|--------|---------|
| `-o DIR`, `-n NAME` | output directory (default: current directory) / output name |
| `-q HEIGHT`, `--codec C` | quality cap and preferred codec |
| `--cookies FILE`, `--no-cookies` | cookie file / run without cookies |
| `--parts SPEC` | which parts of a multi-part video |
| `--sleep S` | pause between queue items and between parts (a random 0 to 25% is added) |
| `-c N`, `--chunk-mb N` | parallel chunk requests / chunk size |
| `--chunk-timeout S`, `--retries N`, `--rounds N`, `--delay S` | stall limit, retries per chunk, extra retry attempts, pause per request |
| `--reload-gb G` | reload the page every G GiB (0 = never) |
| `--headed`, `--profile DIR` | show the browser / keep a browser profile (logins) |
| `--keep`, `--no-mux`, `--force`, `--ext EXT` | keep `.m4s` files / download only / redo finished videos / container (default `mp4`) |
| `-v` | echo every failed attempt (always written to `dashgrab.log`) |

Run `python dashgrab.py --help` for the full list.

---

## hlsgrab.py

```bash
python hlsgrab.py "https://example.com/page-with-the-video"
```

What it does:

1. Opens the page, clicks around to start the player, and records the `.m3u8` request the page makes.
2. If that is a master playlist, picks the best quality (cap it with `-q 720`).
3. Downloads every segment with `fetch()` inside the page. If the player uses a different host for the segments than the playlist does (a CDN front, for example), it learns that host from the page's own traffic and tries it first. You can add hosts yourself with `--host`.
4. Saves the segments **under their original filenames**, writes `original.m3u8` plus a `local.m3u8` that points at the local files, and strips fake image headers (for example a PNG header in front of each MPEG-TS segment).
5. Muxes with ffmpeg. It also fetches the encryption key and init segment if the playlist has them.

It can be re-run safely: files already on disk are skipped, so re-running the same command retries only what failed. If any segment fails it does not mux and tells you which ones.

Output goes to `./downloads/<page title>/` by default (`-o` changes it).

Useful options:

| Option | Meaning |
|--------|---------|
| `-o DIR`, `-n NAME` | output directory / output name |
| `-q HEIGHT` | maximum quality, e.g. `720` |
| `--m3u8 URL` | skip detection and use this playlist (still needs the page, for the right origin and cookies) |
| `--host NETLOC` | extra host to try for each file first, repeatable |
| `--headed` | show the browser window, e.g. to click through a Cloudflare check |
| `--profile DIR` | keep cookies between runs, so a check you passed once stays passed |
| `-c N`, `--retries N`, `--delay S` | parallelism, retries, and a pause per request for rate limiting |
| `--raw` | do not strip fake image headers |
| `--no-mux` | download only |
| `-v` | echo every failed attempt (they are always written to `hlsgrab.log`) |

If no playlist is found, try `--headed` (and click play or pass the check yourself), `--profile`, a longer `--timeout`, or `--m3u8`.

---

## mp3grab.py

Downloads every DJ set / show linked from an archive page, for example a DJ's page on [infrared.fm](https://infrared.fm/).

```bash
python mp3grab.py "https://infrared.fm/archive/dj/some-dj"
```

What it does:

1. Opens the page, scrolls so lazy-loaded entries appear, and collects every link to a show page (`/archive/show/...`). It follows "next page" links and removes duplicates. If you give it a single show page, it downloads just that show.
2. Opens each show page and finds the audio file. It clicks the **Download** button the way you would, and takes the file URL from the new tab or download the button opens. If there is no such button it falls back to `<audio>` / `<source>` tags, `.mp3` links, `og:audio` meta tags, URLs inside the page's scripts, and audio responses seen on the network (pressing Play if needed). Live-radio streams are ignored (`--ignore`).
3. Downloads the file in 8 MB `Range` requests from inside the browser session, so it carries the browser's cookies. Interrupted files resume from where they stopped (`.part`), and files already finished are skipped, so re-running the same command only fetches what is missing.

Files keep the site's own filename, which normally already contains the show name, date and time (for example `the_distant_planet_show_2026-12-10_10-00-46-171.mp3`), so they never collide. Each file gets a small `.url` sidecar recording where it came from.

Output goes to the current directory unless you pass `-o`. Show pages that fail are written to `mp3grab.failed.txt`, which you can pass back in as the input file to retry just those.

**Archive:** every show that downloads successfully is recorded in `archive.txt` in the output folder (one line per show: the show page URL, a tab, the filename). On later runs, anything listed there is skipped without even opening its page, so running the same command again only fetches **new sets**. `--limit N` counts only new sets. Delete a line from `archive.txt` (or the whole file) to download that show again, use `--archive FILE` to keep the archive somewhere else, or `--no-archive` to ignore it. An archived show is skipped even if you have moved or deleted its mp3.

Useful options:

| Option | Meaning |
|--------|---------|
| `-o DIR` | output directory (default: current directory) |
| `--list` | only list the show pages found, download nothing |
| `--limit N` | only the first N shows |
| `--sleep S` | pause between shows (default 3 s) |
| `--inspect` | write diagnostics for the first shows to `mp3grab-inspect.txt` and download nothing |
| `--show-pattern RE` | regex a link must match to count as a show page (default `/archive/show/`) |
| `--ignore RE` | URLs to ignore, such as live streams (default `live\.mp3`) |
| `--archive FILE`, `--no-archive` | archive file of finished shows (default `archive.txt` in the output folder) / ignore it |
| `--no-next` | do not follow "next page" links |
| `--cookies FILE` | Netscape `cookies.txt` (`./cookies.txt` is used automatically if present) |
| `--headed`, `--profile DIR` | show the browser / keep a browser profile |
| `--chunk-mb N`, `--retries N`, `--timeout S` | chunk size, retries per chunk, per-request timeout |

A good first run is `--list`, to check that all the shows you expect are found. If a show reports "no audio found", run with `--inspect` and look at `mp3grab-inspect.txt`: it lists every audio URL candidate and every non-image request the page made.

Instead of a URL you can also give a text file with one page URL per line (blank lines and `#` comments are ignored).

---

## Troubleshooting

- **"No stream info / no .m3u8 found":** run with `--headed`; if the site shows a verification step, complete it in the window. `--profile DIR` keeps the result for next time.
- **Only low quality (bilibili):** the cookies did not take effect. Look for `SESSDATA: yes` in the first lines of output, and re-export the cookies if they have expired.
- **Chunks keep failing:** open the `dashgrab.log` / `hlsgrab.log` in the video's folder. `status=0` means no HTTP reply reached the browser (network drop, or an error reply the browser could not read); `403` / `429` means the server is refusing or throttling you. Try `-c 2 --delay 0.5`.
- **"No audio found" (mp3grab):** run with `--inspect` and check `mp3grab-inspect.txt`; `--headed` lets you watch the page, and `--cookies` / `--profile` help if the site wants a login.
- **ffmpeg not found:** install it and make sure it is on your `PATH`. The downloaded files are kept, so you can mux later.
- **Running as root or in a container:** add `--no-sandbox`.

Sites change their players without notice. If a download stops working, `-v` and the log file are the place to start.

## License

Released into the public domain under [CC0 1.0 Universal](LICENSE). Use it, change it, and redistribute it however you like, with no conditions.

## Disclaimer

This software is provided "as is", without warranty of any kind, express or implied, including but not limited to merchantability, fitness for a particular purpose and non-infringement. In no event shall the author or contributors be liable for any claim, damages or other liability, whether in an action of contract, tort or otherwise, arising from, out of or in connection with this software or its use, including any use that breaks a website's terms of service, infringes someone's rights or violates the law. You are solely responsible for how you use it and for having the right to download what you download.

## Credits

Written with the help of [Claude](https://claude.ai) (Anthropic).
