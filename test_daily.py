import gzip
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

import build
import daily
import full
from resilience import Unavailable, fetch

BASE = 'https://disbag.github.io/tvguide'


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.old = daily.report((daily.SNAPSHOT/'report.json').read_bytes())
        self.rows = self.old['channels']
        self.m3u = (daily.SNAPSHOT/'tv.m3u').read_bytes()

    @patch('resilience.time.sleep')
    @patch('build.read_source', side_effect=TimeoutError)
    def test_limit(self, read, sleep):
        with self.assertRaises(Unavailable):
            fetch('test', 'url', 100)
        self.assertEqual(read.call_count, 2)
        sleep.assert_called_once()

    @patch('build.read_source', side_effect=HTTPError('url', 404, '', {}, None))
    def test_no_retry_on_404(self, read):
        with self.assertRaises(Unavailable):
            fetch('test', 'url', 100)
        read.assert_called_once()

    def test_invalid_previous(self):
        with self.assertRaises(ValueError):
            daily.report(b'{"channels":{}}')
        with self.assertRaises(ValueError):
            daily.old_channels(self.m3u[:-1000], self.rows)

    def test_unrelated_new_ids_cannot_mask_loss(self):
        replaced = {(str(i) if i > 300 and k not in daily.REQUIRED else k): v
                    for i, (k, v) in enumerate(self.rows.items())}
        self.assertTrue(daily.issues(replaced, self.rows, self.rows))

    def test_full(self):
        for name in ('report.json', 'tv.m3u', 'guide.xml.gz'):
            shutil.copyfile(daily.SNAPSHOT/name, self.root/name)
        shutil.copytree(build.ROOT/'logos', self.root/'logos')
        with patch.object(full, 'OUT', self.root):
            self.assertEqual(daily.stage(BASE, self.old, self.rows, self.root/'public'), 'full')

    def test_missing_logo_still_publishes_all_streams(self):
        for name in ('report.json', 'tv.m3u', 'guide.xml.gz'):
            shutil.copyfile(daily.SNAPSHOT/name, self.root/name)
        shutil.copytree(build.ROOT/'logos', self.root/'logos')
        attrs, _, _, _ = next(build.parse_m3u(self.m3u.decode(), 'test'))
        path = self.root/'tv.m3u'
        path.write_text(path.read_text().replace('tvg-logo="'+attrs['tvg-logo']+'"',
                                                 'tvg-logo=""', 1))
        with patch.object(full, 'OUT', self.root), patch.object(daily, 'event') as notify:
            self.assertEqual(daily.stage(BASE, self.old, self.rows, self.root/'public'), 'full')
        self.assertIn('pervy', notify.call_args_list[0].args[0])

    def test_teleshop_alias_and_mislabeled_stream(self):
        shop = build.Stream('https://example.com/shop.m3u8', 'a')
        news = build.Stream('https://example.com/news.m3u8', 'b')
        rows = [({}, 'Another name', 'Lifestyle;Shop', shop),
                ({}, 'Unknown name', 'General', shop),
                ({}, 'Leomax 24-HD', '', news),
                ({}, 'Magnat News', 'News', build.Stream('https://example.com/tv.m3u8', 'b'))]
        self.assertEqual(full.filter_channels(rows), rows[-1:])

    def test_religious_and_solovyov_filter(self):
        for name, group in [('Спас', 'Основные'), ('Соловьёв Live', 'Другие'),
                            ('Solovyov Live (1080p)', 'News'), ('City Eden TV', 'General;Religious')]:
            self.assertTrue(full.excluded_channel(name, group))
        self.assertFalse(full.excluded_channel('Союзный', 'Новостные'))
        self.assertFalse(full.excluded_channel('Союзмультфильмы', 'Детские'))

    def test_music_manifest_checks_video_without_reading_segments(self):
        master = 'https://example.com/master.m3u8'
        with patch.object(full, 'read_manifest', side_effect=[
            '#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=2000000,RESOLUTION=1280x720\nvideo.m3u8',
            '#EXTM3U\n#EXTINF:4,\nsegment.ts',
        ]) as read:
            self.assertEqual(full.check_music_manifest(master), (720, 1280, 'hls-manifest'))
            self.assertEqual([call.args[0] for call in read.call_args_list],
                             [master, 'https://example.com/video.m3u8'])
        self.assertTrue(full.is_radio('Hit FM', 'Music'))
        self.assertFalse(full.is_radio('Шансон ТВ', 'Music'))

    def test_country_and_duma_filter(self):
        self.assertTrue(full.excluded_channel('Дума ТВ', 'Новостные'))
        self.assertTrue(full.excluded_channel('Inter+', 'Основные', 'InterPlus.ua@HD'))
        self.assertTrue(full.excluded_channel('FREEDOM', 'Новостные', 'ua-tv'))
        self.assertFalse(full.excluded_channel('11 канал', 'Региональные', '11kanal'))
        self.assertFalse(full.excluded_channel('Пёс', 'Кино и сериалы', 'pes-ua'))

    def test_confessional_and_radio_aliases_stay_filtered(self):
        for name in ('ТБВ', 'TBV HD', 'Радость моя', 'Царьград'):
            self.assertTrue(full.excluded_channel(name, 'Other'))
        for name in ('Вести ФМ', 'Vesti FM', 'Govorit Moskva', 'Говорит Москва'):
            self.assertTrue(full.is_radio(name, 'News'), name)

    def test_missing_match(self):
        candidate = dict(self.rows)
        del candidate['match-tv']
        (self.root/'report.json').write_text(json.dumps({'channels': candidate}))
        with patch.object(full, 'OUT', self.root), patch.object(full, 'CACHE', self.root), \
                patch.object(build, 'read_source', return_value=self.m3u):
            xml = gzip.decompress((daily.SNAPSHOT/'guide.xml.gz').read_bytes())
            xml = re.sub(rb'stop="\d{14}', b'stop="20991231235959', xml)
            (self.root/'guide.gz').write_bytes(gzip.compress(xml))
            target = self.root/'public'
            self.assertEqual(daily.stage(BASE, self.old, self.rows, target), 'guide')
            doc = daily.report((target/'report.json').read_bytes())
            self.assertEqual(doc['utc'], self.old['utc'])
            self.assertEqual({k: {field: value for field, value in row.items() if field != 'logo'}
                              for k, row in doc['channels'].items()},
                         {k: {field: value for field, value in row.items() if field != 'logo'}
                          for k, row in self.rows.items()})
            self.assertIn('guide_utc', doc)

    def test_skip_external_failure_only(self):
        output = self.root/'output'
        with patch.dict(os.environ, PAGES_URL=BASE, GITHUB_OUTPUT=str(output)):
            with patch.object(daily, 'run', side_effect=Unavailable('XMLTV')):
                daily.main()
            with patch.object(daily, 'run', side_effect=RuntimeError('bug')):
                with self.assertRaises(RuntimeError):
                    daily.main()
        self.assertEqual(output.read_text(), 'mode=skip\n')

    def test_antenna_epg_page_and_time_binding(self):
        import epg_extra
        page = 'https://antenna-tv.com/ru/channel/antenna-test'
        now = daily.datetime.fromisoformat('2026-12-28T07:00:00+00:00')
        matching = {'@type': 'BroadcastEvent', 'name': 'Program',
                    'startDate': '2026-12-28T10:00:00+03:00', 'endDate': '2026-12-28T11:00:00+03:00',
                    'publishedOn': {'@id': page+'#service'}}
        other = dict(matching, name='Other', publishedOn={'@id': page+'2#service'})
        payload = json.dumps({'@graph': [matching, matching, other]}).encode()
        html = b'<script type="application/ld+json">'+payload+b'</script>'
        events = epg_extra.fresh_events(epg_extra.antenna_events(html, page), now)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0][0].isoformat(), '2026-12-28T07:00:00+00:00')

    def test_bad_guide(self):
        with patch.object(full, 'CACHE', self.root):
            for data in (b'broken', gzip.compress(b'<tv/>')):
                (self.root/'guide.gz').write_bytes(data)
                with self.assertRaises(Unavailable):
                    full.current_guide([], daily.datetime.now(daily.timezone.utc))


if __name__ == '__main__':
    unittest.main()
