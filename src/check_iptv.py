#!/usr/bin/env python3
"""Fetch public IPTV playlists, test stream connectivity, publish clean M3U files.

Stdlib only. A channel counts as online only when we can fetch its HLS
manifest *and* a slice of a real media segment (or a slice of a direct
stream), not merely when the URL returns HTTP 200.
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import ssl
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

DEFAULT_UA = "VLC/3.0.20 LibVLC/3.0.20"
ATTR_RE = re.compile(r'([\w-]+)="([^"]*)"')


@dataclass
class Channel:
    name: str
    url: str
    group: str = ""
    tvg_id: str = ""
    logo: str = ""
    source: str = ""
    user_agent: str = ""
    referrer: str = ""
    # Curated official streams that are geo-restricted to their home country:
    # kept in their dedicated output even when this checker (running abroad)
    # cannot verify them.
    keep_unverified: bool = False
    # check results
    status: str = "pending"          # online | http_error | blocked | timeout | invalid | error
    http_status: int = 0
    latency_ms: int = 0
    speed_kbps: int = 0
    resolution: str = ""
    bandwidth: int = 0
    score: int = 0
    detail: str = ""

    @property
    def key(self) -> str:
        if self.tvg_id:
            return "id:" + self.tvg_id.lower()
        return "name:" + re.sub(r"\W+", "", self.name.lower()) + "|" + self.group.lower()


# ---------------------------------------------------------------- parsing

def parse_m3u(text: str, source: str) -> list[Channel]:
    channels: list[Channel] = []
    pending: dict | None = None
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("#EXTINF"):
            attrs = dict(ATTR_RE.findall(line))
            name = line.rsplit(",", 1)[-1].strip() if "," in line else ""
            pending = {
                "name": name or attrs.get("tvg-name", "Unknown"),
                "group": attrs.get("group-title", ""),
                "tvg_id": attrs.get("tvg-id", ""),
                "logo": attrs.get("tvg-logo", ""),
                "source": source,
                "user_agent": "",
                "referrer": "",
            }
        elif line.startswith("#EXTVLCOPT:") and pending is not None:
            opt = line[len("#EXTVLCOPT:"):]
            if opt.startswith("http-user-agent="):
                pending["user_agent"] = opt.split("=", 1)[1].strip()
            elif opt.startswith("http-referrer="):
                pending["referrer"] = opt.split("=", 1)[1].strip()
        elif line.startswith("#"):
            continue
        elif pending is not None:
            channels.append(Channel(url=line, **pending))
            pending = None
    return channels


def parse_hls(text: str, base_url: str) -> dict:
    """Return {'variants': [...], 'segments': [...]} with absolute URLs."""
    variants, segments = [], []
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    for i, line in enumerate(lines):
        if line.startswith("#EXT-X-STREAM-INF"):
            attrs = dict(re.findall(r'([\w-]+)=("[^"]*"|[^,]*)', line))
            nxt = next((ln for ln in lines[i + 1:] if not ln.startswith("#")), "")
            if nxt:
                variants.append({
                    "url": urllib.parse.urljoin(base_url, nxt),
                    "bandwidth": int(attrs.get("BANDWIDTH", "0") or 0),
                    "resolution": attrs.get("RESOLUTION", "").strip('"'),
                })
        elif not line.startswith("#"):
            segments.append(urllib.parse.urljoin(base_url, line))
    return {"variants": variants, "segments": segments}


def dedupe(channels: list[Channel]) -> list[Channel]:
    """Drop exact-URL duplicates, preferring the entry with richer metadata."""
    by_url: dict[str, Channel] = {}
    for ch in channels:
        old = by_url.get(ch.url)
        if old is None or (bool(ch.tvg_id), bool(ch.logo), bool(ch.group)) > \
                (bool(old.tvg_id), bool(old.logo), bool(old.group)):
            if old is not None:
                ch.keep_unverified = ch.keep_unverified or old.keep_unverified
            by_url[ch.url] = ch
        elif ch.keep_unverified:
            old.keep_unverified = True
    return list(by_url.values())


# ---------------------------------------------------------------- fetching

_host_locks: dict[str, threading.Semaphore] = {}
_host_locks_guard = threading.Lock()


def host_semaphore(url: str, per_host: int) -> threading.Semaphore:
    host = urllib.parse.urlsplit(url).netloc.lower()
    with _host_locks_guard:
        if host not in _host_locks:
            _host_locks[host] = threading.Semaphore(per_host)
        return _host_locks[host]


def fetch(url: str, headers: dict, timeout: float, max_bytes: int,
          per_host: int) -> tuple[int, bytes, str, float, float]:
    """GET up to max_bytes. Returns (status, body, final_url, ttfb_s, total_s)."""
    req = urllib.request.Request(url, headers=headers)
    ctx = ssl.create_default_context()
    start = time.monotonic()
    with host_semaphore(url, per_host):
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
            ttfb = time.monotonic() - start
            body = resp.read(max_bytes)
            return resp.status, body, resp.geturl(), ttfb, time.monotonic() - start


def looks_like_stream(body: bytes) -> bool:
    if body.startswith(b"#EXTM3U"):
        return True
    if len(body) >= 188 and body[0] == 0x47 and body[188] == 0x47:  # MPEG-TS sync
        return True
    if body[4:8] in (b"ftyp", b"styp"):  # MP4 / fMP4
        return True
    if body.startswith(b"FLV"):
        return True
    return False


def score_channel(ch: Channel) -> int:
    s = 50
    if ch.url.startswith("https://"):
        s += 5
    if ch.latency_ms < 500:
        s += 15
    elif ch.latency_ms < 1500:
        s += 10
    elif ch.latency_ms < 3000:
        s += 5
    if ch.speed_kbps > 8000:
        s += 15
    elif ch.speed_kbps > 2400:
        s += 10
    elif ch.speed_kbps > 800:
        s += 5
    m = re.search(r"x(\d+)", ch.resolution)
    if m:
        h = int(m.group(1))
        s += 10 if h >= 1080 else 7 if h >= 720 else 4 if h >= 480 else 0
    return s


def check_channel(ch: Channel, timeout: float, per_host: int) -> Channel:
    headers = {"User-Agent": ch.user_agent or DEFAULT_UA, "Accept": "*/*"}
    if ch.referrer:
        headers["Referer"] = ch.referrer
    try:
        status, body, final_url, ttfb, total = fetch(
            ch.url, headers, timeout, 256 * 1024, per_host)
        ch.http_status = status
        ch.latency_ms = int(ttfb * 1000)

        if body.startswith(b"#EXTM3U"):
            hls = parse_hls(body.decode("utf-8", "ignore"), final_url)
            if hls["variants"]:
                best = max(hls["variants"], key=lambda v: v["bandwidth"])
                ch.bandwidth = best["bandwidth"]
                ch.resolution = best["resolution"]
                status, body, final_url, ttfb2, total2 = fetch(
                    best["url"], headers, timeout, 256 * 1024, per_host)
                ch.latency_ms += int(ttfb2 * 1000)
                if not body.startswith(b"#EXTM3U"):
                    ch.status, ch.detail = "invalid", "variant is not a playlist"
                    return ch
                hls = parse_hls(body.decode("utf-8", "ignore"), final_url)
            if not hls["segments"]:
                ch.status, ch.detail = "invalid", "playlist has no segments"
                return ch
            seg_headers = dict(headers, Range="bytes=0-131071")
            t0 = time.monotonic()
            status, seg, _, seg_ttfb, seg_total = fetch(
                hls["segments"][0], seg_headers, timeout, 128 * 1024, per_host)
            if status not in (200, 206) or len(seg) < 1024 or not looks_like_stream(seg):
                # Some servers ignore Range / serve fMP4 init first; accept a
                # decent-sized binary body as connectivity proof.
                if len(seg) < 8192 or seg.lstrip()[:1] == b"<":
                    ch.status, ch.detail = "invalid", f"segment check failed ({len(seg)}B)"
                    return ch
            if seg_total > 0:
                ch.speed_kbps = int(len(seg) * 8 / seg_total / 1000)
            ch.latency_ms += int(seg_ttfb * 1000)
        else:
            if not looks_like_stream(body):
                ch.status, ch.detail = "invalid", "response is not a media stream"
                return ch
            if total > 0:
                ch.speed_kbps = int(len(body) * 8 / total / 1000)

        ch.status = "online"
        ch.score = score_channel(ch)
    except urllib.error.HTTPError as e:
        ch.http_status = e.code
        ch.status = "blocked" if e.code in (401, 403, 451) else "http_error"
        ch.detail = f"HTTP {e.code}"
    except (TimeoutError, urllib.error.URLError) as e:
        reason = str(getattr(e, "reason", e))
        ch.status = "timeout" if "timed out" in reason.lower() else "error"
        ch.detail = reason[:120]
    except Exception as e:  # ssl errors, resets, bad URLs...
        ch.status = "error"
        ch.detail = f"{type(e).__name__}: {e}"[:120]
    return ch


# ---------------------------------------------------------------- output

def extinf(ch: Channel, group: str | None = None) -> str:
    attrs = []
    if ch.tvg_id:
        attrs.append(f'tvg-id="{ch.tvg_id}"')
    if ch.logo:
        attrs.append(f'tvg-logo="{ch.logo}"')
    shown_group = ch.group if group is None else group
    if shown_group:
        attrs.append(f'group-title="{shown_group}"')
    lines = [f"#EXTINF:-1 {' '.join(attrs)},{ch.name}"]
    if ch.user_agent:
        lines.append(f"#EXTVLCOPT:http-user-agent={ch.user_agent}")
    if ch.referrer:
        lines.append(f"#EXTVLCOPT:http-referrer={ch.referrer}")
    lines.append(ch.url)
    return "\n".join(lines)


def write_m3u(path: Path, channels: list[Channel], epg_url: str = "",
              group_of=None) -> None:
    header = f'#EXTM3U url-tvg="{epg_url}"' if epg_url else "#EXTM3U"
    body = "\n".join(extinf(c, group_of(c) if group_of else None) for c in channels)
    path.write_text(header + "\n" + body + "\n", encoding="utf-8")


def best_per_channel(channels: list[Channel]) -> list[Channel]:
    best: dict[str, Channel] = {}
    for ch in channels:
        old = best.get(ch.key)
        if old is None or (ch.score, ch.bandwidth) > (old.score, old.bandwidth):
            best[ch.key] = ch
    return sorted(best.values(), key=lambda c: (c.group.lower(), c.name.lower()))


# ------------------------------------------------- country / category split

# Some sources (Free-TV) put a country name in group-title instead of a
# category and carry no tvg-id country suffix; map the ones seen in practice.
GROUP_COUNTRY = {
    "italy": "it", "vod italy": "it", "hungary": "hu", "india": "in",
    "slovakia": "sk", "japan": "jp", "canada": "ca", "czech republic": "cz",
    "russia": "ru", "somalia": "so",
}


def country_code(ch: Channel) -> str:
    """ISO-ish country from the tvg-id suffix (e.g. NewsOne.us@SD -> us)."""
    m = re.search(r"\.([A-Za-z]{2})(?:@|$)", ch.tvg_id)
    if m:
        return m.group(1).lower()
    group = ch.group.strip().lower()
    if group in GROUP_COUNTRY:
        return GROUP_COUNTRY[group]
    if "japan" in group:
        return "jp"
    return "unknown"


GROUP_SLUG = {"央视": "general", "卫视": "general", "地方": "general"}


def categories(ch: Channel) -> list[str]:
    """Category slugs from group-title ('Animation;Kids' -> two slugs)."""
    group = ch.group.strip()
    if group in GROUP_SLUG:
        return [GROUP_SLUG[group]]
    if not group:
        return ["undefined"]
    if group.lower() in GROUP_COUNTRY:
        return ["vod"] if group.lower().startswith("vod") else ["general"]
    slugs = []
    for part in group.split(";"):
        slug = re.sub(r"[^a-z0-9]+", "-", part.strip().lower()).strip("-")
        if slug and slug not in slugs:
            slugs.append(slug)
    return slugs or ["undefined"]


def build_china(channels: list[Channel], best: list[Channel]) -> list[Channel]:
    """China playlist: verified CN channels from the best list plus curated
    official streams kept unverified (geo-restricted to mainland China, so
    this checker running abroad cannot confirm them)."""
    picked: dict[str, Channel] = {}
    for ch in best:
        if country_code(ch) == "cn":
            picked[ch.url] = ch
    for ch in channels:
        if ch.keep_unverified and ch.url not in picked:
            picked[ch.url] = ch
    order = {"央视": 0, "卫视": 1, "地方": 2}
    return sorted(picked.values(),
                  key=lambda c: (order.get(c.group, 3), c.group.lower(),
                                 c.name.lower()))


def write_split_outputs(out: Path, best: list[Channel], epg_url: str) -> dict:
    """by-country/<cc>.m3u grouped by category inside the playlist, plus
    by-category/<slug>.m3u grouped by country. A channel with several
    categories appears in each of its category files."""
    by_country: dict[str, list[Channel]] = defaultdict(list)
    by_category: dict[str, list[Channel]] = defaultdict(list)
    for ch in best:
        by_country[country_code(ch)].append(ch)
        for slug in categories(ch):
            by_category[slug].append(ch)

    for name in ("by-country", "by-category"):
        shutil.rmtree(out / name, ignore_errors=True)
        (out / name).mkdir(parents=True)

    country_index = []
    for cc in sorted(by_country):
        chans = sorted(by_country[cc],
                       key=lambda c: (categories(c)[0], c.name.lower()))
        write_m3u(out / "by-country" / f"{cc}.m3u", chans, epg_url,
                  group_of=lambda c: categories(c)[0].replace("-", " ").title())
        cat_counts = Counter(slug for c in chans for slug in categories(c))
        country_index.append({
            "code": cc, "count": len(chans),
            "path": f"by-country/{cc}.m3u",
            "categories": dict(sorted(cat_counts.items())),
        })

    category_index = []
    for slug in sorted(by_category):
        chans = sorted(by_category[slug],
                       key=lambda c: (country_code(c), c.name.lower()))
        write_m3u(out / "by-category" / f"{slug}.m3u", chans, epg_url,
                  group_of=lambda c: country_code(c).upper())
        category_index.append({
            "slug": slug, "count": len(chans),
            "path": f"by-category/{slug}.m3u",
        })

    index = {"countries": country_index, "categories": category_index}
    (out / "index.json").write_text(
        json.dumps(index, ensure_ascii=False, indent=1), encoding="utf-8")
    return {"countries": len(country_index), "categories": len(category_index)}


def write_index(path: Path, summary: dict) -> None:
    rows = "".join(
        f"<tr><td>{k}</td><td>{v}</td></tr>" for k, v in summary["by_status"].items())
    path.write_text(f"""<!doctype html><html lang="zh"><head><meta charset="utf-8">
<title>Global IPTV Checker</title></head><body>
<h1>Global IPTV Checker</h1>
<p>Last check: {summary['checked_at']} · Sources: {', '.join(summary['sources'])}</p>
<p>Total {summary['total']} · Online {summary['online']} · Best list {summary['best']}</p>
<table>{rows}</table>
<ul><li><a href="best.m3u">best.m3u</a> (one stream per channel)</li>
<li><a href="online.m3u">online.m3u</a> (all working streams)</li>
<li><a href="report.json">report.json</a></li>
<li><a href="index.json">index.json</a> (country/category split index)</li></ul>
<p>Split playlists: by-country/&lt;cc&gt;.m3u (grouped by category),
by-category/&lt;slug&gt;.m3u (grouped by country).</p>
</body></html>
""", encoding="utf-8")


# ---------------------------------------------------------------- main

def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--config", default="sources.json")
    ap.add_argument("--output-dir", default="output")
    ap.add_argument("--concurrency", type=int, default=48)
    ap.add_argument("--per-host", type=int, default=3,
                    help="max simultaneous requests to one host (politeness)")
    ap.add_argument("--timeout", type=float, default=8.0)
    ap.add_argument("--limit", type=int, default=0, help="only check first N (testing)")
    args = ap.parse_args()

    config = json.loads(Path(args.config).read_text(encoding="utf-8"))
    all_channels: list[Channel] = []
    for src in config["sources"]:
        if src.get("file"):
            print(f"reading {src['name']}: {src['file']}", flush=True)
            text = Path(src["file"]).read_text(encoding="utf-8")
        else:
            print(f"fetching {src['name']}: {src['url']}", flush=True)
            req = urllib.request.Request(src["url"],
                                         headers={"User-Agent": DEFAULT_UA})
            with urllib.request.urlopen(req, timeout=60) as resp:
                text = resp.read().decode("utf-8", "ignore")
        got = parse_m3u(text, src["name"])
        if src.get("keep_unverified"):
            for ch in got:
                ch.keep_unverified = True
        print(f"  {len(got)} channels", flush=True)
        all_channels.extend(got)

    channels = dedupe(all_channels)
    if args.limit:
        channels = channels[:args.limit]
    print(f"checking {len(channels)} unique streams "
          f"(concurrency={args.concurrency}, per-host={args.per_host})", flush=True)

    done = 0
    with ThreadPoolExecutor(max_workers=args.concurrency) as pool:
        futures = [pool.submit(check_channel, ch, args.timeout, args.per_host)
                   for ch in channels]
        for fut in as_completed(futures):
            fut.result()
            done += 1
            if done % 1000 == 0:
                print(f"  {done}/{len(channels)}", flush=True)

    online = sorted((c for c in channels if c.status == "online"),
                    key=lambda c: (c.group.lower(), c.name.lower(), -c.score))
    best = best_per_channel(online)
    by_status = Counter(c.status for c in channels)
    summary = {
        "checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "sources": [s["name"] for s in config["sources"]],
        "total": len(channels),
        "online": len(online),
        "best": len(best),
        "by_status": dict(by_status),
        "by_source_online": dict(Counter(c.source for c in online)),
    }
    out = Path(args.output_dir)
    out.mkdir(parents=True, exist_ok=True)
    epg_url = config.get("epg_url", "")
    write_m3u(out / "online.m3u", online, epg_url)
    write_m3u(out / "best.m3u", best, epg_url)
    china = build_china(channels, best)
    write_m3u(out / "china.m3u", china, config.get("china_epg_url", ""))
    summary["china"] = len(china)
    summary["china_official_kept"] = sum(
        1 for c in china if c.keep_unverified and c.status != "online")
    summary.update(write_split_outputs(out, best, epg_url))
    # Summary only: per-channel latency/score change every run, so committing
    # all ~13k channel records twice a day bloats git history fast. The
    # working streams themselves are already in online.m3u / best.m3u.
    report = {"summary": summary}
    (out / "report.json").write_text(
        json.dumps(report, ensure_ascii=False), encoding="utf-8")
    write_index(out / "index.html", summary)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
