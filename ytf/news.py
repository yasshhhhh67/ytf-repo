"""Fresh headlines from allow-listed tech/AI news feeds (config/feeds.json), so topics track what is happening now.

Feeds only hold their last few days, so every fetch is merged into an archive (data/headlines.json, 35 days).
The worker refreshes it every few hours, which lets topic picking look back up to a month.
Headlines about the same story are grouped; stories covered by more outlets (and newer ones) rank first.
Only items whose article URL is on the research allowlist are kept, so the research step can fetch the real story."""
import html, re, time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

import requests
from rapidfuzz import fuzz

from .common import DATA, UA, config, log, read_json, write_json

ATOM = '{http://www.w3.org/2005/Atom}'
KINDS = {'latest_news': 'Tech News', 'tech_update': 'Tech Update', 'ai_update': 'AI Update',
         'leak': 'Leak', 'new_problem': 'New Problem'}
ARCHIVE = DATA / 'headlines.json'
KEEP_DAYS = 35
_STOP = set('the a an of in on to for and or is are its it why how what now new your you with by from at as be their '
            'that this was has have will can just after more than into about out says said could may might over its '
            'here get gets got all not but first finally report reportedly'.split())


def words(t):
    return {w for w in re.findall(r'[a-z0-9]+', t.lower()) if w not in _STOP and len(w) > 2}


def _date(s):
    if not s:
        return None
    s = s.strip()
    try:
        d = parsedate_to_datetime(s)
    except (TypeError, ValueError):
        try:
            d = datetime.fromisoformat(s.replace('Z', '+00:00'))
        except ValueError:
            return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def _clean(s, n=240):
    s = html.unescape(re.sub(r'<[^>]+>', ' ', s or ''))
    return re.sub(r'\s+', ' ', s).strip()[:n]


def _text(el, *names):
    for n in names:
        x = el.find(n)
        if x is not None and (x.text or '').strip():
            return x.text
    return ''


def parse(xml_bytes):
    root = ET.fromstring(xml_bytes)
    out = []
    for it in root.iter('item'):                                         # RSS 2.0
        out.append({'title': _clean(_text(it, 'title'), 200), 'url': _text(it, 'link').strip(),
                    'published': _date(_text(it, 'pubDate', '{http://purl.org/dc/elements/1.1/}date')),
                    'summary': _clean(_text(it, 'description'))})
    for e in root.iter(ATOM + 'entry'):                                  # Atom
        link = next((l.get('href') for l in e.findall(ATOM + 'link') if l.get('rel') in (None, 'alternate')), '')
        out.append({'title': _clean(_text(e, ATOM + 'title'), 200), 'url': (link or '').strip(),
                    'published': _date(_text(e, ATOM + 'published', ATOM + 'updated')),
                    'summary': _clean(_text(e, ATOM + 'summary', ATOM + 'content'))})
    return [x for x in out if x['title'] and x['url'].startswith('http')]


def _key(url):
    return url.split('?')[0].split('#')[0].rstrip('/').lower()


def collect(max_age_s=3600):
    """Fetch every feed into the archive (skipped if refreshed within max_age_s). Returns the archive. Never raises."""
    from .research import tier
    arc = read_json(ARCHIVE, None) or {'fetched': 0, 'items': {}}
    if time.time() - arc['fetched'] < max_age_s:
        return arc
    cut = datetime.now(timezone.utc) - timedelta(days=KEEP_DAYS)
    added = 0
    for f in config('feeds.json')['feeds']:
        try:
            r = requests.get(f['url'], headers={'User-Agent': UA}, timeout=20)
            r.raise_for_status()
            got = parse(r.content[:4_000_000])
        except Exception as e:  # noqa: BLE001 - one broken feed must not stop the others
            log('feed failed', url=f['url'], err=str(e)[:120]); continue
        for x in got:
            k = _key(x['url'])
            if not x['published'] or x['published'] < cut or tier(x['url']) is None or k in arc['items']:
                continue
            arc['items'][k] = {**x, 'published': x['published'].isoformat(), 'feed': f['name'], 'area': f['area']}
            added += 1
    arc['items'] = {k: v for k, v in arc['items'].items() if datetime.fromisoformat(v['published']) >= cut}
    arc['fetched'] = time.time()
    write_json(ARCHIVE, arc)
    log('headlines collected', added=added, archive=len(arc['items']))
    return arc


def _same_story(a, b):
    shared = len(a['_w'] & b['_w'])
    return shared >= 3 or (shared >= 2 and fuzz.token_set_ratio(a['title'].lower(), b['title'].lower()) >= 60)


def headlines(max_age_days=7, skip_urls=(), limit=160, per_story=3):
    """Recent headlines grouped by story, best stories first (more outlets, then newer). Each item gets
    'outlets' (how many outlets covered its story) and 'story' (group number). Never raises."""
    now = datetime.now(timezone.utc)
    cut = now - timedelta(days=max_age_days)
    skip = {_key(u) for u in skip_urls}
    items = []
    for k, x in collect()['items'].items():
        d = datetime.fromisoformat(x['published'])
        if d >= cut and k not in skip:
            items.append({**x, 'published': d, '_w': words(x['title'])})
    items.sort(key=lambda x: x['published'], reverse=True)
    stories = []
    for x in items:
        st = next((s for s in stories if _same_story(s[0], x)), None)
        if st is None:
            stories.append([x])
        elif all(fuzz.token_set_ratio(x['title'].lower(), y['title'].lower()) < 90 for y in st):
            st.append(x)
    def score(s):
        outlets = len({y['feed'] for y in s})
        age = (now - s[0]['published']).total_seconds() / 86400
        return min(outlets, 6) * 2 + 4 * max(0.0, 1 - age / max_age_days)
    stories.sort(key=score, reverse=True)
    out = []
    for n, s in enumerate(stories):
        outlets = len({y['feed'] for y in s})
        picked, feeds = [], set()
        for y in s:                                  # different outlets first, so research gets several sources
            if y['feed'] not in feeds and len(picked) < per_story:
                picked.append(y); feeds.add(y['feed'])
        for y in picked:
            out.append({k: v for k, v in y.items() if k != '_w'} | {'outlets': outlets, 'story': n})
        if len(out) >= limit:
            break
    log('headlines', items=len(items), stories=len(stories), returned=len(out))
    return out[:limit]
