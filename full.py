"""Build the single tv.m3u playlist from public catalogs and checked reserves."""
import argparse, concurrent.futures as cf, ipaddress, json, re, shutil, time
from collections import defaultdict, Counter
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit
import build as b

OUT = b.ROOT / 'out/full'
CACHE = OUT / 'cache'
SOURCES = {**b.CONFIG['sources'],
    'rus':'https://iptv-org.github.io/iptv/languages/rus.m3u',
    'free':'https://raw.githubusercontent.com/Free-TV/IPTV/master/playlists/playlist_russia.m3u8',
    'global':'https://raw.githubusercontent.com/Televison/IPTV-Global/master/playlists/playlist_russia.m3u8',
    'boxer':'https://raw.githubusercontent.com/boxer180/RUSSIA_TV/main/IPTV.m3u'}
MUSIC = re.compile(r'music|муз|караоке|шансон|хит тв|танцпол|radio|радио|mtv\b|bridge tv|мтв hits|клип|дискотека|chanson|europa plus|песни|шлягер',re.I)
BAD = re.compile(r'htlive\.cdn\.ngenix|hls\.cn\.ru|peers\.tv|/udp/|[?&](?:password|username|token|key)=|/iptv/|[\x00-\x20]|\\',re.I)

def refresh():
    def download(pair):
        k,url=pair
        p=CACHE/('guide.gz' if k=='guide' else k+'.m3u')
        data=b.read_source(url,None,60<<20)
        if k!='guide' and not data.lstrip(b'\xef\xbb\xbf \r\n').startswith(b'#EXTM3U'):
            raise ValueError(k)
        p.with_suffix('.tmp').write_bytes(data)
        p.with_suffix('.tmp').replace(p)
    with cf.ThreadPoolExecutor(5) as pool:
        jobs={pool.submit(download,item):item[0] for item in SOURCES.items()}
        download(('guide',b.CONFIG['guide']))
        for job,src in jobs.items():
            try:
                job.result()
            except (OSError,ValueError) as error:
                print(src,error)
                path=CACHE/(src+'.m3u')
                if not path.exists():path.write_text('#EXTM3U\n')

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
            except (OSError,ValueError):
                print('Не удалось обновить Rutube',cid)
    return rows

def candidates(rows):
    music={s.url for a,n,g,s in rows if MUSIC.search(' '.join([n,g,a.get('tvg-id','')]))}
    return sorted({s.url for a,n,g,s in rows if s.url not in music and allowed(s.url)})

def check(u):
    start=time.monotonic()
    q=b.probe(b.Stream(u,'full'),FF)
    return dict(url=u,quality=q,seconds=round(time.monotonic()-start,2),at=int(time.time()))

def scan(urls,workers,resume):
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
                jobs[pool.submit(check,queue[host].pop())]=host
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
            translated=next((x for x in db[code]['alt_names'].split(';') if re.search('[А-Яа-я]',x)),None)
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
        if not c.logo:c.logo=a.get('tvg-logo','')
        if s.url not in c.streams:c.streams.append(s.url)
        sources[s.url].add(s.source)
    return channels,sources

def provider(u):
    h=urlsplit(u).hostname
    try:return str(ipaddress.ip_address(h))
    except ValueError:return '.'.join(h.split('.')[-2:])

def write_json(name,data):
    (OUT/name).write_text(json.dumps(data,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')

def render(rows, base_url='', previous=None):
    channels,sources=identify(rows)
    checked={x['url']:x for x in results()}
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
    guide,with_guide=b.filtered_guide((CACHE/'guide.gz').read_bytes(),[channels[k] for k in selected],now)
    ids=sorted(selected,key=lambda k:(k not in with_guide,priority(k),channels[k].group,channels[k].name.casefold()))
    lines=[]
    report={}
    for k in ids:
        c=channels[k]
        u,*reserves=selected[k]
        lines.append((c,b.Stream(u,'full')))
        report[k]=dict(name=c.name,group=c.group,epg=k in with_guide,selected=u,quality=good[u],sources=sorted(sources[u]),
                       reserves=[dict(url=x,quality=good[x],sources=sorted(sources[x])) for x in reserves])
    if not ids or not with_guide:raise ValueError('Пустой результат')
    guide_url=base_url.rstrip('/')+'/guide.xml.gz' if base_url else (OUT/'guide.xml.gz').as_uri()
    m3u=b.playlist(lines,guide_url,with_guide)
    (OUT/'tv.m3u').write_text(m3u,encoding='utf8')
    (OUT/'guide.xml.gz').write_bytes(gzip.compress(ET.tostring(guide,encoding='utf-8',xml_declaration=True),mtime=0))
    stats=dict(checked=len(checked),working=len(good),channels=len(ids),epg=len(with_guide),reserves=sum(len(v)-1 for v in selected.values()),with_reserves=sum(len(v)>1 for v in selected.values()))
    write_json('report.json',dict(utc=now.isoformat(),stats=stats,channels=report))
    write_json('catalog.json',{k:dict(name=c.name,group=c.group,streams=[dict(url=u,sources=sorted(sources[u]),status=('ok' if u in good else 'failed' if u in checked else 'skipped')) for u in c.streams]) for k,c in channels.items()})
    html=(b.ROOT/'full-report.html').read_text(encoding='utf8')
    data=(OUT/'report.json').read_text(encoding='utf8').replace('<',r'\u003c')
    (OUT/'index.html').write_text(html.replace('__DATA__',data),encoding='utf8')
    verify_outputs()
    print(stats)


def verify_outputs():
    report=json.loads((OUT/'report.json').read_text(encoding='utf8'))['channels']
    guide=ET.parse(gzip.open(OUT/'guide.xml.gz')).getroot()
    ids={node.get('channel') for node in guide.findall('programme')}
    assert ids=={node.get('id') for node in guide.findall('channel')}
    assert ids=={k for k,v in report.items() if v['epg']}
    urls=set()
    entries=list(b.parse_m3u((OUT/'tv.m3u').read_text(encoding='utf8'),'verify'))
    assert [(a['tvg-id'],s.url) for a,n,g,s in entries]==[(k,v['selected']) for k,v in report.items()]
    for v in report.values():
        for u in [v['selected']]+[r['url'] for r in v['reserves']]:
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
    args=parser.parse_args()
    previous=json.loads(args.previous_report.read_text())['channels'] if args.previous_report else None
    CACHE.mkdir(parents=True,exist_ok=True)
    if args.refresh:
        refresh()
        (CACHE/'channels.csv').write_bytes(b.read_source(DATABASE,None,16<<20))
    rows=read_rows(previous,args.refresh)
    if not args.render:
        FF=shutil.which(args.ffmpeg)
        if not FF:raise SystemExit('Нужен ffmpeg')
        scan(candidates(rows),args.workers,args.resume)
        last={j['url']:j for j in results()}
        baseline=previous or json.loads((b.ROOT/'snapshot/report.json').read_text())['channels']
        primary={v['selected'] for v in baseline.values()}
        retry=[u for u,j in last.items() if not j['quality'] and (u in primary or j['seconds']>=20) and allowed(u)]
        with (OUT/'checks.jsonl').open('a') as log, cf.ThreadPoolExecutor(4) as pool:
            for item in pool.map(check,retry):
                print(json.dumps(item),file=log,flush=True)
    render(rows,args.base_url,previous)

if __name__=='__main__':main()
