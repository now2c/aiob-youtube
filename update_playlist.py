#!/usr/bin/env python3
"""Update index.html episodes from the YouTube playlist (v2, three-source merge).

Sources, in priority order per video field:

1. Innertube browse API (youtubei/v1/browse, browseId: VL<playlist_id>) -> FULL
   playlist: videoId, real duration.
   NOTE (2026-12-30): YouTube now serves playlist items as `lockupViewModel`
   (the old `playlistVideoRenderer` is gone); both schemas are parsed.
2. oEmbed (youtube.com/oembed) -> the CURRENT watch-page title, authoritative
   over Innertube lockup metadata (observed 2026-12-30: lockup title diverged
   from the live watch-page title for EP36).
3. Playlist RSS feed -> precise publish date and view count (latest 15 only).
4. Existing `episodes` array in index.html -> absolute-date fallback for older
   videos that RSS no longer covers.

Merge policy:
- The final list is what the playlist currently yields (Innertube + RSS);
  videos that disappeared from the playlist (deleted/privated) are dropped.
- Title priority: oEmbed (watch page) > Innertube > RSS > existing
  (the uploader renames episodes often).
- Durations come from Innertube; "--:--" placeholders become real runtimes.
- Dates: RSS > existing array > approximate from Innertube relative date.
- Views: RSS > existing array > Innertube view text.
- `ep` is a sequential counter (oldest = 1); the hero "集數" stat is refreshed.
- Safety: refuses to write when the fetched list is suspiciously smaller than
  the existing array (protects against a partial/failed fetch wiping the page).

This is a local maintenance script; it is NOT deployed (the site is static and
only serves index.html).
"""

import json
import re
import sys
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone

PLAYLIST_ID = "PLQAcFocMCkSan2LR8WPs-BhUGdQEk0dfi"
RSS_URL = f"https://www.youtube.com/feeds/videos.xml?playlist_id={PLAYLIST_ID}"
INNERTUBE_URL = "https://www.youtube.com/youtubei/v1/browse"
HTML_FILE = "index.html"
MIN_KEEP_RATIO = 0.8  # abort if fetched < 80% of the existing array


# ---------------------------------------------------------------- fetchers

def fetch_rss():
    """Fetch the YouTube playlist RSS feed (returns [] on failure)."""
    req = urllib.request.Request(RSS_URL, headers={"User-Agent": "Mozilla/5.0"})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            xml_content = resp.read().decode("utf-8")
    except Exception as e:  # noqa: BLE001 - degraded source is acceptable
        print(f"WARN: RSS fetch failed ({e}); continuing with other sources")
        return []

    ns = {
        "atom": "http://www.w3.org/2005/Atom",
        "media": "http://search.yahoo.com/mrss/",
        "yt": "http://www.youtube.com/xml/schemas/2015",
    }
    root = ET.fromstring(xml_content)
    episodes = []
    for entry in root.findall("atom:entry", ns):
        video_id = entry.find("yt:videoId", ns).text
        title = entry.find("atom:title", ns).text
        published = entry.find("atom:published", ns).text
        stats = entry.find("media:group/media:community/media:statistics", ns)
        views = stats.get("views", "0") if stats is not None else "0"
        date_obj = datetime.fromisoformat(published.replace("Z", "+00:00"))
        episodes.append(
            {
                "vid": video_id,
                "title": title,
                "date": date_obj.strftime("%Y.%m.%d"),
                "views": views,
            }
        )
    return episodes


def _walk(o):
    """Yield every dict in a nested JSON structure."""
    if isinstance(o, dict):
        yield o
        for v in o.values():
            yield from _walk(v)
    elif isinstance(o, list):
        for x in o:
            yield from _walk(x)


def _innertube_post(payload):
    body = {
        "context": {"client": {"clientName": "WEB", "clientVersion": "2.20240101.00.00"}},
        **payload,
    }
    req = urllib.request.Request(
        INNERTUBE_URL,
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json", "User-Agent": "Mozilla/5.0"},
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.load(resp)


def _parse_lockup(lv):
    """Parse the current (2026-12) lockupViewModel playlist item schema."""
    vid = lv.get("contentId")
    if not vid:
        return None
    out = {"vid": vid, "title": None, "dur": None, "views_text": None, "rel_text": None}

    md = lv.get("metadata", {}).get("lockupMetadataViewModel", {})
    title = md.get("title", {}).get("content")
    if title:
        out["title"] = title

    # duration badge: thumbnailBottomOverlayViewModel -> thumbnailBadgeViewModel.text
    for d in _walk(lv.get("contentImage", {})):
        for badge in d.get("badges", []):
            t = badge.get("thumbnailBadgeViewModel", {}).get("text")
            if t and re.fullmatch(r"\d{1,2}:\d{2}(:\d{2})?", t):
                out["dur"] = t

    # metadata rows: channel / views / relative date texts
    for row in md.get("metadata", {}).get("contentMetadataViewModel", {}).get("metadataRows", []):
        for part in row.get("metadataParts", []):
            t = part.get("text", {}).get("content")
            if not t:
                continue
            m = re.search(r"([\d,]+)\s*(?:次觀看|views?)", t)
            if m:
                out["views_text"] = m.group(1).replace(",", "")
            m = re.search(r"(\d+)\s+(second|minute|hour|day|week|month|year)s?\s+ago", t)
            if m:
                out["rel_text"] = t
    return out


def _parse_playlist_video(pv):
    """Parse the legacy playlistVideoRenderer schema (kept for resilience)."""
    vid = pv.get("videoId")
    if not vid:
        return None
    runs = pv.get("title", {}).get("runs") or [{}]
    return {
        "vid": vid,
        "title": runs[0].get("text"),
        "dur": (pv.get("lengthText") or {}).get("simpleText"),
        "views_text": None,
        "rel_text": None,
    }


def fetch_oembed(vid):
    """Current watch-page title via oEmbed (None on failure)."""
    url = f"https://www.youtube.com/oembed?url=https://www.youtube.com/watch?v={vid}&format=json"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=15) as resp:
            return json.load(resp).get("title")
    except Exception:  # noqa: BLE001 - fallback chain covers failures
        return None


def fetch_innertube():
    """Fetch the FULL playlist via the Innertube browse API (with pagination)."""
    items, token, pages = [], None, 0
    while pages < 20:
        payload = {"browseId": f"VL{PLAYLIST_ID}"}
        if token:
            payload["continuation"] = token
        try:
            r = _innertube_post(payload)
        except Exception as e:  # noqa: BLE001
            print(f"WARN: Innertube fetch failed on page {pages + 1} ({e})")
            break
        page = []
        for d in _walk(r):
            if "lockupViewModel" in d:
                parsed = _parse_lockup(d["lockupViewModel"])
                if parsed:
                    page.append(parsed)
            elif "playlistVideoRenderer" in d:
                parsed = _parse_playlist_video(d["playlistVideoRenderer"])
                if parsed:
                    page.append(parsed)
        items.extend(page)
        token = None
        for d in _walk(r):
            cmd = d.get("continuationCommand")
            if isinstance(cmd, dict) and cmd.get("token"):
                token = cmd["token"]
                break
        pages += 1
        if not token or not page:
            break

    seen, out = set(), []
    for it in items:  # de-dup across pages
        if it["vid"] not in seen:
            seen.add(it["vid"])
            out.append(it)
    return out


# ---------------------------------------------------------------- merge

def load_existing():
    with open(HTML_FILE, "r", encoding="utf-8") as f:
        content = f.read()
    m = re.search(r"const episodes = (\[[\s\S]*?\]);", content)
    if not m:
        print("ERROR: episodes array not found in index.html", file=sys.stderr)
        sys.exit(1)
    return content, json.loads(m.group(1))


def approx_date(rel_text):
    """'3 weeks ago' -> approximate YYYY.MM.DD (last-resort fallback)."""
    if not rel_text:
        return None
    m = re.search(r"(\d+)\s+(second|minute|hour|day|week|month|year)s?\s+ago", rel_text)
    if not m:
        return None
    n, unit = int(m.group(1)), m.group(2)
    delta = {
        "second": timedelta(seconds=n),
        "minute": timedelta(minutes=n),
        "hour": timedelta(hours=n),
        "day": timedelta(days=n),
        "week": timedelta(weeks=n),
        "month": timedelta(days=30 * n),
        "year": timedelta(days=365 * n),
    }[unit]
    return (datetime.now(timezone.utc) - delta).strftime("%Y.%m.%d")


def merge(existing, rss, innertube):
    existing_by_vid = {e["vid"]: e for e in existing}
    rss_by_vid = {e["vid"]: e for e in rss}
    it_by_vid = {e["vid"]: e for e in innertube}

    fetched_vids = list(dict.fromkeys([e["vid"] for e in innertube] + [e["vid"] for e in rss]))

    if existing and len(fetched_vids) < MIN_KEEP_RATIO * len(existing):
        print(
            f"ERROR: fetched only {len(fetched_vids)} videos vs {len(existing)} existing "
            f"(< {int(MIN_KEEP_RATIO * 100)}%); refusing to overwrite. "
            "Re-run later or investigate the sources.",
            file=sys.stderr,
        )
        sys.exit(1)

    merged = []
    dropped = [e["vid"] for e in existing if e["vid"] not in fetched_vids]
    renamed, date_notes = [], []

    for vid in fetched_vids:
        ex, rs, it = existing_by_vid.get(vid), rss_by_vid.get(vid), it_by_vid.get(vid)
        oe = fetch_oembed(vid)
        title = oe or (it or {}).get("title") or (rs or {}).get("title") or (ex or {}).get("title") or ""
        if ex and ex.get("title") != title:
            renamed.append((vid, ex.get("title"), title))
        dur = (it or {}).get("dur") or (ex or {}).get("dur") or "--:--"
        date = (rs or {}).get("date") or (ex or {}).get("date") or approx_date((it or {}).get("rel_text"))
        if date is None:
            date = ""
            date_notes.append(vid)
        views = (rs or {}).get("views") or (ex or {}).get("views") or (it or {}).get("views_text") or "0"
        merged.append(
            {"vid": vid, "title": title, "dur": dur, "date": date, "views": str(views), "_new": ex is None}
        )

    # newest first (stable: keeps existing relative order on date ties)
    merged.sort(key=lambda e: e.get("date") or "", reverse=True)
    added = [e["vid"] for e in merged if e["_new"]]

    out = []
    for i, e in enumerate(merged):
        out.append(
            {
                "vid": e["vid"],
                "title": e["title"],
                "dur": e["dur"],
                "date": e["date"],
                "views": e["views"],
                "ep": len(merged) - i,  # sequential counter, oldest = 1
            }
        )
    return out, added, dropped, renamed, date_notes


def write_html(content, episodes):
    episodes_js = json.dumps(episodes, ensure_ascii=False, indent=2)
    content = re.sub(r"const episodes = \[[\s\S]*?\];", f"const episodes = {episodes_js};", content, count=1)
    content, n = re.subn(
        r'(<span class="stat-num">)\d+(</span><span class="stat-label">集數</span>)',
        rf"\g<1>{len(episodes)}\g<2>",
        content,
        count=1,
    )
    if n != 1:
        print("WARN: hero 集數 stat not updated (pattern not found)")
    with open(HTML_FILE, "w", encoding="utf-8") as f:
        f.write(content)


def main():
    print("Fetching Innertube playlist (full list)...")
    innertube = fetch_innertube()
    print(f"  Innertube: {len(innertube)} videos")

    print("Fetching RSS feed (latest 15)...")
    rss = fetch_rss()
    print(f"  RSS: {len(rss)} videos")

    if not innertube and not rss:
        print("ERROR: both sources empty; nothing to update", file=sys.stderr)
        sys.exit(1)

    print("Loading existing episodes array...")
    content, existing = load_existing()
    print(f"  existing: {len(existing)} videos")

    print("Merging sources...")
    merged, added, dropped, renamed, date_notes = merge(existing, rss, innertube)

    write_html(content, merged)
    print(f"Successfully updated index.html -> {len(merged)} episodes")
    if added:
        print(f"  added: {added}")
    if dropped:
        print(f"  dropped (gone from playlist): {dropped}")
    for vid, old, new in renamed:
        print(f"  renamed {vid}: {old!r} -> {new!r}")
    if date_notes:
        print(f"  WARN no date for: {date_notes}")


if __name__ == "__main__":
    main()
