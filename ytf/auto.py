"""Automatic schedule: one Short every day at 21:00 IST and one long video on the 7th of each month at 21:00 IST.

The worker loop (ytf worker) keeps the next slots filled: it picks a topic from real headlines of the last few days
(latest news, tech updates, AI updates, new problems; see ytf/news.py and config/feeds.json), produces the video (uploaded PRIVATE),
then sends an approval card to Telegram. Nothing becomes public without approval: the bot (ytf bot) handles the
Approve / Reject buttons and schedules approved videos with YouTube's publishAt for their slot.
State lives in data/schedule.json, guarded by a file lock because the worker and the bot both update it."""
import fcntl, json, os, subprocess, sys, time
from pathlib import Path
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

from rapidfuzz import fuzz

from . import llm, news
from .common import DATA, PROJECTS, log, read_json, slug, telegram, write_json

IST = timezone(timedelta(hours=5, minutes=30))
SLOT_TIME = (21, 0)                               # 9:00 PM IST
LONG_DAY = 7                                      # long video on the 7th
LEAD = {'short': timedelta(hours=33), 'long': timedelta(days=6)}
RETRIES = 3
STATE = DATA / 'schedule.json'
LOCK = DATA / 'schedule.lock'


# ---------------- state ----------------
@contextmanager
def state():
    """Read-modify-write the schedule under an exclusive lock."""
    LOCK.touch(exist_ok=True)
    with open(LOCK) as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        st = read_json(STATE, None) or {'slots': {}, 'topics': {'short': [], 'long': []}, 'used': [], 'paused': False,
                                         'stats': {'approved_in_a_row': 0}, 'tg_offset': 0}
        yield st
        write_json(STATE, st)


def slot_key(dt):
    return dt.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def ist(dt_key):
    return datetime.strptime(dt_key, '%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=timezone.utc).astimezone(IST)


def upcoming_slots(now):
    """Slots whose production window is open: Shorts for the next 2 days, the long video for the next 7th."""
    out = []
    today = now.astimezone(IST).date()
    for d in range(0, 3):
        day = today + timedelta(days=d)
        t = datetime(day.year, day.month, day.day, *SLOT_TIME, tzinfo=IST)
        if t > now and t - LEAD['short'] <= now:
            out.append(('short', t))
    for m in range(0, 2):
        y, mo = today.year + (today.month - 1 + m) // 12, (today.month - 1 + m) % 12 + 1
        t = datetime(y, mo, LONG_DAY, *SLOT_TIME, tzinfo=IST)
        if t > now and t - LEAD['long'] <= now:
            out.append(('long', t))
    return sorted(out, key=lambda x: x[1])


# ---------------- topics ----------------
TOPICS_SCHEMA = {'type': 'object', 'additionalProperties': False, 'required': ['topics'],
                 'properties': {'topics': {'type': 'array', 'minItems': 5, 'maxItems': 25, 'items': {
                     'type': 'string', 'minLength': 15, 'maxLength': 140}}}}


NEWS_SCHEMA = {'type': 'object', 'additionalProperties': False, 'required': ['topics'],
               'properties': {'topics': {'type': 'array', 'minItems': 1, 'maxItems': 10, 'items': {
                   'type': 'object', 'additionalProperties': False, 'required': ['topic', 'kind', 'headlines', 'why_now'],
                   'properties': {'topic': {'type': 'string', 'minLength': 15, 'maxLength': 140},
                                  'kind': {'enum': list(news.KINDS)},
                                  'headlines': {'type': 'array', 'minItems': 1, 'maxItems': 3,
                                                'items': {'type': 'string', 'pattern': '^H[0-9]{1,3}$'}},
                                  'why_now': {'type': 'string', 'maxLength': 200}}}}}}
NEWS_AGE = {'short': 7, 'long': 30}               # headline window (days) when picking topics (newer ranks higher)
NEWS_TTL = {'short': timedelta(hours=48), 'long': timedelta(days=8)}   # a queued news topic goes stale after this
QUEUE = {'short': 2, 'long': 1}                   # keep news queues short so topics are fresh when produced


def _expire_stale(st, fmt, now):
    meta = st.setdefault('topic_meta', {})
    keep = []
    for t in st['topics'][fmt]:
        m = meta.get(t)
        if m and now - datetime.fromisoformat(m['added']) > NEWS_TTL[fmt]:
            meta.pop(t, None); log('stale news topic dropped', topic=t)
        else:
            keep.append(t)
    st['topics'][fmt] = keep


def refill_topics(st, fmt, want=None):
    """Queue topics taken from real headlines of the last few days (latest news, tech updates, AI updates, new
    problems). Falls back to evergreen explainers only when the feeds give too little to work with."""
    now = datetime.now(timezone.utc)
    _expire_stale(st, fmt, now)
    want = QUEUE[fmt] if want is None else want
    meta = st.setdefault('topic_meta', {})
    if sum(t in meta for t in st['topics'][fmt]) < want:        # older evergreen leftovers don't count
        heads = news.headlines(NEWS_AGE[fmt], skip_urls=st.setdefault('used_urls', []))
        if len(heads) >= 8:
            try:
                _refill_news(st, fmt, heads, now)
            except llm.LLMError as e:
                log('news topics failed', err=str(e)[:200])
        if len(st['topics'][fmt]) < want:
            log('news gave too few topics; using evergreen', format=fmt, headlines=len(heads))
            _refill_evergreen(st, fmt, want)
    manual = st.get('manual', [])                                # /add topics first, then news, evergreen as backup
    st['topics'][fmt].sort(key=lambda t: 0 if t in manual else 1 if t in meta else 2)
    log('topics refilled', format=fmt, queued=len(st['topics'][fmt]), news=sum(t in meta for t in st['topics'][fmt]))


def _matches(topic, heads, ids):
    """True when the topic shares a key word with every headline it cites (catches a wrong headline id)."""
    return all(0 < i <= len(heads) and news.words(topic) & news.words(heads[i - 1]['title'] + ' ' + heads[i - 1]['summary'])
               for i in ids)


def _refill_news(st, fmt, heads, now):
    have = st['topics'][fmt]; used = st['used']; meta = st['topic_meta']
    listing = '\n'.join((f'\nSTORY {h["story"] + 1} (covered by {h["outlets"]} outlet{"s" if h["outlets"] > 1 else ""})\n'
                         if i == 0 or h['story'] != heads[i - 1]['story'] else '')
                        + f'H{i + 1} [{h["published"]:%d %b}] ({h["feed"]}) {h["title"]}'
                        + (f' :: {h["summary"][:150]}' if h['summary'] else '') for i, h in enumerate(heads))
    kind = ('45-second YouTube Shorts: ONE specific story each, told so a viewer instantly gets what happened and why it matters'
            if fmt == 'short' else '7-9 minute explainer videos: the biggest story of the past month, explained in depth '
                                   '(what happened, how the technology behind it works, what it changes)')
    r = llm.complete_json(f'news_topics_{fmt}', f"""Today is {now.astimezone(IST):%A %d %B %Y}. Below are REAL headlines
from the last {NEWS_AGE[fmt]} days, grouped by story, the most widely covered and newest stories first.
Pick up to 8 stories for {kind}, for the channel "Future Mechanism" (AI & technology explained simply for a curious
international audience). Think like a tech news channel: what are people talking about right now?

Use a mix of these kinds:
- latest_news: a big tech event that just happened (a launch, a keynote, a CEO's announcement, a deal, a ban, a shutdown)
- tech_update: a new phone, chip, device, feature, price change, or change to apps/services people use
- ai_update: a new AI model (including open models like Qwen, Llama, DeepSeek, Gemma), AI feature, AI rule or research result
- leak: a credible leak or rumour about an upcoming product (e.g. iPhone 18, Galaxy, new GPUs), reported by a known outlet
- new_problem: a new problem people face (a named vulnerability/CVE, a hack or data breach, a scam, a shortage,
  a price spike, a bug, an AI risk)

Good examples of the kind of story wanted: what Nvidia's CEO announced, a critical CVE in software millions use,
leaked iPhone 18 features, a new open model from Alibaba, a big AI model update.

Pick stories that:
- are specific: a named company, product, model, vulnerability or person's public announcement
- a general viewer would care about, with something real to explain (how it works / why it happened / what changes)
- are NOT reviews, deals, buying guides, how-tos, listicles, opinion columns, or stock-price moves
- are NOT about elections, war, crime victims, deaths, court cases, or anyone's private life
Executives are fine for what they publicly announced, said or decided.
Prefer stories covered by several outlets and the newest stories. Cite 1-3 headline ids from the SAME story, best
article first.

topic: a sharp, concrete phrase naming the actual thing, e.g. "Nvidia's CEO says every factory will need an AI
brain", "iPhone 18 leak: under-screen Face ID", "Alibaba's new Qwen model is free for anyone" or "Why the
Raspberry Pi 5 now costs three times its launch price". Never vague ("The future of AI").
why_now: one line on what is new.
Already done or planned (do NOT repeat the same story): {used[-60:] + have}

Headlines:
{listing}""", NEWS_SCHEMA, check=lambda o: [
        f'topic "{t["topic"]}" does not match the headlines it cites ({t["headlines"]}): cite the right ids'
        for t in o['topics'] if not _matches(t['topic'], heads, [int(h[1:]) for h in t['headlines']])])
    for t in r['topics']:
        ids = [int(h[1:]) - 1 for h in t['headlines'] if 0 < int(h[1:]) <= len(heads)]
        if not ids or not _matches(t['topic'], heads, [i + 1 for i in ids]) or any(fuzz.token_set_ratio(t['topic'].lower(), x.lower()) >= 80 for x in used + have):
            continue
        hs = [heads[i] for i in ids]
        have.append(t['topic'])
        meta[t['topic']] = {'kind': t['kind'], 'why_now': t['why_now'], 'added': now.isoformat(),
                            'published': max(h['published'] for h in hs).strftime('%Y-%m-%d'),
                            'articles': [{'url': h['url'], 'title': h['title'], 'feed': h['feed']} for h in hs]}


def _refill_evergreen(st, fmt, want):
    have = st['topics'][fmt]; used = st['used']
    kind = ('45-second YouTube Shorts: ONE surprising, concrete question each, answerable simply'
            if fmt == 'short' else '7-9 minute explainer videos: a bigger "how does X actually work" question each')
    r = llm.complete_json(f'topics_{fmt}', f"""Suggest 20 topic angles for {kind}, for the channel "Future Mechanism"
(AI & technology explained simply for a curious international audience).
Mix: how AI works, chips and computers, the internet and phones, future technology, robots, everyday tech.
Evergreen (still true in 2 years), explainable with an everyday analogy, factual (no news, no health/finance advice,
no claims about specific living people). Write each as a short phrase, e.g. "Why your phone gets warm when gaming".
Already done or planned (do NOT repeat or closely rephrase): {used[-200:] + have}""", TOPICS_SCHEMA)
    for t in r['topics']:
        if len(have) < want and all(fuzz.token_set_ratio(t.lower(), x.lower()) < 80 for x in used + have):
            have.append(t)


# ---------------- production ----------------
def new_project(fmt, topic, news_meta=None):
    pid = datetime.now(IST).strftime('%Y%m%d') + ('-s-' if fmt == 'short' else '-l-') + slug(topic, 32)
    n, base = 2, pid
    while (PROJECTS / pid).exists():
        pid = f'{base}-{n}'; n += 1
    P = PROJECTS / pid
    for d in ('research', 'script', 'audio', 'render', 'qa', 'publish'):
        (P / d).mkdir(parents=True)
    write_json(P / 'project.json', {'id': pid, 'format': fmt, 'topic': topic, 'parent': None, 'auto': True,
                                    'news': news_meta, 'created': datetime.now(timezone.utc).isoformat()})
    write_json(P / 'state.json', {'done': {}, 'failed': None})
    return pid


def produce(pid):
    """Run the whole pipeline in a child process (keeps the worker small; output goes to the journal)."""
    r = subprocess.run([sys.executable, '-m', 'ytf.cli', 'run', pid], cwd='/srv/ytf/app')
    return r.returncode == 0


def approval_card(fmt, pid, slot_k):
    from .common import cred
    import requests, re
    from pathlib import Path
    P = PROJECTS / pid
    nm = read_json(P / 'project.json').get('news')
    meta = read_json(P / 'publish' / 'metadata.json'); up = read_json(P / 'publish' / 'upload.json'); qa = read_json(P / 'qa' / 'report.json')
    when = ist(slot_k).strftime('%a %d %b, 9:00 PM IST')
    text = (f'🎬 New {"Short" if fmt == "short" else "LONG video"} for {when}\n{meta["title"]}\n'
            + (f'{news.KINDS[nm["kind"]]} from {nm["published"]}: {nm["articles"][0]["url"]}\n' if nm else '')
            + f'Watch (private): https://youtu.be/{up["video_id"]}\n'
            f'{qa["info"]["duration"]:.0f}s · {qa["info"]["claims"]} sourced claims · clarity {qa["info"].get("clarity")}/10\n'
            + (('⚠️ ' + ' / '.join(x[:160] for x in qa['soft'])) if qa['soft'] else '✅ no QA warnings')
            + '\nNothing goes public unless you approve.')
    chat = re.search(r'allowed_chat_id\s*=\s*(-?\d+)', Path('/etc/ytf/config.toml').read_text()).group(1)
    tok = cred('ytf.telegram-token').strip()
    kb = {'inline_keyboard': [[{'text': '✅ Approve', 'callback_data': f'ok:{pid}'[:64]},
                               {'text': '❌ Reject', 'callback_data': f'no:{pid}'[:64]}]]}
    requests.post(f'https://api.telegram.org/bot{tok}/sendMessage', timeout=20,
                  data={'chat_id': chat, 'text': text[:4000], 'reply_markup': json.dumps(kb), 'disable_web_page_preview': 'true'})


def worker_step():
    now = datetime.now(timezone.utc)
    with state() as st:
        if st['paused']:
            return
        # mark slots that passed without an approved video
        for k, s in st['slots'].items():
            if ist(k) <= now and s['status'] in ('producing', 'ready', 'failed', 'rejected'):
                s['status'] = 'missed'
                telegram(f'⏰ Missed slot {ist(k):%a %d %b 9 PM IST}: no approved {s["format"]} (project {s.get("project")}).')
        todo = None
        for fmt, t in upcoming_slots(now):
            k = slot_key(t); s = st['slots'].get(k)
            if s is None or (s['status'] in ('failed', 'rejected') and s.get('attempts', 0) < RETRIES):
                refill_topics(st, fmt)
                if not st['topics'][fmt]:
                    continue
                topic = st['topics'][fmt].pop(0); st['used'].append(topic)
                nm = st.setdefault('topic_meta', {}).pop(topic, None)
                if topic in st.get('manual', []):
                    st['manual'].remove(topic)
                if nm:
                    st.setdefault('used_urls', []).extend(a['url'] for a in nm['articles'])
                    st['used_urls'] = st['used_urls'][-500:]
                pid = new_project(fmt, topic, nm)
                st['slots'][k] = {'format': fmt, 'project': pid, 'status': 'producing', 'topic': topic,
                                  'attempts': (s or {}).get('attempts', 0) + 1}
                todo = (fmt, k, pid); break
    if not todo:
        return
    fmt, k, pid = todo
    pr = read_json(PROJECTS / pid / 'project.json'); nm = pr.get('news')
    telegram(f'🛠 Producing {fmt} for {ist(k):%a %d %b 9 PM IST}: "{pr["topic"]}"'
             + (f'\n{news.KINDS[nm["kind"]]} · {nm["published"]} · {nm["articles"][0]["feed"]}\n{nm["articles"][0]["url"]}' if nm else '\n(evergreen)'))
    ok = produce(pid)
    with state() as st:
        s = st['slots'][k]
        s['status'] = 'ready' if ok else 'failed'
        if ok:
            s['video_id'] = read_json(PROJECTS / pid / 'publish' / 'upload.json')['video_id']
    try:
        cleanup()
    except Exception as e:  # noqa: BLE001
        log('cleanup error', err=str(e)[:200])
    if ok:
        approval_card(fmt, pid, k)
    else:
        err = (read_json(PROJECTS / pid / 'state.json') or {}).get('failed') or {}
        telegram(f'❌ {fmt} for {ist(k):%d %b} failed at "{err.get("stage")}" (attempt {s["attempts"]}/{RETRIES}); '
                 + ('will retry with a new topic.' if s['attempts'] < RETRIES else 'giving up on this slot.'))


def worker():
    log('worker started'); last_clean = 0
    while True:
        try:
            if time.time() - last_clean > 86400:
                cleanup(); last_clean = time.time()
            news.collect(6 * 3600)                         # feeds keep only days; the archive keeps a month
            worker_step()
        except Exception as e:  # noqa: BLE001 - keep the loop alive; report and continue
            log('worker error', err=str(e)[:500])
            telegram(f'⚠️ worker error: {str(e)[:300]}')
        time.sleep(300)


# ---------------- approvals (used by the bot) ----------------
def schedule_publish(pid):
    """Approve: schedule the private video for its slot (or the next free 9 PM slot if that already passed)."""
    sys.path.insert(0, '/srv/ytf/app/tools/phase0')
    from yt_client import youtube
    now = datetime.now(timezone.utc)
    with state() as st:
        k, s = next(((k, s) for k, s in st['slots'].items() if s.get('project') == pid), (None, None))
        if not s:
            return 'unknown project'
        if s['status'] in ('approved', 'scheduled', 'published'):
            return f'already {s["status"]}'
        when = ist(k)
        if when <= now + timedelta(minutes=15):           # late: next 9 PM that has nothing scheduled
            d = now.astimezone(IST).date()
            while True:
                cand = datetime(d.year, d.month, d.day, *SLOT_TIME, tzinfo=IST)
                if cand > now + timedelta(minutes=15) and not any(
                        x['status'] in ('approved', 'scheduled') and x['format'] == s['format'] and ist(kk) == cand
                        for kk, x in st['slots'].items()):
                    when = cand; break
                d += timedelta(days=1)
        yt = youtube(); vid = s['video_id']
        cur = yt.videos().list(part='status', id=vid).execute()['items'][0]['status']
        body = {k2: v for k2, v in cur.items() if k2 in ('embeddable', 'license', 'publicStatsViewable', 'selfDeclaredMadeForKids', 'containsSyntheticMedia')}
        body.update(privacyStatus='private', publishAt=when.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'))
        yt.videos().update(part='status', body={'id': vid, 'status': body}).execute()
        s['status'] = 'scheduled'; s['publish_at'] = slot_key(when)
        st['stats']['approved_in_a_row'] = st['stats'].get('approved_in_a_row', 0) + 1
        return f'scheduled for {when:%a %d %b, %I:%M %p} IST'


def reject(pid):
    with state() as st:
        s = next((s for s in st['slots'].values() if s.get('project') == pid), None)
        if not s:
            return 'unknown project'
        if s['status'] == 'scheduled':
            return 'already scheduled; use /unschedule first'
        s['status'] = 'rejected'; st['stats']['approved_in_a_row'] = 0
        return 'rejected; a replacement will be produced if there is time'


def status_text():
    with state() as st:
        rows = [f'{ist(k):%a %d %b} {s["format"]:5s} {s["status"]:9s} {s.get("topic", "")[:40]}'
                for k, s in sorted(st['slots'].items())[-10:]]
        return ('⏸ PAUSED\n' if st['paused'] else '') + '\n'.join(rows or ['no slots yet']) + \
            f'\nqueue: {len(st["topics"]["short"])} short / {len(st["topics"]["long"])} long topics' + \
            f'\napproved in a row: {st["stats"].get("approved_in_a_row", 0)}'


# ---------------- housekeeping (keep the 1 GB VM and its disk lean) ----------------
def cleanup(verbose=False):
    """Delete what is no longer needed. Uploaded projects: intermediate audio/render files go at once; the master
    video 7 days after its slot (YouTube keeps the published copy). Failed/rejected projects: media after 3 days.
    Scripts, storyboards, QA reports and thumbnails (small) are always kept. Old temp files go after a day."""
    import shutil
    now = time.time(); freed = 0
    def rm(p):
        nonlocal freed
        if p.is_dir():
            freed += sum(f.stat().st_size for f in p.rglob('*') if f.is_file()); shutil.rmtree(p, ignore_errors=True)
        elif p.exists():
            freed += p.stat().st_size; p.unlink()
    slots = (read_json(STATE, None) or {}).get('slots', {})
    slot_of = {s.get('project'): (k, s) for k, s in slots.items()}
    for P in PROJECTS.iterdir() if PROJECTS.exists() else []:
        st = read_json(P / 'state.json', {}) or {}
        age_days = (now - P.stat().st_mtime) / 86400
        uploaded = 'upload' in st.get('done', {})
        if uploaded:
            for x in [P / 'render' / 'chunks', P / 'audio' / 'seg', P / 'audio' / 'mix.wav', P / 'audio' / 'bed.wav',
                      P / 'audio' / 'mix_raw.wav', P / 'render' / 'video.mp4']:
                rm(x)
            k, s = slot_of.get(P.name, (None, None))
            when = ist(k).timestamp() if k else (P / 'render' / 'master.mp4').stat().st_mtime if (P / 'render' / 'master.mp4').exists() else now
            if now - when > 7 * 86400:
                rm(P / 'render' / 'master.mp4'); rm(P / 'audio' / 'narration.wav')
        elif st.get('failed') and age_days > 3:
            for x in [P / 'render', P / 'audio']:
                rm(x)
    for d in [DATA.parent / 'tmp', Path('/tmp')]:
        for f in d.glob('*') if d.exists() else []:
            if f.name.startswith(('ytf', 'fs-', 'playwright', 'gl', 'gs', 'st', 'lt', 'dl', 'fr')) and now - f.stat().st_mtime > 86400:
                try:
                    if f.owner() == 'ytf': rm(f)
                except (KeyError, OSError):
                    pass
    log('cleanup', freed_mb=round(freed / 1048576, 1))
    return round(freed / 1048576, 1)
