"""Descriptions and programme times for the channel directory."""
from datetime import datetime
import gzip
import json
from pathlib import Path
import re
import xml.etree.ElementTree as ET


DESCRIPTIONS_FILE = Path(__file__).with_name('channel-descriptions.json')
DESCRIPTIONS = json.loads(DESCRIPTIONS_FILE.read_text(encoding='utf8'))

SMOTRIM_TOPICS = {
    'gorkogo': 'Фильмы киностудии имени Горького.',
    'detskoe': 'Детское кино и познавательные передачи.',
    'kodnomu': 'Выпуски семейной телевикторины.',
    'k1': 'Выпуски семейной телевикторины.',
    'klassika': 'Советские фильмы и телеспектакли.',
    'любовь': 'Мелодрамы и романтические сериалы.',
    'lubov': 'Мелодрамы и романтические сериалы.',
    'lyubov': 'Мелодрамы и романтические сериалы.',
    'muzhskoe': 'Детективные и остросюжетные сериалы.',
    'prazdnik': 'Концерты и юмористические шоу.',
    'talkshow': 'Выпуски разговорных шоу о людях и их историях.',
    'fakty': 'Документальные передачи об истории, культуре и науке.',
    'serial': 'Российские сериалы из архива ВГТРК.',
}
SMOTRIM_RUSSIAN = {
    'горького': 'gorkogo', 'детское': 'detskoe', 'кодному': 'kodnomu',
    'классика': 'klassika', 'мужское': 'muzhskoe', 'праздник': 'prazdnik',
    'токшоу': 'talkshow', 'факты': 'fakty', 'сериал': 'serial',
}
GROUP_DESCRIPTIONS = {
    'Основные': 'Телеканал общего профиля.',
    'Кино и сериалы': 'Канал с фильмами и сериалами.',
    'Развлекательные': 'Развлекательные передачи и шоу.',
    'Новостные': 'Новости, репортажи и информационные программы.',
    'Детские': 'Передачи и анимация для детей.',
    'Познавательные': 'Познавательные и документальные программы.',
    'Региональные': 'Региональный телеканал.',
    'Спортивные': 'Спортивные передачи и трансляции.',
    'Музыкальные': 'Музыкальный телеканал.',
    'Активный отдых': 'Программы об активном отдыхе.',
    'Деловые': 'Деловые новости и программы об экономике.',
    'Классика': 'Классические произведения и тематические передачи.',
    'Кулинария': 'Рецепты и передачи о приготовлении еды.',
    'Культура': 'Передачи о культуре и искусстве.',
    'Путешествия': 'Передачи о путешествиях и разных странах.',
    'Релакс': 'Программы для спокойного отдыха.',
    'WINK+Aрхив': 'Телеканал с архивом передач в Wink.',
}
FILM_TOPICS = (
    (r'азиатские боевики', 'Азиатские боевики и фильмы о боевых искусствах.'),
    (r'азиатские ужасы', 'Фильмы ужасов из стран Азии.'),
    (r'вестерн', 'Вестерны и приключения на Диком Западе.'),
    (r'боевик|экшен|\baction\b', 'Боевики и остросюжетное кино.'),
    (r'ужас|\bhorror\b', 'Фильмы ужасов и триллеры.'),
    (r'детектив', 'Детективные фильмы и истории о расследованиях.'),
    (r'комеди', 'Комедии и лёгкое развлекательное кино.'),
    (r'фантастик|космос', 'Научная фантастика и истории о будущем.'),
    (r'фэнтези|фентези', 'Фэнтези и сказочные приключения.'),
    (r'аниме', 'Японская анимация.'),
    (r'мелодрам|про любовь', 'Мелодрамы и романтические истории.'),
    (r'катастроф', 'Фильмы о катастрофах и выживании.'),
    (r'советск', 'Кино советского периода.'),
    (r'военн|отечественная', 'Военное и историческое кино.'),
    (r'приключен', 'Приключенческие фильмы.'),
    (r'индийск|bollywood', 'Индийские фильмы.'),
)


def channel_description(channel_id, row):
    if channel_id in DESCRIPTIONS:
        return DESCRIPTIONS[channel_id]
    name = row['name']
    group = row['group']
    topic = re.match(r'^(?:смотрим|smotrim)\s*100%\s*(.+)$', name, re.I)
    if topic:
        topic_key = re.sub(r'[^\w]', '', topic[1].casefold())
        description = SMOTRIM_TOPICS.get(SMOTRIM_RUSSIAN.get(topic_key, topic_key))
        if description:
            return description
    if group == 'Кино и сериалы' or group.startswith('Кинозалы'):
        for pattern, description in FILM_TOPICS:
            if re.search(pattern, name, re.I):
                return description
        if group == 'Кинозалы Antenna':
            return 'Тематическая подборка фильмов Antenna.'
        if group == 'Кинозалы Kinowalk':
            return 'Киноэфир из подборки Kinowalk.'
        if group == 'Кинозалы Catcast':
            return 'Киноэфир на Catcast.'
        if group == 'Кинозалы Rutube':
            return 'Прямой эфир в подборке Rutube.'
        if group == 'Кинозалы':
            return 'Тематическая подборка фильмов и сериалов.'
    return GROUP_DESCRIPTIONS.get(group, 'Прямой эфир.')


def schedule_for_catalog(guide_path):
    """Export only timing and title, in epoch seconds."""
    schedule = {}
    if not guide_path.is_file():
        return schedule
    with gzip.open(guide_path) as source:
        events = ET.iterparse(source, events=('start', 'end'))
        _, root = next(events)
        for event, node in events:
            if event != 'end' or node.tag not in ('channel', 'programme'):
                continue
            if node.tag == 'programme':
                try:
                    start, stop = (int(datetime.strptime(node.attrib[key], '%Y%m%d%H%M%S %z').timestamp())
                                   for key in ('start', 'stop'))
                    title = node.findtext('title', '').strip()
                    if title and start < stop:
                        schedule.setdefault(node.attrib['channel'], []).append((start, stop, title))
                except (KeyError, ValueError):
                    pass
            root.remove(node)
    return {cid: sorted(set(events)) for cid, events in schedule.items()}
