#!/usr/bin/env python3
"""Builds the guide file the Roku app reads.

    python build_epg.py --feed feed.json --xmltv guide1.xml.gz https://example/guide.xml --out epg.json

Only channels present in the feed are written, so channels your dead-link script
removes also leave the guide. .github/workflows/guide.yml runs this for you on GitHub.
--iptv-org with --make-channels writes a channel list for the iptv-org grabber.
"""
import argparse, gzip, io, json, re, time, urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from xml.sax.saxutils import escape, quoteattr


def norm(s):
    s = re.sub(r"\(.*?\)|\[.*?\]", "", (s or "").lower())
    s = re.sub(r"\b(fhd|uhd|hd|sd|4k)\b", "", s)
    return re.sub(r"[^a-z0-9]", "", s)


def read(src):
    if re.match(r"https?://", src):
        req = urllib.request.Request(src, headers={"User-Agent": "build-epg"})
        data = urllib.request.urlopen(req, timeout=60).read()
    else:
        with open(src, "rb") as f:
            data = f.read()
    return gzip.decompress(data) if data[:2] == b"\x1f\x8b" else data


def first(o, keys):
    for k in keys:
        if o.get(k):
            return str(o[k])
    return ""


def feed_channels(src):
    text = read(src).decode("utf-8-sig").strip()
    out = []
    if text.startswith("#EXTM3U"):
        for line in text.splitlines():
            if line.startswith("#EXTINF"):
                tid = re.search(r'tvg-id="([^"]*)"', line)
                out.append((line.rsplit(",", 1)[-1].strip(), tid.group(1) if tid else ""))
        return out

    def walk(n):
        if isinstance(n, list):
            for x in n:
                walk(x)
        elif isinstance(n, dict):
            body = n["content"] if isinstance(n.get("content"), dict) else n
            keys = ("url", "streamUrl", "stream_url", "stream", "videoUrl", "video_url", "hls", "m3u8", "link", "src",
                    "videos", "streams", "urls", "sources")
            urls = [v.get("url") for v in body.get("videos", []) if isinstance(v, dict)]
            if "videos" in body and not any(urls):
                return  # blank link: removed by the dead-link script
            if any(body.get(k) for k in keys):
                out.append((first(n, ("title", "name", "channel", "channelName", "tvg-name")),
                            first(n, ("_iptv_channel", "tvgId", "tvg_id", "tvg-id", "epgId", "epg_id", "xmltv_id"))))
            else:
                for v in n.values():
                    walk(v)

    data = json.loads(text)
    if isinstance(data, dict) and isinstance(data.get("shortFormVideos"), list) and "playlists" in data:
        # one channel per primary; it stays listed while it or any backup still has a link
        groups = {}
        for v in data["shortFormVideos"]:
            groups.setdefault(v.get("_alt_of") or v.get("id"), []).append(v)
        for key, items in groups.items():
            if not any(x.get("url") for v in items for x in v.get("content", {}).get("videos", [])):
                continue
            main_item = next((v for v in items if v.get("id") == key), items[0])
            tid = main_item.get("_iptv_channel") or next((v["_iptv_channel"] for v in items if v.get("_iptv_channel")), "")
            out.append((main_item.get("title", ""), tid))
    else:
        walk(data)
    return list({(tid or norm(t)): (t, tid) for t, tid in reversed(out)}.values())[::-1]


def stamp(s):
    m = re.match(r"(\d{14})\s*([+-]\d{4})?", s or "")
    if not m:
        return None
    return int(datetime.strptime(m.group(1) + (m.group(2) or "+0000"), "%Y%m%d%H%M%S%z").timestamp())


def build(channels, sources, hours):
    now = int(time.time())
    by_id, names, shows = {}, {}, {}
    loaded = 0
    for src in sources:
        try:
            data = read(src)
            ET.fromstring(data)  # reject a broken or half-downloaded file as a whole
        except Exception as err:  # one dead guide site must not stop the others
            print(f"Skipped {src}: {err}")
            continue
        loaded += 1
        print(f"Loaded {src}")
        for _, el in ET.iterparse(io.BytesIO(data)):
            if el.tag == "channel":
                cid = el.get("id", "")
                by_id[norm(cid)] = cid
                by_id[norm(cid.split("@")[0])] = cid
                for d in el.findall("display-name"):
                    names.setdefault(norm(d.text), cid)
                el.clear()
            elif el.tag == "programme":
                a, b = stamp(el.get("start")), stamp(el.get("stop"))
                if a and b and b > now - 3600 and a < now + hours * 3600:
                    item = [a, b, el.findtext("title") or "Untitled", (el.findtext("desc") or "")[:220]]
                    shows.setdefault(el.get("channel"), {})[a] = item
                el.clear()
    if not loaded:
        raise SystemExit("None of the guide sources could be loaded")
    result, missing = {}, []
    for title, tid in channels:
        cid = by_id.get(norm(tid)) if tid else None
        cid = cid if cid in shows else None
        plain = re.sub(r"\s+(alt\d*|\(latency\))$", "", title, flags=re.I)
        short = norm(re.sub(r"\.us(@.*)?$", "", tid)) if re.search(r"\.us(@|$)", tid or "") else ""
        for guess in (names.get(norm(plain)), by_id.get(norm(plain)), names.get(short) if short else None):
            if not cid and guess in shows:
                cid = guess
        if cid in shows:
            listing = []
            for start in sorted(shows[cid]):
                p = shows[cid][start]
                if listing and p[0] < listing[-1][1]:
                    continue
                listing.append(p)
            result[tid or norm(title)] = listing
        else:
            missing.append(title)
    return {"generated": now, "channels": result}, missing


def make_channels(channels, repo, out, lang):
    from pathlib import Path
    index = {}
    files = sorted(Path(repo, "sites").glob("*/*.channels.xml"))
    if not files:
        raise SystemExit("No channel lists found. Point --iptv-org at a clone of github.com/iptv-org/epg")
    for f in files:
        for el in ET.parse(f).getroot().iter("channel"):
            rank = 0 if el.get("lang") == lang else 1
            xid = el.get("xmltv_id", "")
            for key in {norm(el.text), norm(xid), norm(xid.split("@")[0])} - {""}:
                if key not in index or rank < index[key][0]:
                    index[key] = (rank, dict(el.attrib), el.text or "")
    rows, missing = [], []
    for title, tid in channels:
        hit = index.get(norm(tid)) or index.get(norm(title))
        if not hit:
            missing.append(title)
            continue
        attrs = hit[1]
        attrs["xmltv_id"] = tid or norm(title)
        text = " ".join(f"{k}={quoteattr(v)}" for k, v in attrs.items())
        rows.append(f"  <channel {text}>{escape(title)}</channel>")
    with open(out, "w", encoding="utf-8") as f:
        f.write('<?xml version="1.0" encoding="UTF-8"?>\n<channels>\n' + "\n".join(rows) + "\n</channels>\n")
    return len(rows), missing


def main():
    p = argparse.ArgumentParser(description="Build the Roku guide file")
    p.add_argument("--feed", required=True, help="your channel JSON or M3U, file or URL")
    p.add_argument("--xmltv", nargs="+", help="XMLTV guide files or URLs (.xml or .xml.gz)")
    p.add_argument("--out", default="epg.json")
    p.add_argument("--hours", type=int, default=18)
    p.add_argument("--iptv-org", help="folder of a cloned iptv-org/epg")
    p.add_argument("--make-channels", help="write a channels.xml for the iptv-org grabber")
    p.add_argument("--lang", default="en")
    a = p.parse_args()
    channels = feed_channels(a.feed)
    if not channels:
        raise SystemExit("No channels found in the feed")
    if a.make_channels:
        if not a.iptv_org:
            raise SystemExit("--make-channels needs --iptv-org")
        n, missing = make_channels(channels, a.iptv_org, a.make_channels, a.lang)
        print(f"Matched {n} of {len(channels)} channels -> {a.make_channels}")
    else:
        if not a.xmltv:
            raise SystemExit("Give --xmltv, or use --make-channels")
        guide, missing = build(channels, a.xmltv, a.hours)
        if not guide["channels"]:
            raise SystemExit("No channel matched the guide data; the old output was left untouched")
        with open(a.out, "w", encoding="utf-8") as f:
            json.dump(guide, f, ensure_ascii=False, separators=(",", ":"))
        print(f"Guide for {len(guide['channels'])} of {len(channels)} channels -> {a.out}")
    if missing:
        with open("unmatched.txt", "w", encoding="utf-8") as f:
            f.write("\n".join(missing))
        print(f"{len(missing)} without a match, listed in unmatched.txt")


if __name__ == "__main__":
    main()
