"""Build the single tv.m3u playlist from public catalogs and checked reserves."""
import argparse, concurrent.futures as cf, hashlib, ipaddress, json, re, shutil, time
from collections import defaultdict, Counter
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit
import build as b
from resilience import DATA_ERRORS, Unavailable, event, fetch

OUT = b.ROOT / 'out/full'
CACHE = OUT / 'cache'
SOURCES = {**b.CONFIG['sources'],
    'rus':'https://iptv-org.github.io/iptv/languages/rus.m3u',
    'free':'https://raw.githubusercontent.com/Free-TV/IPTV/master/playlists/playlist_russia.m3u8',
    'global':'https://raw.githubusercontent.com/Televison/IPTV-Global/master/playlists/playlist_russia.m3u8',
    'boxer':'https://raw.githubusercontent.com/boxer180/RUSSIA_TV/main/IPTV.m3u'}
MUSIC = re.compile(r'music|муз|караоке|шансон|хит тв|танцпол|radio|радио|mtv\b|bridge tv|мтв hits|клип|дискотека|chanson|europa plus|песни|шлягер',re.I)
BAD = re.compile(r'htlive\.cdn\.ngenix|hls\.cn\.ru|peers\.tv|/udp/|[?&](?:password|username|token|key)=|/iptv/|[\x00-\x20]|\\',re.I)

def validate_source(data):
    if not data.decode('utf-8-sig').lstrip().startswith('#EXTM3U'):
        raise ValueError('M3U')
    return data


def validate_database(data):
    reader = csv.DictReader(data.decode('utf-8-sig').splitlines())
    if not {'id', 'alt_names'} <= set(reader.fieldnames or []):
        raise ValueError('CSV')
    return data


def refresh():
    def download(key, url):
        path = CACHE / (key + '.m3u')
        try:
            data = fetch(key, url, 60 << 20, validate_source)
        except Unavailable as error:
            event(f'{error}. Использую кэш, если он есть.')
            if path.exists():
                return
            data = b'#EXTM3U\n'
        tmp = path.with_suffix('.tmp')
        tmp.write_bytes(data)
        tmp.replace(path)

    with cf.ThreadPoolExecutor(5) as pool:
        jobs = [pool.submit(download, key, url) for key, url in SOURCES.items()]
        guide = fetch('XMLTV', b.CONFIG['guide'], 60 << 20)
        (CACHE / 'guide.gz').write_bytes(guide)
        for job in jobs:
            job.result()
    try:
        database = fetch('iptv-org', DATABASE, 16 << 20, validate_database)
    except Unavailable as error:
        event(f'{error}. Продолжаю без обновления справочника.')
        if (CACHE / 'channels.csv').exists():
            return
        database = b'id,alt_names\n'
    (CACHE / 'channels.csv').write_bytes(database)


def allowed(u):
    if 'req_offset_' in u or '/CH_R01_NEXTTV/' in u or not b.valid_url(u) or BAD.search(u) or u in b.CONFIG['blocked_streams']:return False
    h=urlsplit(u).hostname
    if h in b.CONFIG['blocked_hosts'] or h.endswith(('.local','.lan','.internal','.localhost')):return False
    try:return ipaddress.ip_address(h).is_global
    except ValueError:return bool(re.fullmatch(r'[a-z0-9._-]+\.[a-z]{2,}',h))

def read_rows(previous=None, update=False):
    rows=[]
    for src in SOURCES:
        rows.extend(b.parse_m3u((CACHE/(src+'.m3u')).read_text(encoding='utf-8-sig'),src))
    snapshot=json.loads((b.ROOT/'snapshot/report.json').read_text())['channels']
    for old in (snapshot, previous or {}):
        for cid,v in old.items():
            urls=[v['selected'],*b.CONFIG['extra_streams'].get(cid,[])]
            urls.extend(item['url'] for item in v.get('reserves',[]))
            for u in dict.fromkeys(urls):
                if u:
                    rows.append(({'tvg-id':cid},v['name'],v.get('group','Другие'),b.Stream(u,'snapshot')))
    if update:
        for cid,video in b.CONFIG.get('rutube_broadcasts',{}).items():
            if cid not in snapshot:continue
            try:
                for stream in b.rutube_streams(video):
                    rows.append(({'tvg-id':cid},snapshot[cid]['name'],'Основные',stream))
            except DATA_ERRORS + (AttributeError, TypeError):
                event(f'Не удалось обновить Rutube для {cid}. Проверяю известные адреса.')
    return rows

def regional_copy(cid, name, url):
    """Exclude shifted or local simulcasts, keeping independent city stations."""
    if re.search(r'\s[+−-][1-9]\d?(?:\s*ч\.?)?$', clean(name), re.I):
        return True
    if re.search(r'(?:-(?:pl|mn|m)|@(?:plus|minus))[1-9]\d?$', cid, re.I):
        return True
    if re.match(r'^(?:Россия[ -](?:1|24|К)|Russia[ -](?:1|24|K)|РБК)\s*(?:—|\|)\s*', name, re.I):
        return True
    path = urlsplit(url).path.lower()
    return bool(
        re.search(r'/vgtrk/(?!0/)[^/]+/(?:russia(?:1|24|k)|kultura)[-_/]', path)
        or re.search(r'/(?:russia1|russia24|kultura)_(?:plus|minus)[1-9]\d*/', path)
        or re.search(r'/mirtv[1-9]_\d+/', path)
        or '/spb/rbctv_spb' in path
        or 'rbktvhd_vldk' in path
        or '/vainahtv/' in path
    )


def moscow_rows(rows):
    # A regional URL can also occur under an unqualified title in another feed.
    excluded = {s.url for a,n,g,s in rows if regional_copy(a.get('tvg-id',''), n, s.url)}
    return [row for row in rows if row[3].url not in excluded]


EXCLUDED_GROUPS = {'shop', 'shopping', 'teleshopping', 'телемагазин', 'телемагазины',
                   'religious', 'религиозные', 'fashion', 'мода', 'украинские', 'ukrainian'}
EXCLUDED_NAMES = {
    'leomax24', 'леомакс24', 'shop24', 'magnat', 'магнат', 'shoppinglive',
    'шопинглайв', 'ювелирочка', 'yuvelirochka', 'витринатв', 'vitrinatv',
    'спас', 'spas', 'соловьевlive', 'соловьевлайв', 'solovyovlive', 'solovievlive',
    'fashion', 'fashiontv', 'fashiontvrussia', 'fashionone', 'fashionone4k',
    'worldfashion', 'worldfashionchannel', 'рада', 'радатв', 'rada', 'radatv',
    'думатв', 'dumatv',
    'тбв', 'tbv', 'tsargrad', 'tsargradtv', 'царьград', 'царьградтв',
    'радостьмоя', 'radostmoya',
}


# These published channel IDs predate country-qualified IDs in the source catalogs.
UKRAINIAN_CHANNEL_IDS = {
    '2plus2', 'niki-junior', 'stb-ua', 'filmua-drama', 'tv1000-action-cee',
    'tv1000-worldkino', 'ua-tv', 'kvartal-tv', 'name-100news', 'name-dacha',
    'name-obshchestvennoenezavisimoetelevidenie', 'name-inter+',
    'name-pervyygorodskoyodessa', 'name-simon', 'name-24луганск',
}


def excluded_channel(name, group, channel_id=''):
    tags = {tag.strip().casefold() for tag in group.split(';')}
    name = re.sub(r'(?:[ -]+)(?:fullhd|fhd|hd|sd)$', '', name, flags=re.I)
    source_id = channel_id.partition('@')[0].casefold()
    return (bool(tags & EXCLUDED_GROUPS) or norm(name) in EXCLUDED_NAMES
            or source_id.endswith('.ua') or source_id in UKRAINIAN_CHANNEL_IDS)


def filter_channels(rows):
    excluded = {stream.url for attrs, name, group, stream in rows
                if excluded_channel(name, group, attrs.get('tvg-id', ''))}
    excluded_ids = {attrs['tvg-id'].partition('@')[0] for attrs, _, _, stream in rows
                    if stream.url in excluded and attrs.get('tvg-id')}
    return [row for row in rows if row[3].url not in excluded
            and row[0].get('tvg-id', '').partition('@')[0] not in excluded_ids]


def is_radio(name, group, channel_id=''):
    tags = {tag.strip().casefold() for tag in group.split(';')}
    radio_names = {'вестифм', 'вестиfm', 'vestifm', 'говоритмосква', 'govoritmoskva'}
    names = {norm(name), norm(channel_id.removeprefix('name-').partition('.')[0])}
    return bool(tags & {'radio', 'радио', 'радиостанции'} or names & radio_names) or bool(
        re.search(r'\bradio|\bрадио|vestifm|europaplusfm|hit[ -]?fm|страна[ -]?fm|strana[ -]?fm', f'{name} {channel_id}', re.I)
    )


def music_urls(rows):
    return {stream.url for attrs, name, group, stream in rows
            if MUSIC.search(' '.join([name, group, attrs.get('tvg-id', '')]))
            and norm(name) not in {'мтвволгоград', 'mtvvolgograd'}}


def candidates(rows):
    radio = {stream.url for attrs, name, group, stream in rows
             if is_radio(name, group, attrs.get('tvg-id', ''))}
    mislabeled = {stream.url for _, name, _, stream in rows
                  if norm(name) == 'bridge' and '/rt_doc/' in urlsplit(stream.url).path.casefold()}
    return sorted({stream.url for _, _, _, stream in rows
                   if stream.url not in radio | mislabeled and allowed(stream.url)})


def read_manifest(url):
    from urllib.request import urlopen
    with urlopen(url, timeout=8) as response:
        content_type = response.headers.get_content_type()
        if 'mpegurl' not in content_type and content_type != 'text/plain' and not (
                content_type == 'application/octet-stream' and urlsplit(url).path.endswith('.m3u8')):
            return ''
        return response.read(256 << 10).decode('utf-8-sig')


def check_music_manifest(url):
    from urllib.parse import urljoin
    manifest = read_manifest(url)
    if not manifest.startswith('#EXTM3U'):
        return None
    lines = manifest.splitlines()
    variants = []
    for line, address in zip(lines, lines[1:]):
        if not line.startswith('#EXT-X-STREAM-INF:') or address.startswith('#') or not address:
            continue
        size = re.search(r'RESOLUTION=(\d+)x(\d+)', line)
        if size:
            width, height = map(int, size.groups())
            variants.append((height, width, urljoin(url, address)))
    for height, width, address in sorted(variants, reverse=True)[:2]:
        if not allowed(address):
            continue
        try:
            media = read_manifest(address)
        except DATA_ERRORS:
            continue
        if media.startswith('#EXTM3U') and '#EXTINF:' in media and '#EXT-X-ENDLIST' not in media:
            return height, width, 'hls-manifest'
    return None


def check(u, music=False):
    start=time.monotonic()
    try:
        q=check_music_manifest(u) if music else b.probe(b.Stream(u,'full'),FF)
    except DATA_ERRORS:
        q=None
    return dict(url=u,quality=q,seconds=round(time.monotonic()-start,2),at=int(time.time()))

def scan(urls,workers,resume,music):
    file=OUT/'checks.jsonl'
    done={j['url'] for j in results() if time.time()-j['at']<3600} if resume else set()
    queue=defaultdict(list)
    for u in urls:
        if u not in done:queue[urlsplit(u).hostname].append(u)
    active=Counter()
    jobs={}
    count=good=0
    print(len(urls),'urls',len(done),'cached',flush=True)
    with file.open('a' if resume else 'w') as log, cf.ThreadPoolExecutor(workers) as pool:
        while queue or jobs:
            for host in sorted(queue,key=lambda h:-len(queue[h])):
                if len(jobs)>=workers:break
                if active[host]>=3:continue
                url = queue[host].pop()
                jobs[pool.submit(check, url, url in music)] = host
                active[host]+=1
                if not queue[host]:del queue[host]
            for f in cf.wait(jobs,return_when=cf.FIRST_COMPLETED).done:
                active[jobs.pop(f)]-=1
                item=f.result()
                print(json.dumps(item),file=log,flush=True)
                count+=1
                good+=bool(item['quality'])
                if count%100==0:print(count,good,flush=True)
    print(count,good,flush=True)

def results():
    p=OUT/'checks.jsonl'
    return [json.loads(l) for l in p.read_text().splitlines()] if p.exists() else []

import csv, gzip, xml.etree.ElementTree as ET

DATABASE='https://raw.githubusercontent.com/iptv-org/database/master/data/channels.csv'
CITY='''abakan Абакан
anadyr Анадырь
arhangelsk Архангельск
astrahan Астрахань
barnaul Барнаул
belgorod Белгород
birobidgan Биробиджан
blagoveshensk Благовещенск
bryansk Брянск
cheboksar Чебоксары
chelyabinsk Челябинск
cherkessk Черкесск
chita Чита
ekaterinburg Екатеринбург
elista Элиста
gornoaltaysk Горно-Алтайск
grozniy Грозный
habarovsk Хабаровск
hantimansisk Ханты-Мансийск
igevsk Ижевск
irkutsk Иркутск
ivanovo Иваново
kaliningrad Калининград
kaluga Калуга
kazan Казань
kemerovo Кемерово
kirov Киров
kisil Кызыл
kostroma Кострома
krasnodar Краснодар
krasnoyarsk Красноярск
kurgan Курган
kursk Курск
lipetsk Липецк
magadan Магадан
mahachkala Махачкала
maykop Майкоп
murmansk Мурманск
nalchik Нальчик
nazran Назрань
nigniynovgorod Нижний Новгород
novosibirsk Новосибирск
omsk Омск
orel Орёл
orenburg Оренбург
penza Пенза
perm Пермь
petropavlosk Петропавловск-Камчатский
petrozavodsk Петрозаводск
pskov Псков
rostovdon Ростов-на-Дону
ryazan Рязань
salehad Салехард
samara Самара
saransk Саранск
saratov Саратов
siktivkar Сыктывкар
simferopol Симферополь
smolensk Смоленск
sochi Сочи
spb Санкт-Петербург
stavropol Ставрополь
tambov Тамбов
tomsk Томск
tula Тула
tumen Тюмень
tver Тверь
ufa Уфа
ugnosahalinsk Южно-Сахалинск
ulanude Улан-Удэ
ulyanovsk Ульяновск
velikiy-novgorod Великий Новгород
vladikavkaz Владикавказ
vladimir Владимир
vladivostok Владивосток
volgograd Волгоград
vologda Вологда
voroneg Воронеж
yakutsk Якутск
yaroslavl Ярославль
yoshkar-ola Йошкар-Ола'''
CITIES=dict(x.split(' ',1) for x in CITY.splitlines())

def clean(n):
    return re.sub(r'(?:\s*(?:\[[^]]+\]|Ⓢ|\((?:\d{1,2}|\d+[pi]|HD|SD)\)|\s(?:F?HD|SD|UHD)))+$','',n,flags=re.I).strip()

def norm(n):
    n=re.sub(r'(?<=[а-яА-ЯA-Za-z])-',' ',clean(n))
    k=b.key(n)
    return {'дваждыдва':'2x2','рбктв':'рбк','russia24':'россия24','russiak':'россияк',
            'ktk':'ктк','матчтв':'матч','бстбашкортостан':'бст','nanoнано':'нано','аисттв':'аист','отввладивосток':'отвприморье','камчатка':'камчатка1'}.get(k,k)

def guide_index():
    try:
        return read_index()
    except DATA_ERRORS as error:
        raise Unavailable('Не удалось прочитать XMLTV') from error


def read_index():
    names=defaultdict(set)
    with gzip.open(CACHE/'guide.gz') as stream:
        for _,node in ET.iterparse(stream):
            if node.tag=='programme':break
            if node.tag=='channel':
                for title in node.findall('display-name'):
                    if title.text:names[norm(title.text)].add(node.get('id'))
    return {k:next(iter(v)) for k,v in names.items() if k and len(v)==1}

def identify(rows):
    names=guide_index()
    with (CACHE/'channels.csv').open(encoding='utf-8-sig') as file:
        db={row['id']:row for row in csv.DictReader(file)}
    for a,n,g,s in rows:
        if s.source in ('ngrch','snapshot') and a.get('tvg-id') and not a['tvg-id'].startswith('no_epg'):
            names[norm(n)]=a['tvg-id']
    catalog_logos = defaultdict(set)
    for attrs, _, _, _ in rows:
        code = attrs.get('tvg-id', '').partition('@')[0]
        logo = attrs.get('tvg-logo', '')
        if code in db and b.valid_url(logo):
            catalog_logos[code].add(logo)
    regions=defaultdict(set)
    for a,n,g,s in rows:
        if ' | ' in n:
            base,area=n.split(' | ',1)
            regions[norm(base)].add(area)
    shifted={s.url for a,n,g,s in rows if re.search(r' [+-]\d+$',clean(n))}
    channels={}
    sources=defaultdict(set)
    for a,n,g,s in rows:
        raw=a.get('tvg-id','')
        if raw.startswith('no_epg'):raw=''
        code,_,variant=raw.partition('@')
        n=clean(n)
        if ' | ' in n:
            base,area=n.split(' | ',1)
            base=clean(base)
            if len(regions[norm(base)])==1 and len(norm(base))>3 and norm(base) not in ('первый','россия1','россия24','отв','8канал'):
                n=base
            else:n=base+' — '+area
        if n.startswith('100% ') and norm('Смотрим '+n) in names:n='Смотрим '+n
        if n.startswith('Belarus-'):n=n.replace('Belarus-','Беларусь ')
        if '/spb/rbctv_spb' in s.url:
            n='РБК — Санкт-Петербург'
            raw=''
        if not n or (s.url in shifted and not re.search(r' [+-]\d+$',n)):continue
        if code in db and variant in ('','SD','HD','4K'):
            translated=next((x for x in (db[code]['alt_names'] or '').split(';') if re.search('[А-Яа-я]',x)),None)
            if translated and not re.search(r'[+-]\d+$',n):n=translated
        regional=re.search(r'/vgtrk/([^/]+)/(?:russia(1|24|k)|kultura)-',s.url,re.I)
        if regional:
            city,num=regional.groups('k')
            n='Россия '+('К' if num.lower()=='k' else num)
            if city.isdigit() and int(city):n+=' +'+city
            elif city in CITIES:n+=' — '+CITIES[city]
        k=norm(n)
        if not k:continue
        cid=raw if raw and s.source in ('ngrch','snapshot','m3usu') and not regional else names.get(k,'name-'+k)
        if cid.startswith('name-') and k in names:cid=names[k]
        if cid=='rentv' and s.url!=b.CONFIG['extra_streams']['rentv'][0]:continue
        names.setdefault(k,cid)
        c=channels.setdefault(cid,b.Channel(cid,n,g or 'Другие',a.get('tvg-logo','')))
        if not c.logo:
            c.logo = a.get('tvg-logo', '')
            if not c.logo and len(catalog_logos[code]) == 1:
                c.logo = next(iter(catalog_logos[code]))
        if s.url not in c.streams:c.streams.append(s.url)
        sources[s.url].add(s.source)
    return channels,sources

def provider(u):
    h=urlsplit(u).hostname
    try:return str(ipaddress.ip_address(h))
    except ValueError:return '.'.join(h.split('.')[-2:])

def write_json(name,data):
    (OUT/name).write_text(json.dumps(data,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')

GROUP_ALIASES = {
    'general': 'Основные',
    'russia': 'Основные',
    'news': 'Новостные',
    'информационные': 'Новостные',
    'entertainment': 'Развлекательные',
    'movies': 'Кино и сериалы',
    'кино': 'Кино и сериалы',
    'series': 'Кино и сериалы',
    'kids': 'Детские',
    'animation': 'Детские',
    'sports': 'Спортивные',
    'documentary': 'Познавательные',
    'education': 'Познавательные',
    'religious': 'Религиозные',
    'culture': 'Культура',
    'classic': 'Классика',
    'business': 'Деловые',
    'legislative': 'Парламентские',
    'cooking': 'Кулинария',
    'travel': 'Путешествия',
    'lifestyle': 'Образ жизни',
    'outdoor': 'Активный отдых',
    'relax': 'Релакс',
    'shop': 'Телемагазины',
    'music': 'Музыкальные',
    'uncategorized': 'Другие',
}


CHANNEL_GROUPS = json.loads((b.ROOT/'channel-groups.json').read_text(encoding='utf8'))


def normalized_group(group):
    # M3U players generally treat group-title as a single category.
    labels = [label.strip() for label in group.split(';') if label.strip()]
    return GROUP_ALIASES.get(labels[0].casefold(), labels[0]) if labels else 'Другие'


def channel_group(channel, default=None):
    if channel.id in CHANNEL_GROUPS:
        return CHANNEL_GROUPS[channel.id]
    return default or normalized_group(channel.group)


def sync_logos(channels, guide, base_url, directory=None, previous=None, selected=None):
    logo_dir = b.ROOT / 'logos'
    overrides_file = logo_dir / 'overrides.json'
    overrides = json.loads(overrides_file.read_text(encoding='utf-8')) if overrides_file.exists() else {}
    output_logos = (directory or OUT).resolve() / 'logos'
    output_logos.mkdir(exist_ok=True)
    nodes = {node.get('id'): node for node in guide.findall('channel')}
    snapshot = {
        attrs['tvg-id']: {'logo': attrs.get('tvg-logo', ''), 'selected': stream.url}
        for attrs, _, _, stream in
        b.parse_m3u((b.ROOT/'snapshot/tv.m3u').read_text(encoding='utf8'), 'snapshot')
    }
    previous = previous or {}
    stream_ids = defaultdict(set)
    for catalog in (snapshot, previous):
        for cid, row in catalog.items():
            if row.get('selected'):
                stream_ids[row['selected']].add(cid)
    selected = selected or {}
    own_prefix = base_url.rstrip('/') + '/logos/' if base_url else 'file:'
    for channel in channels:
        node = nodes.get(channel.id)
        old_icon = node.find('icon') if node is not None else None
        ids = [channel.id]
        matches = stream_ids.get(selected.get(channel.id), set())
        if len(matches) == 1 and channel.id not in matches:
            ids.extend(matches)
        assets = [logo_dir / (hashlib.sha256(cid.encode('utf8')).hexdigest()[:20] + '.png')
                  for cid in ids]
        fallback = next((path for path in assets if path.is_file()), None)
        if fallback is None and base_url:
            for url in (channel.logo, previous.get(channel.id, {}).get('logo'), snapshot.get(channel.id, {}).get('logo')):
                if not isinstance(url, str) or not url.startswith(own_prefix):
                    continue
                filename = url.removeprefix(own_prefix)
                if re.fullmatch(r'[a-f0-9]{20}\.png', filename) and (logo_dir / filename).is_file():
                    fallback = logo_dir / filename
                    break
        if fallback:
            destination = output_logos / fallback.name
            shutil.copyfile(fallback, destination)
            channel.logo = own_prefix + destination.name if base_url else destination.as_uri()
        else:
            options = (overrides.get(channel.id), channel.logo,
                       old_icon.get('src') if old_icon is not None else None,
                       *(previous.get(cid, {}).get('logo') for cid in ids),
                       *(snapshot.get(cid, {}).get('logo') for cid in ids))
            channel.logo = next((url for url in options if isinstance(url, str)
                                 and b.valid_url(url) and not url.startswith(own_prefix)
                                 and not any(ch.isspace() or ch in '<>"' for ch in url)), '')
        if not channel.logo:
            if node is not None:
                for icon in node.findall('icon'):
                    node.remove(icon)
            continue
        if node is None:
            node = ET.Element('channel', id=channel.id)
            ET.SubElement(node, 'display-name').text = channel.name
            guide.insert(len(nodes), node)
            nodes[channel.id] = node
        for icon in node.findall('icon'):
            node.remove(icon)
        index = next((i for i, child in enumerate(node) if child.tag == 'url'), len(node))
        node.insert(index, ET.Element('icon', src=channel.logo))


def current_guide(channels, now):
    try:
        guide, ids = b.filtered_guide((CACHE/'guide.gz').read_bytes(), channels, now)
    except DATA_ERRORS as error:
        raise Unavailable('Повреждён XMLTV') from error
    if not ids:
        raise Unavailable('Нет актуальных передач XMLTV')
    return guide, ids


def render(rows, base_url='', previous=None, checks=None):
    channels,sources=identify(rows)
    checked={x['url']:x for x in (results() if checks is None else checks)}
    good={u:x['quality'] for u,x in checked.items() if x['quality'] and allowed(u)}
    previous=previous or json.loads((b.ROOT/'snapshot/report.json').read_text())['channels']
    pilot=b.CONFIG['pilot_ids']
    priority=lambda k:pilot.index(k) if k in pilot else len(pilot)
    selected={}
    used=set()
    seen=set()
    for k in sorted(channels,key=priority):
        c=channels[k]
        if norm(c.name) in seen:continue
        old=previous.get(k,{}).get('selected')
        choices=[u for u in c.streams if u in good and u not in used]
        if not choices:continue
        choices.sort(key=lambda u:(k in ('rentv','sts') and u==old,b.rank(good[u]),u==old,provider(u)=='rutube.ru',u.startswith('https:')),reverse=True)
        urls=[]
        hosts=set()
        for u in choices:
            if provider(u) not in hosts:
                urls.append(u)
                hosts.add(provider(u))
        used.update(choices)
        seen.add(norm(c.name))
        selected[k]=urls
    now=datetime.now(timezone.utc)
    if not selected:
        raise Unavailable('Нет доступных потоков')
    guide,with_guide=current_guide([channels[k] for k in selected],now)
    if 'rbk' in selected and 'rbk' in previous:
        channels['rbk'].name = 'РБК'
        channels['rbk'].group = previous['rbk'].get('group', channels['rbk'].group)
    for cid, channel in channels.items():
        is_music = cid in selected and good[selected[cid][0]][-1] == 'hls-manifest'
        channel.group = channel_group(channel, 'Музыкальные' if is_music else None)
    ids=sorted(selected,key=lambda k:(k not in with_guide,priority(k),channels[k].group,channels[k].name.casefold()))
    sync_logos([channels[k] for k in ids], guide, base_url, previous=previous,
               selected={k: selected[k][0] for k in ids})
    lines=[]
    report={}
    for k in ids:
        c=channels[k]
        u,*reserves=selected[k]
        lines.append((c,b.Stream(u,'full')))
        report[k]=dict(name=c.name,group=c.group,epg=k in with_guide,selected=u,logo=c.logo,quality=good[u],sources=sorted(sources[u]),
                       reserves=[dict(url=x,quality=good[x],sources=sorted(sources[x])) for x in reserves])
    guide_url=base_url.rstrip('/')+'/guide.xml.gz' if base_url else (OUT/'guide.xml.gz').as_uri()
    m3u=b.playlist(lines,guide_url)
    (OUT/'tv.m3u').write_text(m3u,encoding='utf8')
    (OUT/'guide.xml.gz').write_bytes(gzip.compress(ET.tostring(guide,encoding='utf-8',xml_declaration=True),mtime=0))
    stats=dict(checked=len(checked),working=len(good),channels=len(ids),epg=len(with_guide),reserves=sum(len(v)-1 for v in selected.values()),with_reserves=sum(len(v)>1 for v in selected.values()))
    write_json('report.json',dict(utc=now.isoformat(),stats=stats,channels=report,missing_logos=[k for k in ids if not channels[k].logo]))
    write_json('catalog.json',{k:dict(name=c.name,group=c.group,streams=[dict(url=u,sources=sorted(sources[u]),status=('ok' if u in good else 'failed' if u in checked else 'skipped')) for u in c.streams]) for k,c in channels.items()})
    write_index(OUT)
    verify_outputs()
    print(stats)


def write_index(directory):
    from catalog_metadata import channel_description, schedule_for_catalog
    html = (b.ROOT/'full-report.html').read_text(encoding='utf8')
    data = json.loads((directory/'report.json').read_bytes())
    descriptions = {cid: channel_description(cid, row) for cid, row in data['channels'].items()}
    schedules = schedule_for_catalog(directory/'guide.xml.gz')

    def embed(value):
        return json.dumps(value, ensure_ascii=False, separators=(',', ':')).replace('<', r'\u003c')

    payloads = {'__DATA__': data, '__DESCRIPTIONS__': descriptions, '__SCHEDULE__': schedules}
    page = re.sub(r'__(?:DATA|DESCRIPTIONS|SCHEDULE)__', lambda match: embed(payloads[match[0]]), html)
    (directory/'index.html').write_text(page, encoding='utf8')


def verify_outputs(directory=None):
    directory = directory or OUT
    report=json.loads((directory/'report.json').read_text(encoding='utf8'))['channels']
    guide=ET.parse(gzip.open(directory/'guide.xml.gz')).getroot()
    ids={node.get('channel') for node in guide.findall('programme')}
    nodes = {node.get('id'): node for node in guide.findall('channel')}
    assert ids <= nodes.keys() <= report.keys()
    assert ids=={k for k,v in report.items() if v['epg']}
    urls=set()
    entries=list(b.parse_m3u((directory/'tv.m3u').read_text(encoding='utf8'),'verify'))
    assert [(attrs['tvg-id'], group, stream.url) for attrs, _, group, stream in entries] == [
        (cid, channel['group'], channel['selected']) for cid, channel in report.items()
    ]
    for attrs, _, _, _ in entries:
        logo = attrs.get('tvg-logo', '')
        if logo:
            assert nodes[attrs['tvg-id']].find('icon').get('src') == logo
    for v in report.values():
        for u in [v['selected']]+[r['url'] for r in v['reserves']]:
            assert not regional_copy('', v['name'], u)
            assert u not in urls and allowed(u)
            urls.add(u)
    assert len({norm(v['name']) for v in report.values()})==len(report)
    assert list(report)[:len(ids)]==[k for k in report if k in ids]
    for v in report.values():
        domains={provider(v['selected'])}|{provider(r['url']) for r in v['reserves']}
        assert len(domains)==1+len(v['reserves'])



def main():
    global FF
    parser=argparse.ArgumentParser()
    parser.add_argument('--ffmpeg',default='ffmpeg')
    parser.add_argument('--workers',type=int,default=12)
    parser.add_argument('--refresh',action='store_true')
    parser.add_argument('--resume',action='store_true')
    parser.add_argument('--render',action='store_true')
    parser.add_argument('--base-url',default='')
    parser.add_argument('--previous-report',type=Path)
    parser.add_argument('--checked-file',type=Path,help='JSON list of verified streams for --render')
    args=parser.parse_args()
    if args.checked_file and not args.render:
        parser.error('--checked-file requires --render')
    previous=json.loads(args.previous_report.read_text())['channels'] if args.previous_report else None
    CACHE.mkdir(parents=True,exist_ok=True)
    if args.refresh:
        refresh()

    rows=moscow_rows(filter_channels(read_rows(previous,args.refresh)))
    if not args.render:
        FF=shutil.which(args.ffmpeg)
        if not FF:raise SystemExit('Нужен ffmpeg')
        music = music_urls(rows)
        scan(candidates(rows),args.workers,args.resume,music)
        last={j['url']:j for j in results()}
        baseline=previous or json.loads((b.ROOT/'snapshot/report.json').read_text())['channels']
        primary={v['selected'] for v in baseline.values()}
        retry=[u for u,j in last.items() if not j['quality'] and (u in primary or j['seconds']>=20) and allowed(u)]
        with (OUT/'checks.jsonl').open('a') as log, cf.ThreadPoolExecutor(4) as pool:
            for item in pool.map(lambda url: check(url, url in music), retry):
                print(json.dumps(item),file=log,flush=True)
    checks=json.loads(args.checked_file.read_text()) if args.checked_file else None
    render(rows,args.base_url,previous,checks)

if __name__=='__main__':
    try:
        main()
    except Unavailable as error:
        event(str(error))
        raise SystemExit(75)
