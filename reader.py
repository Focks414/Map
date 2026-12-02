#!/usr/bin/env python3
"""Читает публичные Telegram-каналы и записывает targets.json для map.html.
Только стандартная библиотека Python. Запускается по расписанию через GitHub Actions."""
import html as htmllib
import json
import math
import re
import sys
import time
import urllib.request
from datetime import datetime

# ===================== НАСТРОЙКИ =====================
CHANNELS = ['vinnytsamonitor']             # имена каналов без @ (можно несколько через запятую)
TTL_MIN = 25                               # сколько минут цель живёт на карте после сообщения
SPEED_KMH = {'jet': 500, 'default': 180}   # скорость: реактивный шахед / обычный
APPROX_KM = 60                             # если в сообщении нет позиции: на сколько км от города ставить цель
DEFAULT_FROM_BEARING = 180                 # и в какую сторону от города (180 = к югу от него) — это заглушка
MAP_FILE = 'map.html'                      # отсюда берутся координаты областей и городов
OUT_FILE = 'targets.json'
BASES = ['https://t.me/s/', 'https://telegram.me/s/']   # если один адрес не открывается, пробуем второй
KEYWORDS = ['шахед', 'бпла', 'дрон', 'герань', 'гербер']
# =====================================================

# Доп. формы слов, которые простое правило не ловит: название -> основы
EXTRA = {
    'Київ': ['києв'], 'Харків': ['харков'], 'Львів': ['львов'], 'Чернігів': ['чернігов'], 'Миколаїв': ['миколаєв'],
    'Кривий Ріг': ['кривого рог', 'кривому рог', 'кривим рог'], 'Тернопіль': ['тернопол'],
    'Вінницька': ['вінниччин'], 'Київська': ['київщин'], 'Харківська': ['харківщин'], 'Львівська': ['львівщин'],
    'Чернігівська': ['чернігівщин'], 'Миколаївська': ['миколаївщин'], 'Одеська': ['одещин'],
    'Дніпропетровська': ['дніпропетровщин'], 'Донецька': ['донеччин'], 'Луганська': ['луганщин'],
    'Херсонська': ['херсонщин'], 'Полтавська': ['полтавщин'], 'Сумська': ['сумщин'], 'Рівненська': ['рівненщин'],
    'Волинська': ['волин'], 'Житомирська': ['житомирщин'], 'Хмельницька': ['хмельниччин'],
    'Тернопільська': ['тернопільщин'], 'Івано-Франківська': ['прикарпатт', 'івано-франківщин'],
    'Закарпатська': ['закарпатт'], 'Чернівецька': ['буковин', 'чернівеччин'], 'Черкаська': ['черкащин'],
    'Кіровоградська': ['кіровоградщин'], 'АР Крим': ['крим'],
}
# Короткие названия, которые нельзя искать по началу слова (слишком много ложных совпадений)
EXACT = {'Суми': ['суми', 'сумах'], 'Рівне': ['рівне', 'рівного', 'рівному', 'рівним']}

DEST_A = re.compile(r'(?:курс\w*|напрямк\w*|прямує\w*|прямують|рухає\w*|рухаю\w*|летить|летять)\s+(?:(?:на|до|у|в)\s+)?$')
DEST_B = re.compile(r'(?:шахед\w*|бпла|дрон\w*)\s+(?:на|до)\s+$')
POS = re.compile(r'(?:район\w*|біля|поблизу|над|через|пролітає|пролетів|пролетіли|пролітають)\s+(?:(?:міста|смт|села)\s+)?$')
FROM = re.compile(r'(?:\bз|\bіз|\bзі|\bвід)\s+(?:боку\s+)?$')


# ---------- география ----------
def dist_km(la1, lo1, la2, lo2):
    dy = (la2 - la1) * 111
    dx = (lo2 - lo1) * 111 * math.cos(math.radians((la1 + la2) / 2))
    return math.hypot(dx, dy)


def bearing(la1, lo1, la2, lo2):
    dy = (la2 - la1) * 111
    dx = (lo2 - lo1) * 111 * math.cos(math.radians((la1 + la2) / 2))
    return math.degrees(math.atan2(dx, dy)) % 360


def move(lat, lng, heading, km):
    rad = math.radians(heading)
    return (lat + math.cos(rad) * km / 111,
            lng + math.sin(rad) * km / (111 * math.cos(math.radians(lat))))


def position(t, now):
    """Где цель в момент now (летит по курсу и останавливается в пункте назначения)."""
    km = t['speed'] * max(0, now - t['t0']) / 3600
    if t.get('dest'):
        km = min(km, dist_km(t['lat'], t['lng'], t['dest']['lat'], t['dest']['lng']))
    return move(t['lat'], t['lng'], t['heading'], km)


# ---------- места из map.html ----------
def load_registry():
    src = open(MAP_FILE, encoding='utf-8').read()

    def grab(name):
        m = re.search(r'const %s = (\[.*?\n\]);' % name, src, re.S)
        return json.loads(m.group(1).replace("'", '"'))

    reg = []   # (основа слова, точное ли слово, название, широта, долгота)
    for name, lat, lng, *_ in grab('OBLASTS') + grab('CITIES'):
        if name in EXACT:
            reg += [(w, True, name, lat, lng) for w in EXACT[name]]
            continue
        n = name.lower()
        base = n[:-1] if n[-1] in 'аяьйиіоеую' and len(n) > 4 else n
        reg.append((base, False, name, lat, lng))
        reg += [(st, False, name, lat, lng) for st in EXTRA.get(name, [])]
    reg.sort(key=lambda r: -len(r[0]))   # длинные основы первыми: «вінницьк» раньше «вінниц»
    return reg


def find_places(text, reg):
    low = text.lower()
    taken, found = [], []
    for stem, exact, name, lat, lng in reg:
        pat = r'(?<![а-яіїєґ])' + re.escape(stem) + (r'(?![а-яіїєґ])' if exact else '')
        for m in re.finditer(pat, low):
            s, e = m.start(), m.end()
            if any(s < te and e > ts for ts, te in taken):
                continue
            taken.append((s, e))
            found.append((s, name, lat, lng))
    return sorted(found)


def compass(low):
    m = re.search(r'(північн\w*|південн\w*)[\s-]+(схід|захід|східн\w*|західн\w*)', low)
    if m:
        ns = 0 if m.group(1).startswith('північ') else 180
        ew = 90 if m.group(2).startswith(('схід', 'східн')) else 270
        return {(0, 90): 45, (0, 270): 315, (180, 90): 135, (180, 270): 225}[(ns, ew)]
    m = re.search(r'(?:курс\w*|напрямк\w*|на)\s+(північ\w*|південь|південн\w*|схід|східн\w*|захід|західн\w*)', low)
    if m:
        w = m.group(1)
        return 0 if w.startswith('північ') else 180 if w.startswith('півден') else 90 if w.startswith(('схід', 'східн')) else 270
    return None


# ---------- разбор поста ----------
def analyze(text, reg):
    low = text.lower()
    if not any(k in low for k in KEYWORDS):
        return None
    info = {'dest': None, 'pos': None, 'from': None, 'loose': None}
    for s, name, lat, lng in find_places(text, reg):
        prefix = low[max(0, s - 40):s]
        if DEST_A.search(prefix) or DEST_B.search(prefix):
            role = 'dest'
        elif POS.search(prefix):
            role = 'pos'
        elif FROM.search(prefix):
            role = 'from'
        else:
            role = 'loose' if info['loose'] is None else None
        if role:
            info[role] = (name, lat, lng)
    jet = 'реактивн' in low
    info['compass'] = compass(low)
    info['label'] = 'Реактивний Шахед' if jet else ('Шахед' if 'шахед' in low else 'БпЛА')
    info['speed'] = SPEED_KMH['jet' if jet else 'default']
    return info


def build_targets(channel, posts, now, reg):
    cutoff = now - TTL_MIN * 60
    active = {}
    for p in posts:                       # от старых к новым: новый пост с тем же пунктом обновляет цель
        if p['t'] < cutoff:
            continue
        info = analyze(p['text'], reg)
        if not info:
            continue
        dest, pos, frm, loose = info['dest'], info['pos'], info['from'], info['loose']
        key = dest[0] if dest else (pos[0] if pos else None)
        if key is None:
            continue
        prev = active.get(key)
        approx = False
        if pos:
            start = pos[1:]
        elif prev:
            start, approx = position(prev, p['t']), prev['approx']
        elif frm:
            start, approx = frm[1:], True
        elif loose and loose[0] != key:
            start, approx = loose[1:], True
        elif dest:
            start, approx = move(dest[1], dest[2], DEFAULT_FROM_BEARING, APPROX_KM), True
        else:
            continue
        heading = None
        if dest and dist_km(start[0], start[1], dest[1], dest[2]) > 2:
            heading = bearing(start[0], start[1], dest[1], dest[2])
        if heading is None:
            heading = info['compass']
        if heading is None and prev:
            heading = prev['heading']
        if heading is None:
            continue
        ttl = TTL_MIN * 60
        if dest:
            ttl = min(ttl, dist_km(start[0], start[1], dest[1], dest[2]) / info['speed'] * 3600 + 180)
        lines = (['Курс на: ' + dest[0]] if dest else []) + [('Позиція приблизна · ' if approx else '') + 'джерело @' + channel]
        active[key] = {
            'id': '%s:%s' % (channel, key), 'lat': round(start[0], 4), 'lng': round(start[1], 4),
            'heading': round(heading), 'speed': info['speed'], 't0': int(p['t']), 'expires': int(p['t'] + ttl),
            'label': info['label'], 'approx': approx, 'note': '\n'.join(lines),
            'dest': {'lat': dest[1], 'lng': dest[2]} if dest else None,
        }
    return [t for t in active.values() if t['expires'] > now]


# ---------- Telegram ----------
def fetch(channel):
    last = None
    for base in BASES:
        try:
            req = urllib.request.Request(base + channel, headers={'User-Agent': 'Mozilla/5.0 (compatible; map-reader)'})
            with urllib.request.urlopen(req, timeout=20) as r:
                return r.read().decode('utf-8', 'replace')
        except Exception as e:
            last = e
    raise RuntimeError('не удалось открыть канал %s: %s' % (channel, last))


def parse_posts(page):
    posts = []
    for chunk in page.split('data-post="')[1:]:
        m = re.search(r'class="tgme_widget_message_text js-message_text[^"]*"[^>]*>(.*?)</div>', chunk, re.S)
        d = re.search(r'<time[^>]*datetime="([^"]+)"', chunk)
        if not (m and d):
            continue
        text = re.sub(r'<br\s*/?>', '\n', m.group(1))
        text = htmllib.unescape(re.sub(r'<[^>]+>', '', text)).strip()
        posts.append({'t': datetime.fromisoformat(d.group(1)).timestamp(), 'text': text})
    return sorted(posts, key=lambda p: p['t'])


def main():
    now = time.time()
    reg = load_registry()
    targets, opened = [], 0
    for ch in CHANNELS:
        try:
            targets += build_targets(ch, parse_posts(fetch(ch)), now, reg)
            opened += 1
        except Exception as e:
            print('Помилка:', ch, e, file=sys.stderr)
    if not opened:                        # ничего не открылось: старый файл не трогаем (цели сами исчезнут по expires)
        sys.exit(1)
    out = [{k: v for k, v in t.items() if k != 'approx'} for t in targets]
    with open(OUT_FILE, 'w', encoding='utf-8') as f:
        json.dump(out, f, ensure_ascii=False, indent=1)
    print('Цілей на карті:', len(out))


if __name__ == '__main__':
    main()
