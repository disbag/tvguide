#!/usr/bin/env python3
"""Build a deduplicated M3U and a filtered XMLTV guide."""
import argparse
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, asdict, field
from datetime import datetime, timezone
import gzip
import json
from pathlib import Path
import re
import shutil
import subprocess
from urllib.parse import urlsplit
from urllib.request import urlopen
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parent
CONFIG = json.loads((ROOT / "sources.json").read_text())
ATTR = re.compile(r'([\w-]+)="([^"]*)"')
OPTION = re.compile(r'^#EXTVLCOPT:(http-referrer|http-user-agent)=(.*)$')
QUALITY = r'(?:[248]k|uhd|fhd|hd|sd|\d{3,4}p)'
SUFFIX = re.compile(rf'\s*(?:\((?:\d+|{QUALITY})\)|\s+{QUALITY})$', re.I)


@dataclass(frozen=True)
class Stream:
    url: str
    source: str
    options: tuple = ()


@dataclass
class Channel:
    id: str
    name: str
    group: str
    logo: str
    streams: list = field(default_factory=list)


def normalize(name):
    name = name.casefold().replace("ё", "е")
    while (shorter := SUFFIX.sub("", name)) != name:
        name = shorter
    return re.sub(r"[^\w+-]", "", name)


ALIASES = {
    normalize(alias): normalize(name)
    for name, aliases in CONFIG["aliases"].items() for alias in aliases
}


def key(name):
    normalized = normalize(name)
    return ALIASES.get(normalized, normalized)


def valid_url(url):
    try:
        parts = urlsplit(url)
        return parts.scheme in ("http", "https") and bool(parts.hostname) and not parts.username
    except ValueError:
        return False


def parse_m3u(text, source):
    pending = None
    options = []
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("#EXTINF:"):
            divider = re.search(r',(?=(?:[^"]*"[^"]*")*[^"]*$)', line)
            pending = (dict(ATTR.findall(line[:divider.start()])), line[divider.end():].strip()) if divider else None
            options = [(name, value) for name, value in pending[0].items()
                       if name in ("http-referrer", "http-user-agent")] if pending else []
        elif pending and line.startswith("#EXTGRP:"):
            pending[0].setdefault("group-title", line.partition(":")[2])
        elif pending and (option := OPTION.match(line)):
            options.append(option.groups())
        elif pending and line and not line.startswith("#"):
            attrs, name = pending
            group = attrs.get("group-title", "")
            if valid_url(line) and name and group != "Поддержка":
                yield attrs, name, group, Stream(line, source, tuple(options))
            pending = None


def catalog(source_rows):
    channels = {}
    primary_ids = {}
    names = defaultdict(set)
    ambiguous = 0
    for attrs, name, group, stream in source_rows:
        raw_id = attrs.get("tvg-id", "")
        name_key = key(name)
        matches = names[name_key]
        channel_id = primary_ids.get(raw_id)
        if channel_id is None and len(matches) > 1:
            ambiguous += 1
            continue
        if channel_id is None and len(matches) == 1:
            possible = next(iter(matches))
            # Distinct primary IDs can refer to different broadcasts with the same title.
            if stream.source != "ngrch" or not raw_id or possible not in primary_ids.values():
                channel_id = possible
        if channel_id is None:
            channel_id = raw_id if stream.source == "ngrch" and raw_id else f"name-{name_key}"
        channel = channels.setdefault(channel_id, Channel(channel_id, name, group, attrs.get("tvg-logo", "")))
        if stream.source == "ngrch" and raw_id:
            primary_ids[raw_id] = channel_id
        names[name_key].add(channel_id)
        if not any((old.url, old.options) == (stream.url, stream.options) for old in channel.streams):
            channel.streams.append(stream)
    return channels, ambiguous


def read_source(url, local, limit):
    if local is not None:
        return local.read_bytes()
    with urlopen(url, timeout=30) as response:
        data = response.read(limit + 1)
    if len(data) > limit:
        raise ValueError(f"Файл превышает лимит {limit} байт")
    return data


def rutube_streams(video_id, cache=None):
    url = f"https://rutube.ru/api/play/options/{video_id}/?format=json"
    data = json.loads(read_source(url, cache, 2 << 20))
    if data.get("stream_type") != "broadcast" or not data.get("has_video"):
        return
    for entry in data.get("live_streams", {}).get("hls", []):
        stream = entry.get("url", "")
        if (entry.get("is_video") and entry.get("is_audio")
                and not entry.get("is_dvr") and entry.get("GeoIP_TZ") == "+3"
                and valid_url(stream) and urlsplit(stream).hostname == "bl.rutube.ru"):
            yield Stream(stream, "rutube")


def filtered_guide(data, channels, now):
    """Keep schedule from now onward and index only the IDs in the pilot."""
    import io
    selected = {channel.id for channel in channels}
    source = io.BytesIO(data)
    if data.startswith(b"\x1f\x8b"):
        source = gzip.GzipFile(fileobj=source)
    tree = ET.Element("tv")
    info = {}
    programmes = defaultdict(list)
    events = ET.iterparse(source, events=("start", "end"))
    _, root = next(events)
    depth = 1
    for event, elem in events:
        if event == "start":
            depth += 1
        else:
            depth -= 1
            if depth != 1:
                continue
            root.remove(elem)
            if elem.tag == "channel" and elem.get("id") in selected:
                info[elem.get("id")] = elem
            if elem.tag != "programme" or elem.get("channel") not in selected:
                continue
            stop = elem.get("stop", "")
            try:
                stop_time = datetime.strptime(stop, "%Y%m%d%H%M%S %z")
            except ValueError:
                continue
            if stop_time > now:
                programmes[elem.get("channel")].append(elem)
    for channel in channels:
        if programmes[channel.id]:
            node = info.get(channel.id)
            if node is None:
                node = ET.Element("channel", id=channel.id)
                ET.SubElement(node, "display-name").text = channel.name
            tree.append(node)
    for channel in channels:
        tree.extend(programmes[channel.id])
    return tree, {cid for cid, items in programmes.items() if items}


def probe(stream, ffmpeg):
    host = urlsplit(stream.url).hostname
    if host in CONFIG.get("blocked_hosts", []) or stream.url in CONFIG.get("blocked_streams", []):
        return None
    options = dict(stream.options)
    command = [ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "info",
               "-progress", "pipe:1", "-protocol_whitelist", "http,https,tcp,tls,crypto",
               "-rw_timeout", "6500000"]
    if options.get("http-user-agent"):
        command.extend(["-user_agent", options["http-user-agent"]])
    if options.get("http-referrer"):
        command.extend(["-referer", options["http-referrer"]])
    # Let FFmpeg decode the highest-resolution variant of an adaptive playlist.
    command += ["-i", stream.url, "-sn", "-dn", "-t", "2", "-f", "null", "-"]
    try:
        result = subprocess.run(command, capture_output=True, text=True, errors="replace", timeout=22)
    except subprocess.TimeoutExpired:
        return None
    frames = re.findall(r"^frame=(\d+)", result.stdout, re.M)
    inputs, _, output = result.stderr.partition("Stream mapping:")
    mapped = re.findall(r"Stream #0:(\d+) -> #0:\d+", output)
    if not mapped or not re.search(r"Stream #0:\d+.*?: Audio:", output):
        return None
    video = re.search(
        rf"Stream #0:(?:{'|'.join(mapped)})\b" r"[^\n]*?Video: (\w+)[^\n]*?\b(\d{3,4})x(\d{3,4})\b",
        inputs,
    )
    if result.returncode or not frames or int(frames[-1]) < 8 or not video:
        return None
    codec, width, height = video.groups()
    return int(height), int(width), codec


def rank(quality):
    height, width, codec = quality
    return (codec == "h264" and height <= 1080, min(height, 1080), min(width, 1920))


def playlist(rows, guide_url, with_guide):
    def safe(text):
        return " ".join(text.replace('"', "'").split())

    lines = [f'#EXTM3U url-tvg="{safe(guide_url)}"']
    for channel, stream in rows:
        group = channel.group if channel.id in with_guide else "Без телегида"
        lines.append(
            f'#EXTINF:-1 tvg-id="{safe(channel.id)}" tvg-logo="{safe(channel.logo)}" '
            f'group-title="{safe(group)}",{safe(channel.name)}'
        )
        lines.extend(f"#EXTVLCOPT:{name}={value}" for name, value in stream.options)
        lines.append(stream.url)
    return "\n".join(lines) + "\n"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=ROOT / "out")
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--cache", type=Path, help="Local snapshots named <source>.m3u and guide.gz")
    parser.add_argument("--ffmpeg", default="ffmpeg")
    parser.add_argument("--workers", type=int, default=6)
    parser.add_argument("--previous-report", type=Path)
    parser.add_argument("--catalog-only", action="store_true")
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now(timezone.utc)
    rows = []
    source_counts = {}
    failures = {}
    for source, url in CONFIG["sources"].items():
        try:
            blob = read_source(url, args.cache / f"{source}.m3u" if args.cache else None, 12 << 20)
            data = list(parse_m3u(blob.decode("utf-8-sig"), source))
            if not data:
                raise ValueError("Пустой каталог")
            source_counts[source] = len(data)
            rows.extend(data)
        except (OSError, ValueError) as error:
            failures[source] = str(error)
    channels, ambiguous = catalog(rows)
    pilot_ids = CONFIG["pilot_ids"]
    if any(cid not in channels for cid in pilot_ids):
        raise SystemExit(f"Отсутствуют каналы пилота: {sorted(set(pilot_ids) - channels.keys())}. {failures}")
    pilot = [channels[cid] for cid in pilot_ids]
    for cid, urls in CONFIG.get("extra_streams", {}).items():
        for url in urls:
            if valid_url(url) and not any(stream.url == url for stream in channels[cid].streams):
                channels[cid].streams.append(Stream(url, "verified-extra"))
    for cid, video_id in CONFIG.get("rutube_broadcasts", {}).items():
        local = args.cache / f"rutube-{cid}.json" if args.cache else None
        if local is not None and not local.exists():
            continue
        try:
            for stream in rutube_streams(video_id, local):
                if stream not in channels[cid].streams:
                    channels[cid].streams.append(stream)
        except (OSError, ValueError) as error:
            failures[f"rutube-{cid}"] = str(error)
    (args.out / "catalog.json").write_text(json.dumps({
        "sources": source_counts, "errors": failures, "ambiguous": ambiguous,
        "channels": [asdict(channel) for channel in channels.values()]
    }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"Каталог: {len(channels)} каналов, {sum(len(c.streams) for c in channels.values())} кандидатов", flush=True)
    if args.catalog_only:
        return
    if not shutil.which(args.ffmpeg):
        raise SystemExit("Для проверки потоков нужен FFmpeg")
    raw_guide = read_source(CONFIG["guide"], args.cache / "guide.gz" if args.cache else None, 48 << 20)
    guide, with_guide = filtered_guide(raw_guide, pilot, timestamp)
    if not with_guide:
        raise SystemExit("Источник EPG не вернул актуального расписания для пилота")
    previous = {}
    if args.previous_report:
        previous = json.loads(args.previous_report.read_text())["channels"]
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        checks = {
            stream: pool.submit(probe, stream, args.ffmpeg)
            for stream in dict.fromkeys(stream for channel in pilot for stream in channel.streams)
        }
        published = []
        status = {}
        for channel in pilot:
            working = [(stream, checks[stream].result()) for stream in channel.streams]
            working = [(stream, quality) for stream, quality in working if quality]
            old = previous.get(channel.id, {}).get("selected")
            if old and not any(stream.url == old for stream, _ in working):
                retry = next((stream for stream in channel.streams if stream.url == old), None)
                if retry and (quality := probe(retry, args.ffmpeg)):
                    working.append((retry, quality))
            selected = max(
                working,
                key=lambda pair: (pair[0].source == "rutube", rank(pair[1]), pair[0].url == old),
                default=None,
            )
            status[channel.id] = {
                "name": channel.name, "epg": channel.id in with_guide, "working": len(working),
                "candidates": len(channel.streams), "selected": selected[0].url if selected else None,
                "quality": selected[1] if selected else None,
            }
            if selected:
                published.append((channel, selected[0]))
    published.sort(key=lambda pair: pair[0].id not in with_guide)
    report = {"utc": timestamp.isoformat(), "sources": source_counts, "errors": failures, "channels": status}
    (args.out / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    count = len(published)
    old_count = sum(bool(item.get("selected")) for item in previous.values())
    if not count or count < old_count * 0.75:
        raise SystemExit(f"Доступно {count} каналов из {len(pilot)}, раньше {old_count}. Плейлист сохранён.")
    active_ids = {channel.id for channel, _ in published}
    for node in list(guide):
        if node.get("channel", node.get("id")) not in active_ids:
            guide.remove(node)
    guide_url = args.base_url.rstrip("/") + "/guide.xml.gz"
    (args.out / "guide.xml.gz").write_bytes(gzip.compress(ET.tostring(guide, encoding="utf-8", xml_declaration=True), mtime=0))
    (args.out / "tv.m3u").write_text(playlist(published, guide_url, with_guide), encoding="utf-8")
    print(f"Готово: {count} из {len(pilot)} каналов, EPG у {len(active_ids & with_guide)}")


if __name__ == "__main__":
    main()
