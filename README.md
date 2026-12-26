# ТВ с телегидом и резервными потоками

Для плеера нужна одна ссылка [tv.m3u](https://disbag.github.io/tvguide/tv.m3u). Адрес [телегида XMLTV](https://disbag.github.io/tvguide/guide.xml.gz) уже указан в заголовке. В [отчёте](https://disbag.github.io/tvguide/report.json) указаны разрешение, источники и проверенные резервные адреса.

В M3U у каждого канала есть категория. Одинаковые русские и английские категории объединены. Каналы с программой идут первыми, затем идут каналы без телегида. Для федеральных каналов выбирается московский эфир. Версии со сдвигом времени и региональные копии исключаются также из резервов. Самостоятельные местные каналы сохраняются. Резерв выбирается при следующей успешной сборке. Плеер получает замену после обновления M3U. Во время просмотра статический плейлист сам не переключается.

## Сборка

Нужны Python 3.10+ и FFmpeg с поддержкой HLS и DASH.

```sh
python3 full.py --refresh --base-url https://disbag.github.io/tvguide --previous-report snapshot/report.json
```

В каталоге `out/full` появятся `tv.m3u`, `guide.xml.gz`, `report.json`, локальный каталог и отчёт с поиском. Без `--base-url` используется локальный путь к EPG. Ключ `--resume` позволяет продолжить проверку с результатами за последний час. Ключ `--render` собирает файлы по сохранённым проверкам без загрузки эфира.

Ежедневно в 04:17 UTC GitHub Actions проверяет источники из сети GitHub. Если осталось меньше 75% каналов или недоступны Первый, Матч ТВ, СТС либо РЕН ТВ, на Pages сохраняется предыдущая версия. Параметр `publish_snapshot` публикует готовые файлы из `snapshot` после проверки из домашней сети.

## Источники и ограничения

Восемь списков дают [ngrch](https://ngrch.github.io/iptv/ru_full.m3u), [Open TV Atlas](https://iman-py.github.io/open-tv-atlas/playlists/rus/all.m3u), [iptv-org по стране](https://iptv-org.github.io/iptv/countries/ru.m3u) и [по языку](https://iptv-org.github.io/iptv/languages/rus.m3u), [m3u.su](https://m3u.su/tru), [Free-TV](https://github.com/Free-TV/IPTV), [IPTV-Global](https://github.com/Televison/IPTV-Global) и [RUSSIA_TV](https://github.com/boxer180/RUSSIA_TV). Для сопоставления названий используются [iptv-org/database](https://github.com/iptv-org/database) и [EPG Lite](https://iptvx.one/EPG_LITE).

FFmpeg проверяет декодирование видео и наличие звука. Проверка не гарантирует отсутствия заглушек и доступности в другом регионе. Разные домены могут обслуживаться одним поставщиком. Музыкальные и радиоканалы фильтруются по метаданным.
