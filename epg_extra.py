"""Fill gaps in the published XMLTV using verified channel-to-source mappings."""
import argparse
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import gzip
import json
from pathlib import Path
import re
from urllib.parse import urlsplit
import xml.etree.ElementTree as ET

import build
import full
from resilience import DATA_ERRORS, Unavailable, event, fetch

MAPPINGS = build.ROOT / 'epg-mappings.json'
XMLTV_SOURCES = {'lite': build.CONFIG['guide'], 'one': 'https://epg.one/ru2.xml.gz'}
STAMP = '%Y%m%d%H%M%S %z'


def stream_key(url):
    parts = urlsplit(url)
    return parts.netloc.lower() + parts.path


def antenna_events(html, page):
    for block in re.findall(rb'<script[^>]+type="application/ld\+json"[^>]*>(.*?)</script>', html, re.S):
        doc = json.loads(block)
        if not isinstance(doc, dict):
            continue
        for item in doc.get('@graph', []):
            if item.get('@type') != 'BroadcastEvent' or item.get('publishedOn', {}).get('@id') != page + '#service':
                continue
            try:
                yield (datetime.fromisoformat(item['startDate'].replace('Z', '+00:00')),
                       datetime.fromisoformat(item['endDate'].replace('Z', '+00:00')), item['name'])
            except (KeyError, ValueError, TypeError, AttributeError):
                continue


def fresh_events(events, now):
    valid = set()
    for start, stop, title in events:
        if (start.tzinfo is not None and stop.tzinfo is not None and isinstance(title, str)
                and title.strip() and start < stop and stop > now and start < now + timedelta(days=2)):
            valid.add((start.astimezone(timezone.utc), stop.astimezone(timezone.utc), title.strip()))
    ordered = sorted(valid)
    if any(left[1] > right[0] for left, right in zip(ordered, ordered[1:])):
        return []
    return ordered


def xmltv_events(xml, ids):
    results = defaultdict(list)
    for node in xml.findall('programme'):
        cid = node.get('channel')
        title = node.findtext('title')
        if cid not in ids or not title:
            continue
        try:
            results[cid].append((datetime.strptime(node.get('start', ''), STAMP),
                                 datetime.strptime(node.get('stop', ''), STAMP), title))
        except ValueError:
            continue
    return results


def xmltv(data, channels, now):
    selected = [build.Channel(cid, cid, '', '') for cid in set(channels)]
    guide, _ = build.filtered_guide(data, selected, now)
    return xmltv_events(guide, set(channels))


def antenna(row, now):
    page = 'https://antenna-tv.com/ru/channel/' + row['id']
    try:
        return fresh_events(antenna_events(fetch(row['id'], page + '/programma', 2 << 20), page), now)
    except (Unavailable, ValueError, TypeError, AttributeError):
        return []


def collect(mappings, channels, existing, now, fixtures=None):
    results = {}
    for source, rows in mappings.items():
        applicable = {cid: row for cid, row in rows.items()
                      if cid in channels and cid not in existing and cid not in results
                      and stream_key(channels[cid]['selected']) == row['stream']}
        if not applicable:
            continue
        if source == 'antenna':
            with ThreadPoolExecutor(4) as pool:
                for cid, events in zip(applicable, pool.map(lambda row: antenna(row, now), applicable.values())):
                    if events:
                        results[cid] = (source, events)
            continue
        ids = {row['id'] for row in applicable.values()}
        try:
            data = ((fixtures/f'{source}.gz').read_bytes() if fixtures else
                    fetch(source, XMLTV_SOURCES[source], 60 << 20))
            programmes = xmltv(data, ids, now)
        except (Unavailable, *DATA_ERRORS) as error:
            event(f'Дополнительный XMLTV {source} пропущен ({type(error).__name__}).')
            continue
        for cid, row in applicable.items():
            events = fresh_events(programmes.get(row['id'], []), now)
            if events:
                results[cid] = (source, events)
    return results


def augment(directory, fixtures=None):
    report_path = directory/'report.json'
    playlist_path = directory/'tv.m3u'
    guide_path = directory/'guide.xml.gz'
    report = json.loads(report_path.read_bytes())
    channels = report['channels']
    guide = ET.fromstring(gzip.decompress(guide_path.read_bytes()))
    now = datetime.now(timezone.utc)
    mappings = json.loads(MAPPINGS.read_bytes())
    previous_extras = report.get('epg_sources', {})
    cached = xmltv_events(guide, set(previous_extras))
    for node in list(guide):
        if node.tag == 'programme' and node.get('channel') in previous_extras:
            guide.remove(node)
    primary = {node.get('channel') for node in guide.findall('programme')}
    added = collect(mappings, channels, primary, now, fixtures)
    for cid, source in previous_extras.items():
        mapping = mappings.get(source, {}).get(cid)
        if cid not in channels or cid in primary or cid in added or not mapping:
            continue
        if mapping['stream'] == stream_key(channels[cid]['selected']):
            events = fresh_events(cached.get(cid, []), now)
            if events:
                added[cid] = (source, events)

    nodes = {node.get('id') for node in guide.findall('channel')}
    for cid, (_, events) in added.items():
        if cid not in nodes:
            node = ET.Element('channel', id=cid)
            ET.SubElement(node, 'display-name').text = channels[cid]['name']
            guide.insert(len(nodes), node)
            nodes.add(cid)
        for start, stop, title in events:
            node = ET.SubElement(guide, 'programme', channel=cid, start=start.strftime(STAMP), stop=stop.strftime(STAMP))
            ET.SubElement(node, 'title').text = title

    # Keep M3U entries intact, including any player options.
    header, *blocks = re.split(r'(?m)(?=^#EXTINF:)', playlist_path.read_text(encoding='utf8'))
    entries = list(build.parse_m3u(playlist_path.read_text(encoding='utf8'), 'epg'))
    blocks_by_id = {attrs['tvg-id']: block for (attrs, _, _, _), block in zip(entries, blocks, strict=True)}
    coverage = primary | added.keys()
    ordered = sorted(channels, key=lambda cid: cid not in coverage)
    report['channels'] = {cid: dict(channels[cid], epg=cid in coverage) for cid in ordered}
    report['stats']['epg'] = len(coverage)
    report['epg_sources'] = {cid: source for cid, (source, _) in added.items()}
    if added:
        report['guide_utc'] = now.isoformat()
    playlist_path.write_text(header + ''.join(blocks_by_id[cid] for cid in ordered), encoding='utf8')
    guide_path.write_bytes(gzip.compress(ET.tostring(guide, encoding='utf-8', xml_declaration=True), mtime=0))
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2)+'\n', encoding='utf8')
    full.verify_outputs(directory)
    counts = Counter(report['epg_sources'].values())
    event(f'Телегид для {len(coverage)} каналов. Дополнения — {dict(counts)}.', False)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('directory', type=Path)
    parser.add_argument('--fixtures', type=Path)
    args = parser.parse_args()
    augment(args.directory, args.fixtures)
