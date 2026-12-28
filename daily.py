"""One scheduled run. Only a verified directory may be sent to Pages."""
from datetime import datetime, timezone
import gzip
import json
import math
import os
from pathlib import Path
import shutil
import subprocess
import sys
import xml.etree.ElementTree as ET

import build
import full
from resilience import Unavailable, event, fetch

REQUIRED = {'pervy', 'match-tv', 'sts', 'rentv'}
SNAPSHOT = build.ROOT / 'snapshot'


def report(data):
    doc = json.loads(data)
    if not isinstance(doc, dict) or not isinstance(doc.get('stats'), dict):
        raise ValueError('report')
    channels = doc.get('channels')
    if not isinstance(channels, dict) or not REQUIRED <= channels.keys():
        raise ValueError('channels')
    for item in channels.values():
        if not isinstance(item, dict) or not all(isinstance(item.get(k), str)
                                               for k in ('selected', 'name', 'group')):
            raise ValueError('channel')
        if not isinstance(item.get('reserves'), list) or not all(
                isinstance(r, dict) and isinstance(r.get('url'), str) for r in item['reserves']):
            raise ValueError('reserves')
    return doc


def issues(candidate, previous, snapshot):
    problems = []
    missing = REQUIRED - candidate.keys()
    if missing:
        problems.append('Нет обязательных каналов — ' + ', '.join(sorted(missing)))
    minimum = math.ceil(.75 * max(len(previous), len(snapshot)))
    if len(candidate) < minimum:
        problems.append(f'Каналов {len(candidate)}, минимум {minimum}')
    retained = len(previous.keys() & candidate.keys())
    if retained < .75 * len(previous):
        problems.append(f'Осталось {retained} из {len(previous)} прежних каналов')
    coverage = lambda rows: sum(bool(row.get('epg')) for row in rows.values())
    if coverage(candidate) < .75 * max(coverage(previous), coverage(snapshot)):
        problems.append(f'Слишком мало каналов с EPG — {coverage(candidate)}')
    return problems


def old_channels(data, previous):
    entries = list(build.parse_m3u(data.decode('utf-8-sig'), 'pages'))
    if [(a.get('tvg-id'), n, g, s.url) for a, n, g, s in entries] != [
            (cid, v['name'], v['group'], v['selected']) for cid, v in previous.items()]:
        raise ValueError('M3U и отчёт различаются')
    return [build.Channel(a['tvg-id'], n, g, a.get('tvg-logo', '')) for a, n, g, _ in entries]


def refresh_schedule(base, old, channels, target):
    now = datetime.now(timezone.utc)
    channels = [c for c in channels if not full.excluded_channel(c.name, c.group, c.id)
                and not full.is_radio(c.name, c.group, c.id)]
    guide, ids = full.current_guide(channels, now)
    # Keep the original stream check timestamp and all reserve metadata.
    channels.sort(key=lambda c: c.id not in ids)
    full.sync_logos(channels, guide, base, target)
    for channel in channels:
        channel.group = full.normalized_group(channel.group)
    rows = {c.id: dict(old['channels'][c.id], group=c.group, epg=c.id in ids, logo=c.logo)
            for c in channels}
    stats = dict(old['stats'], channels=len(rows), epg=len(ids),
                 reserves=sum(len(row['reserves']) for row in rows.values()),
                 with_reserves=sum(bool(row['reserves']) for row in rows.values()))
    doc = dict(old, channels=rows, guide_utc=now.isoformat(), stats=stats,
               missing_logos=[c.id for c in channels if not c.logo])
    doc.pop('epg_sources', None)
    lines = [(c, build.Stream(rows[c.id]['selected'], 'pages')) for c in channels]
    (target/'tv.m3u').write_text(build.playlist(lines, base+'/guide.xml.gz'), encoding='utf8')
    (target/'guide.xml.gz').write_bytes(gzip.compress(ET.tostring(guide, encoding='utf-8',
                                                                  xml_declaration=True), mtime=0))
    (target/'report.json').write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding='utf8')
    return rows


def warn_missing_logos(public):
    missing = [attrs['tvg-id'] for attrs, _, _, _ in
               build.parse_m3u((public/'tv.m3u').read_text(encoding='utf8'), 'verify')
               if not attrs.get('tvg-logo')]
    if missing:
        event(f'Каналов без логотипов — {len(missing)}. Идентификаторы в отчёте. '
              f'Первые каналы: {", ".join(missing[:10])}.')


def stage(base, old, snapshot, public, failure=None):
    if failure:
        problems = [failure]
    else:
        candidate = json.loads((full.OUT/'report.json').read_text())['channels']
        problems = issues(candidate, old['channels'], snapshot)
    public.mkdir()
    if problems:
        event('. '.join(problems) + '. Пробую обновить только EPG.')
        channels = fetch('Опубликованный M3U', base+'/tv.m3u', 16 << 20,
                         lambda data: old_channels(data, old['channels']))
        candidate = refresh_schedule(base, old, channels, public)
        problems = issues(candidate, old['channels'], snapshot)
        if problems:
            raise Unavailable('. '.join(problems))
        mode = 'guide'
    else:
        for name in ('tv.m3u', 'guide.xml.gz', 'report.json'):
            shutil.copyfile(full.OUT/name, public/name)
        shutil.copytree(full.OUT/'logos', public/'logos')
        mode = 'full'
    full.verify_outputs(public)
    warn_missing_logos(public)
    label = 'Обновление EPG с прежними потоками' if mode == 'guide' else 'Полное обновление'
    event(f'{label} готово к публикации. Каналов {len(candidate)}, с EPG {sum(v["epg"] for v in candidate.values())}.', False)
    return mode


def run(base):
    old = fetch('Опубликованный отчёт', base+'/report.json', 16 << 20, report)
    # Older reports have no logo field. Recover it from the matching playlist.
    if not all('logo' in row for row in old['channels'].values()):
        try:
            channels = fetch('Опубликованный M3U', base+'/tv.m3u', 16 << 20,
                             lambda data: old_channels(data, old['channels']))
            for channel in channels:
                old['channels'][channel.id]['logo'] = channel.logo
        except Unavailable as error:
            event(f'{error}. Использую значки из библиотеки и источников.')
    Path('previous.json').write_text(json.dumps(old))
    failure = None
    try:
        result = subprocess.run([sys.executable, 'full.py', '--refresh', '--base-url', base,
                                 '--previous-report', 'previous.json'], timeout=70*60)
    except subprocess.TimeoutExpired:
        failure = 'Истекли 70 минут проверки'
    else:
        if result.returncode == 75:
            failure = 'Не получены данные для полной сборки'
        else:
            result.check_returncode()
    snapshot = report((SNAPSHOT/'report.json').read_bytes())['channels']
    return stage(base, old, snapshot, Path('public'), failure)


def main():
    try:
        mode = run(os.environ['PAGES_URL'].rstrip('/'))
    except Unavailable as error:
        event(f'{error}. Пропуск публикации, на Pages сохранена прежняя версия.')
        mode = 'skip'
    with open(os.environ['GITHUB_OUTPUT'], 'a') as output:
        print(f'mode={mode}', file=output)


if __name__ == '__main__':
    main()
