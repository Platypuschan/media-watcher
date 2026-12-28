"""Source-neutral application services. Every network operation is outside SQL writes."""
import copy
import json
import os
import re
import threading
import time
import uuid
from contextlib import contextmanager
from . import config as configuration
from . import db

FAIL_PATTERN = r'not found|offline|plugin (defect|out ?of ?date|outdated)|try restarting this link|defekt|nicht gefunden|nicht verfügbar|failed|fehlgeschlagen|fatal|crc|checksum|hash|abgelehnt|unavailable|unknown error'
PROBLEM_PATTERN = r'problem|temporar|try again|retry|too many|limit reached|timeout|timed out|unreachable'

JOB_SQL = '''SELECT j.*, e.url,e.season,e.episode,e.kind,e.title AS ep_title,e.series_id,
 s.title AS series,s.title AS title,s.slug,s.slug AS source_slug,s.handle,s.provider_id,s.languages,s.include_extras,s.active,
 el.path AS language_path FROM jobs j JOIN episodes e ON e.id=j.episode_id
 JOIN series s ON s.id=e.series_id LEFT JOIN episode_langs el ON el.episode_id=e.id AND el.lang=j.lang'''

# Scheduler eligibility shared by _tick and the read models so previews cannot drift from execution.
# (language preference is applied separately: in Python by _tick, in SQL by LANG_OK for previews)
SCHEDULABLE = "j.status='new' AND s.active=1 AND e.ignored=0 AND (e.kind='episode' AND e.season>0 OR s.include_extras=1)"
LANG_OK = "EXISTS(SELECT 1 FROM json_each(CASE WHEN json_valid(s.languages) THEN s.languages ELSE '[]' END) WHERE value=j.lang)"
# Episode counts toward a series' progress denominator when the planner would track it (mirrors _plan):
# not ignored, extras only when enabled, season>0 episodes at/after the start position, and at least
# one preferred language offered. Episodes already downloaded always count, so history never
# exceeds the denominator (ignored later, start moved, language preference changed, series paused).
def series_sql(filtered=False):
    """One set-based pass (no per-row JSON parsing): preferred languages are expanded once per series."""
    scope = ' WHERE s.provider_id=?' if filtered else ''
    return ("WITH sl AS MATERIALIZED (SELECT s.id AS sid,je.value AS lang FROM series s,json_each(CASE WHEN json_valid(s.languages) THEN s.languages ELSE '[]' END) je"
            +(' WHERE s.provider_id=?' if filtered else '')+"),"
            " ep AS (SELECT e.series_id,"
            " EXISTS(SELECT 1 FROM jobs j WHERE j.episode_id=e.id AND +j.status='done') AS done,"
            " (e.ignored=0 AND (e.kind='episode' AND e.season>0 OR s.include_extras=1)"
            "  AND (e.season=0 OR e.season>s.start_season OR (e.season=s.start_season AND e.episode>=s.start_episode))"
            "  AND EXISTS(SELECT 1 FROM episode_langs l JOIN sl ON sl.sid=e.series_id AND sl.lang=l.lang WHERE l.episode_id=e.id)) AS trackable"
            " FROM episodes e JOIN series s ON s.id=e.series_id"+scope+"),"
            " agg AS (SELECT series_id,sum(done) AS completed,sum(done OR trackable) AS total FROM ep GROUP BY series_id)"
            " SELECT s.*,s.slug AS source_slug,COALESCE(agg.completed,0) AS completed_episodes,COALESCE(agg.total,0) AS total_episodes"
            " FROM series s LEFT JOIN agg ON agg.series_id=s.id"+scope+" ORDER BY s.id")
ITEM_SQL = '''SELECT j.id,j.episode_id,j.lang,j.status,j.attempts,j.rounds,j.next_try,j.queued_at,j.done_at,
 (j.error IS NOT NULL) AS has_error,(j.move_error IS NOT NULL) AS has_move_error,(COALESCE(j.file,'')<>'') AS has_file,(COALESCE(j.media_file,'')<>'') AS moved,
 e.series_id,e.season,e.episode,e.kind,e.title AS episode_title,s.title AS series_title,s.provider_id,s.active
 FROM jobs j JOIN episodes e ON e.id=j.episode_id JOIN series s ON s.id=e.series_id'''
# One definition of "has an error": it drives the errors view, the series state and the bulk retry.
ERROR_SQL = "(j.status='failed' OR (j.status IN ('new','submitting','queued') AND j.error IS NOT NULL) OR j.move_error IS NOT NULL)"
# An episode is complete as soon as any language is downloaded (same counting as the series progress).
INCOMPLETE_SQL = "NOT EXISTS(SELECT 1 FROM jobs d WHERE d.episode_id=j.episode_id AND d.status='done' AND d.move_error IS NULL)"
EPISODE_STATES = {
    'all': None,
    'hide_complete': '(' + INCOMPLETE_SQL + ' OR ' + ERROR_SQL + ')',
    'errors': ERROR_SQL,
    'open': "j.status IN ('new','submitting','queued') AND j.error IS NULL AND " + INCOMPLETE_SQL,
}
# A retry is a new download: nothing of the previous result may stay. A left-over media_file would make the media
# worker skip the new file for good. (The library preflight still prevents downloading what is already there.)
RETRY_SQL = ("UPDATE jobs SET status='new',attempts=0,rounds=0,next_try=0,error=NULL,submission_token=NULL,link_uuids=NULL,"
             "file=NULL,media_file=NULL,move_error=NULL,done_at=NULL,queued_at=NULL,stuck_since=NULL ")
VIEWS = {
    'queue': ("(j.status IN ('new','submitting','queued') OR (j.status='done' AND COALESCE(j.file,'')<>'' AND COALESCE(j.media_file,'')=''))",
              "CASE j.status WHEN 'submitting' THEN 0 WHEN 'queued' THEN 1 WHEN 'done' THEN 2 ELSE 3 END,(j.attempts>0 OR j.rounds>0),j.id"),
    'history': ("j.status='done'",'j.done_at DESC,j.id DESC'),
    'errors': (ERROR_SQL,'j.id DESC'),
    'series': ('e.series_id=?','e.season,e.episode,j.lang,j.id'),
    'all': ('1','j.id'),
}
MAX_PER_PAGE = 200
TOKEN_PATTERN = re.compile(r'mw-[0-9a-f]{32}')
# JDownloader may deliver further mirrors long after the first ones (observed up to ~100 s).
LATE_LINK_GRACE = 180
MAX_STALE_REMOVALS = 200
MAX_DASHBOARD = 100
OBSERVATION_TTL = 120   # seconds a JD observation may vouch for 'downloading'
MAX_ACTIVITIES = 32


def select_candidate(candidates, last):
    """Scheduler fairness: fresh before retry tier, then prefer a provider other than the last one.
    `candidates` must be ordered by (retried, id). Pure: the caller owns the provider cursor."""
    fresh = not (candidates[0]['attempts'] or candidates[0]['rounds'])
    tier = [j for j in candidates if (not (j['attempts'] or j['rounds']))==fresh]
    return next((j for j in tier if j['provider_id']!=last),tier[0])


def _who(job):
    return dict(job_id=job['id'],provider_id=job['provider_id'],series_title=job.get('series_title') or job.get('series'),
                season=job['season'],episode=job['episode'],lang=job['lang'])


class Application:
    def __init__(self, config, providers=None, jd=None, clock=None):
        self.config = copy.deepcopy(config)
        self.db_path = config['db']
        self.clock = clock or time.time
        self.providers = providers
        self._tick_lock = threading.Lock()
        self._media_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._activities = {}
        self._activity_seq = 0
        self._observed = None
        with self.connection(): pass
        if jd is None:
            from .jd import JDClient
            jd = JDClient(config['jd_api'])
        self.jd = jd

    @contextmanager
    def connection(self):
        c = db.connect(self.db_path)
        try: yield c
        finally: c.close()

    def get_settings(self, redact=True):
        cfg = copy.deepcopy(self.config)
        explicit = cfg.get('_explicit')
        with self.connection() as c:
            for row in c.execute('SELECT * FROM settings'):
                scope,key,value = row['scope'],row['key'],json.loads(row['value'])
                allowed = configuration.PROVIDER_KEYS if scope in ('aw','bs') else configuration.GLOBAL_KEYS
                if key not in allowed: continue
                if explicit is None:
                    overridden = key in (self.config.get('providers',{}).get(scope,{}) if scope != 'global' else self.config)
                else:
                    overridden = key in explicit.get(scope,[])
                if not overridden:
                    (cfg if scope == 'global' else cfg['providers'][scope])[key] = value
        return configuration.redact(cfg) if redact else cfg

    def update_settings(self, scope, values):
        if scope not in ('global','aw','bs'): raise ValueError('Unknown scope')
        configuration.validate(values,provider=scope != 'global')
        with self.connection() as c, db.transaction(c):
            c.executemany('INSERT INTO settings(scope,key,value) VALUES(?,?,?) ON CONFLICT(scope,key) DO UPDATE SET value=excluded.value',
                          [(scope,k,json.dumps(v)) for k,v in values.items()])
        return self.get_settings()

    def _provider(self, name):
        if name not in ('aw','bs'): raise ValueError('Unknown provider')
        if self.providers is not None: return self.providers[name]
        from .providers import get_provider
        return get_provider(name,self.get_settings(False)['providers'][name])

    def list_series(self, provider=None):
        """Series rows plus distinct-episode progress computed in one SQL aggregation:
        completed_episodes = episodes with any 'done' job (languages never double count);
        total_episodes = trackable episodes (see series_sql) plus already-downloaded ones."""
        with self.connection() as c:
            rows = c.execute(series_sql(bool(provider)),(provider,)*3 if provider else ())
            result = [dict(r) for r in rows]
            failed = self._failed_episodes(c)
        for row in result: row['failed_episodes'] = failed.get(row['id'],0)
        return result

    def _failed_episodes(self, c, series_id=None):
        scope,args = (' AND e.series_id=?',[series_id]) if series_id is not None else ('',[])
        return dict(c.execute('SELECT e.series_id,count(DISTINCT j.episode_id) FROM jobs j JOIN episodes e ON e.id=j.episode_id WHERE '
                              +ERROR_SQL+scope+' GROUP BY e.series_id',args).fetchall())

    def series_progress(self, series_id):
        """The list row of one series (progress and failed episodes)."""
        row = next((r for r in self.list_series() if r['id']==series_id),None)
        if row is None: raise KeyError(series_id)
        return row

    def get_series(self, series_id):
        with self.connection() as c:
            row = c.execute('SELECT *,slug AS source_slug FROM series WHERE id=?',(series_id,)).fetchone()
            if row is None: raise KeyError(series_id)
            result = dict(row)
            result['episodes'] = [dict(r) for r in c.execute('SELECT * FROM episodes WHERE series_id=? ORDER BY season,episode',(series_id,))]
            return result

    def add_series(self, provider, value, languages=None, include_extras=None, start_season=0, start_episode=0, handle=None):
        adapter = self._provider(provider)
        langs = languages if languages is not None else self.get_settings(False)['providers'][provider]['languages']
        configuration.validate({'languages':langs},provider=True)
        slug = adapter.normalize_series(value)
        payload = adapter.get_series(slug,langs)
        now = int(self.clock())
        with self.connection() as c, db.transaction(c):
            cur = c.execute('INSERT INTO series(provider_id,slug,title,languages,handle,include_extras,start_season,start_episode,added_at) VALUES(?,?,?,?,?,?,?,?,?)',
                            (provider,slug,payload['title'],json.dumps(langs),handle,int(bool(include_extras)),int(start_season),int(start_episode),now))
            sid = cur.lastrowid
            self._store(c,sid,payload,now)
        return sid

    def _store(self,c,sid,payload,now):
        for e in payload['episodes']:
            if e.get('kind','episode') not in ('episode','movie','special'): raise ValueError('Unknown episode kind')
            c.execute('INSERT INTO episodes(series_id,source_id,url,season,episode,title,kind,first_seen) VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(series_id,season,episode) DO UPDATE SET source_id=excluded.source_id,url=excluded.url,title=excluded.title,kind=excluded.kind',
                      (sid,e.get('source_id'),e['url'],e['season'],e['episode'],e.get('title'),e.get('kind','episode'),now))
            eid = c.execute('SELECT id FROM episodes WHERE series_id=? AND season=? AND episode=?',(sid,e['season'],e['episode'])).fetchone()[0]
            for lang,path in e.get('languages',{}).items():
                c.execute('INSERT INTO episode_langs VALUES(?,?,?,?) ON CONFLICT(episode_id,lang) DO UPDATE SET path=excluded.path',(eid,lang,path,now))
        c.execute('UPDATE series SET title=?,last_full_sync=? WHERE id=?',(payload['title'],now,sid))
        self._plan(c,sid,now)

    def _plan(self,c,sid,now):
        s = c.execute('SELECT * FROM series WHERE id=?',(sid,)).fetchone()
        prefs = json.loads(s['languages'])
        for j in c.execute("SELECT j.id,j.lang FROM jobs j JOIN episodes e ON e.id=j.episode_id WHERE e.series_id=? AND j.status='new'",(sid,)).fetchall():
            if j['lang'] not in prefs: c.execute('DELETE FROM jobs WHERE id=?',(j['id'],))
        if not s['active']: return
        upgrade = self.get_settings(False)['providers'][s['provider_id']].get('upgrade_language',False)
        for e in c.execute('SELECT * FROM episodes WHERE series_id=? AND ignored=0',(sid,)).fetchall():
            if (e['kind'] != 'episode' or e['season']==0) and not s['include_extras']: continue
            if e['season'] and (e['season'],e['episode']) < (s['start_season'],s['start_episode']): continue
            have = {r[0] for r in c.execute('SELECT lang FROM episode_langs WHERE episode_id=?',(e['id'],))}
            best = next((l for l in prefs if l in have),None)
            jobs = list(c.execute('SELECT lang,status FROM jobs WHERE episode_id=?',(e['id'],)))
            if not best or any(j['lang']==best for j in jobs): continue
            if jobs and (not upgrade or any(prefs.index(j['lang']) < prefs.index(best) for j in jobs if j['lang'] in prefs)): continue
            c.execute('INSERT INTO jobs(episode_id,lang,created_at) VALUES(?,?,?)',(e['id'],best,now))

    def sync_series(self, series_id):
        s = self.get_series(series_id)
        with self._activity('scanning',provider_id=s['provider_id'],series_title=s['title']):
            payload = self._provider(s['provider_id']).get_series(s['slug'],json.loads(s['languages']))
        with self.connection() as c, db.transaction(c):
            if c.execute('SELECT 1 FROM series WHERE id=?',(series_id,)).fetchone(): self._store(c,series_id,payload,int(self.clock()))

    def sync_all(self):
        errors = {}
        for s in self.list_series():
            if not s['active']: continue
            try: self.sync_series(s['id'])
            except Exception:
                errors[s['id']] = 'Source scan failed'
                with self.connection() as c, db.transaction(c):
                    c.execute('INSERT OR REPLACE INTO meta VALUES(?,?)',(f"scan_error:{s['provider_id']}:{s['id']}",'Source scan failed'))
        return errors

    def scan_tick(self): return self.sync_all()

    def list_jobs(self, provider=None, status=None):
        where,args = [],[]
        if provider: where.append('s.provider_id=?'); args.append(provider)
        if status: where.append('j.status=?'); args.append(status)
        with self.connection() as c:
            return [dict(r) for r in c.execute(JOB_SQL+(' WHERE '+' AND '.join(where) if where else '')+' ORDER BY j.id',args)]

    def retry_job(self, job_id):
        with self.connection() as c, db.transaction(c):
            j = c.execute('SELECT status FROM jobs WHERE id=?',(job_id,)).fetchone()
            if not j: raise KeyError(job_id)
            if j['status'] in ('queued','submitting'): raise ValueError('Active job must be reconciled or skipped first')
            c.execute(RETRY_SQL+'WHERE id=?',(job_id,))

    def retry_failed(self, series_id):
        """Retry every failed or waiting-after-error download of one series, plus finished ones whose move failed
        and whose source file is gone (they can never move). Running jobs are left alone, skipped ones stay
        skipped, and downloaded files that still exist are not downloaded again."""
        with self.connection() as c, db.transaction(c):
            if not c.execute('SELECT 1 FROM series WHERE id=?',(series_id,)).fetchone(): raise KeyError(series_id)
            rows = c.execute('SELECT j.id,j.status,j.error,j.file,j.media_file,j.move_error FROM jobs j JOIN episodes e '
                             'ON e.id=j.episode_id WHERE e.series_id=?',(series_id,)).fetchall()
            ids = [r['id'] for r in rows if r['status']=='failed' or (r['status']=='new' and r['error'] is not None)
                   or (r['status']=='done' and r['move_error'] is not None and not r['media_file']
                       and not os.path.exists(r['file'] or ''))]
            for ident in ids: c.execute(RETRY_SQL+'WHERE id=?',(ident,))
            return len(ids)

    def skip_job(self, job_id):
        j = next((j for j in self.list_jobs() if j['id']==job_id),None)
        if not j: raise KeyError(job_id)
        ids = json.loads(j['link_uuids'] or '[]')
        if ids: self.jd.remove(ids)
        if j['status']=='submitting' and not ids: raise ValueError('Ambiguous submission must be reconciled first')
        with self.connection() as c, db.transaction(c): c.execute("UPDATE jobs SET status='skipped' WHERE id=?",(job_id,))

    def remove_series(self, series_id):
        if any(j['series_id']==series_id and j['status'] in ('queued','submitting') for j in self.list_jobs()):
            raise ValueError('Skip active jobs before removing series')
        with self.connection() as c, db.transaction(c): c.execute('DELETE FROM series WHERE id=?',(series_id,))

    def set_series(self, series_id, **fields):
        allowed = {'languages','handle','include_extras','start_season','start_episode','active'}
        if set(fields)-allowed: raise ValueError('Unknown series preference')
        if 'languages' in fields:
            configuration.validate({'languages':fields['languages']},provider=True)
            fields['languages'] = json.dumps(fields['languages'])
        for k in ('start_season','start_episode'):
            if k in fields and (not isinstance(fields[k],int) or fields[k]<0): raise ValueError('Invalid start position')
        with self.connection() as c, db.transaction(c):
            if not c.execute('SELECT 1 FROM series WHERE id=?',(series_id,)).fetchone(): raise KeyError(series_id)
            if fields: c.execute('UPDATE series SET '+','.join(k+'=?' for k in fields)+' WHERE id=?',[*fields.values(),series_id])
            self._plan(c,series_id,int(self.clock()))

    def _fail(self,j,error,final=False):
        cfg = self.get_settings(False)['providers'][j['provider_id']]
        attempts,rounds = j['attempts']+1,j['rounds']
        defer = not final and attempts>=cfg['max_attempts'] and rounds+1<cfg['max_rounds']
        final = final or (attempts>=cfg['max_attempts'] and not defer)
        wait = cfg['defer_hours']*3600 if defer else cfg['retry_minutes']*60
        with self.connection() as c, db.transaction(c):
            c.execute("UPDATE jobs SET status=?,attempts=?,rounds=?,next_try=?,error=?,stuck_since=NULL,submission_token=NULL,link_uuids=NULL WHERE id=? AND status IN ('queued','submitting')",
                      ('failed' if final else 'new',0 if defer else attempts,rounds+int(defer),int(self.clock()+wait),error,j['id']))

    def _adopt(self,j,links):
        if not links: return
        rejected = [l['uuid'] for l in links if l.get('host')=='linkcrawlerretry']
        if rejected:
            self.jd.remove(rejected)
            links = [l for l in links if l['uuid'] not in rejected]
            if not links:
                self._fail(j,'JDownloader captcha was not solved')
                return
        now = int(self.clock())
        with self.connection() as c, db.transaction(c):
            existing_groups = set()
            for link in links:
                existing = c.execute('SELECT g.id,g.provider_id,g.job_id FROM download_links l JOIN download_groups g ON g.id=l.group_id WHERE l.uuid=?',(link['uuid'],)).fetchone()
                if existing:
                    if existing['provider_id']!=j['provider_id'] or existing['job_id'] not in (None,j['id']):
                        raise ValueError('JD UUID belongs to another job or provider')
                    existing_groups.add(existing['id'])
            if existing_groups:
                for gid in existing_groups: c.execute('UPDATE download_groups SET job_id=? WHERE id=?',(j['id'],gid))
                c.execute("UPDATE jobs SET status='queued',link_uuids=?,queued_at=coalesce(queued_at,?),error=NULL WHERE id=? AND status='submitting'",(json.dumps([l['uuid'] for l in links]),now,j['id']))
                return
            c.execute('INSERT INTO download_groups(provider_id,job_id,group_key,package,active_uuid,created,since) VALUES(?,?,?,?,?,?,?) ON CONFLICT(provider_id,group_key) DO UPDATE SET job_id=excluded.job_id',
                      (j['provider_id'],j['id'],j['submission_token'] or f"job:{j['id']}",j['package'],next((l['uuid'] for l in links if l.get('enabled',True)),links[0]['uuid']),now,now))
            gid = c.execute('SELECT id FROM download_groups WHERE provider_id=? AND group_key=?',(j['provider_id'],j['submission_token'] or f"job:{j['id']}")).fetchone()[0]
            for i,l in enumerate(links):
                old = c.execute('SELECT group_id FROM download_links WHERE uuid=?',(l['uuid'],)).fetchone()
                if old and old[0]!=gid: raise ValueError('JD UUID belongs to another group')
                from .jd import auxiliary
                c.execute('INSERT OR IGNORE INTO download_links(uuid,group_id,name,url,host,lang,priority,extra) VALUES(?,?,?,?,?,?,?,?)',
                          (l['uuid'],gid,l.get('name'),l.get('url'),l.get('host'),j['lang'],i,json.dumps({'auxiliary':auxiliary(l)})))
            c.execute("UPDATE jobs SET status='queued',link_uuids=?,queued_at=coalesce(queued_at,?),error=NULL WHERE id=? AND status='submitting'",(json.dumps([l['uuid'] for l in links]),now,j['id']))

    def tick(self):
        if not self._tick_lock.acquire(False): return {'state':'busy'}
        try: return self._tick()
        finally: self._tick_lock.release()

    def _tick(self):
        try: links = self.jd.snapshot()
        except Exception:
            self._observe(None); return {'state':'jd_unavailable'}
        links = self._purge_filed_downloads(self._purge_stale_grabber(self._purge_abandoned(links)))
        byid = {l['uuid']:l for l in links}
        jobs = self.list_jobs()
        for j in jobs:
            if j['status']=='submitting':
                found = [l for l in links if j['submission_token'] and (j['submission_token'] in str(l.get('package','')) or j['submission_token'] in str(l.get('comment','')))]
                if found:
                    if any(l.get('_grabber') for l in found):
                        if hasattr(self.jd,'host_order'):
                            self.jd.host_order = self.get_settings(False)['providers'][j['provider_id']]['host_order']
                        found = self.jd.activate(found)
                    self._adopt(j,found)
                # A missing token after an ambiguous HTTP result is NOT proof add failed.
                # Keep durable reservation until observed or an explicit operator decision.
        from .media import pick_video, manual_match, completed_path, episode_matches
        for j in self.list_jobs(status='queued'):
            self._adopt_late(j,links)
            byid = {l['uuid']:l for l in links}
            present = [byid[u] for u in json.loads(j['link_uuids'] or '[]') if u in byid]
            cfg = self.get_settings(False)['providers'][j['provider_id']]
            own = {u for item in self.list_jobs() for u in json.loads(item['link_uuids'] or '[]')}
            finished = [l for l in present if l.get('finished') or l.get('state')=='finished']
            historical = [l for l in links if (l.get('finished') or l.get('state')=='finished')
                          and l['uuid'] not in own and manual_match(j,l,cfg)]
            done = pick_video([l for l in finished if completed_path(l) and episode_matches(j,l)],cfg)
            if not done: done = pick_video([l for l in historical if completed_path(l) and episode_matches(j,l)],cfg)
            if done:
                path = completed_path(done)
                if not path: continue
                with self.connection() as c:
                    claimed = c.execute('SELECT 1 FROM jobs WHERE id<>? AND (file=? OR media_file=?) LIMIT 1',(j['id'],path,path)).fetchone()
                if claimed:
                    with self.connection() as c, db.transaction(c):
                        c.execute("UPDATE jobs SET error='Finished media file belongs to another job; completion not confirmed' WHERE id=? AND status='queued'",(j['id'],))
                    continue
                rest = [l['uuid'] for l in present if l['uuid']!=done['uuid']]
                if rest: self.jd.remove(rest)
                path = completed_path(done)
                if not path: continue  # File disappeared; never commit an unverified completion.
                with self.connection() as c, db.transaction(c):
                    changed = c.execute("UPDATE jobs SET status='done',done_at=?,file=?,error=NULL,stuck_since=NULL WHERE id=? AND status='queued' AND NOT EXISTS (SELECT 1 FROM jobs other WHERE other.id<>? AND (other.file=? OR other.media_file=?))",(int(self.clock()),path,j['id'],j['id'],path,path)).rowcount
                    if not changed:
                        c.execute("UPDATE jobs SET error='Finished media file belongs to another job; completion not confirmed' WHERE id=? AND status='queued'",(j['id'],))
                continue
            if pick_video(finished+historical,cfg):
                # Preserve the reservation and links. Retrying a claimed completion could
                # download the same content again; explicit operator attention is needed.
                with self.connection() as c, db.transaction(c):
                    c.execute("UPDATE jobs SET error='Finished video identity or file cannot be verified; completion not confirmed' WHERE id=? AND status='queued'",(j['id'],))
                continue
            if not present:
                # During native JD startup the API can answer before its persisted list
                # is loaded. Absence is not proof of removal; keep ownership/reservation.
                with self.connection() as c, db.transaction(c):
                    c.execute("UPDATE jobs SET error='Reserved JD links not observed; awaiting reconciliation' WHERE id=? AND status='queued'",(j['id'],))
                continue
            if j['error']=='Reserved JD links not observed; awaiting reconciliation':
                with self.connection() as c, db.transaction(c):
                    c.execute("UPDATE jobs SET error=NULL WHERE id=? AND status='queued'",(j['id'],))
            with self.connection() as c:
                groups = [dict(g) for g in c.execute('SELECT * FROM download_groups WHERE job_id=?',(j['id'],))]
            if not groups:
                self._adopt(j,present)
                with self.connection() as c: groups = [dict(g) for g in c.execute('SELECT * FROM download_groups WHERE job_id=?',(j['id'],))]
            exhausted = self._fallback(groups,present,cfg)
            if not exhausted and not any(l.get('enabled',True) for l in present):
                now = int(self.clock())
                if j['stuck_since'] is None:
                    with self.connection() as c, db.transaction(c): c.execute('UPDATE jobs SET stuck_since=? WHERE id=?',(now,j['id']))
                elif now-j['stuck_since']>=cfg['failed_grace_minutes']*60:
                    self.jd.remove([l['uuid'] for l in present])
                    self._fail(j,'All links inactive beyond grace period')
                    continue
            elif j['stuck_since'] is not None:
                with self.connection() as c, db.transaction(c): c.execute('UPDATE jobs SET stuck_since=NULL WHERE id=?',(j['id'],))
            deadline = cfg['max_job_minutes'] and j['queued_at'] is not None and self.clock()-j['queued_at']>cfg['max_job_minutes']*60
            if exhausted and not deadline and self._mirrors_outstanding(j): continue
            if exhausted or deadline:
                try: self.jd.remove([l['uuid'] for l in present])
                except Exception:
                    if not (exhausted and deadline): continue
                self._fail(j,'All hosters exhausted' if exhausted else 'Job deadline exceeded')
        try: current_links = self.jd.snapshot()
        except Exception:
            self._observe(None); return {'state':'jd_unavailable'}
        self._observe(current_links)
        if any(not l.get('finished') and not l.get('skipped') and not l.get('_grabber') and
               (l.get('running') or l.get('state') in ('running','waiting') or
                (l.get('enabled',True) and not re.search(FAIL_PATTERN,l.get('status') or '',re.I)))
               for l in current_links):
            return {'state':'jd_busy'}
        with self.connection() as c, db.transaction(c):
            if c.execute("SELECT 1 FROM jobs WHERE status IN ('queued','submitting') LIMIT 1").fetchone(): return {'state':'active'}
            cursor = c.execute("SELECT value FROM meta WHERE key='scheduler:last_provider'").fetchone()
            last = cursor[0] if cursor else 'bs'
            candidates = [dict(r) for r in c.execute(JOB_SQL+' WHERE '+SCHEDULABLE+' AND j.next_try<=? ORDER BY (j.attempts>0 OR j.rounds>0),j.id',(int(self.clock()),))]
            candidates = [j for j in candidates if j['lang'] in json.loads(j['languages'])]
            if not candidates: return {'state':'idle'}
            j = select_candidate(candidates,last)
            from .inventory import lookup_existing
            cfg = self.get_settings(False)['providers'][j['provider_id']]
            inventory = lookup_existing(j,cfg)
            if inventory['state']=='present':
                path = inventory['path']
                claimed = c.execute('SELECT 1 FROM jobs WHERE id<>? AND (file=? OR media_file=?) LIMIT 1',(j['id'],path,path)).fetchone()
                if claimed:
                    inventory = {'state':'blocked','reason':'file_owned_elsewhere'}
                else:
                    c.execute("UPDATE jobs SET status='done',done_at=?,media_file=?,error=NULL,move_error=NULL WHERE id=? AND status='new'",(int(self.clock()),path,j['id']))
                    return {'state':'existing_media','job_id':j['id']}
            if inventory['state']=='blocked':
                c.execute("UPDATE jobs SET status='failed',error=? WHERE id=? AND status='new'",('Library preflight blocked: '+inventory['reason'],j['id']))
                return {'state':'media_conflict','job_id':j['id']}
            j['submission_token'] = 'mw-'+uuid.uuid4().hex
            j['package'] = f"{j['series']} - S{j['season']:02d}E{j['episode']:02d} [{j['lang']}] [{j['submission_token']}]"
            c.execute("UPDATE jobs SET status='submitting',submission_token=?,package=? WHERE id=?",(j['submission_token'],j['package'],j['id']))
            c.execute("INSERT OR REPLACE INTO meta VALUES('scheduler:last_provider',?)",(j['provider_id'],))
        try:
            with self._activity('resolving',**_who(j)):
                candidates = self._provider(j['provider_id']).get_links(j,j['lang'])
        except Exception:
            self._fail(j,'Source link lookup failed'); return {'state':'source_error'}
        if not candidates:
            self._fail(j,'No links for selected language'); return {'state':'no_links'}
        cfg = self.get_settings(False)['providers'][j['provider_id']]
        order = [h.lower() for h in cfg['host_order']]
        candidates.sort(key=lambda l:next((i for i,h in enumerate(order) if h in l.get('hoster','').lower()),len(order)))
        n = cfg.get('hosters_per_try',0)
        if n and n<len(candidates):
            start = (j['attempts']*n)%len(candidates)
            candidates = (candidates[start:]+candidates[:start])[:n]
        from .jd import NotSent
        with self.connection() as c, db.transaction(c):
            c.execute("INSERT OR REPLACE INTO meta VALUES('submitted_links',?)",(json.dumps([j['submission_token'],len(candidates)]),))
        try:
            if hasattr(self.jd,'host_order'): self.jd.host_order = cfg['host_order']
            with self._activity('submitting',**_who(j)):
                found = self.jd.add([l['url'] for l in candidates],j['package'],j['submission_token'],cfg.get('download_dir'))
            if found: self._adopt(j,found)
            else: self._mark_ambiguous(j)
        except NotSent:
            # Connection refused before the request was sent: no token can exist, safe to release
            # without consuming an attempt.
            with self.connection() as c, db.transaction(c):
                c.execute("UPDATE jobs SET status='new',submission_token=NULL,package=NULL,link_uuids=NULL,next_try=?,error='JDownloader unreachable; submission not sent' WHERE id=? AND status='submitting' AND submission_token=?",
                          (int(self.clock()+cfg['retry_minutes']*60),j['id'],j['submission_token']))
            return {'state':'jd_unavailable'}
        except Exception: self._mark_ambiguous(j)
        return {'state':'submitted','job_id':j['id']}

    def _mark_ambiguous(self,j):
        with self.connection() as c, db.transaction(c): c.execute("UPDATE jobs SET error='JD submission ambiguous; awaiting token reconciliation' WHERE id=? AND status='submitting'",(j['id'],))

    def resolve_submission(self, job_id, action, acknowledge_unobserved=False, timeout=10):
        """Operator resolution of a job stuck in 'submitting' (action 'skip' or 'retry').

        Never resets on a missing token alone: absence is not proof that JD ignored the request.
        Stops local submission, takes a fresh JD snapshot, removes (and verifies removal of) any
        links carrying the token, and only then releases. With no token observed the operator must
        pass acknowledge_unobserved=True; the token is then tombstoned so a late link is purged
        by tick() instead of being adopted or duplicated."""
        if action not in ('skip','retry'): raise ValueError('Unknown resolution action')
        if not self._tick_lock.acquire(timeout=timeout): raise RuntimeError('Submission in progress; try again')
        try:
            j = next((j for j in self.list_jobs() if j['id']==job_id),None)
            if not j: raise KeyError(job_id)
            token = j['submission_token']
            if j['status']!='submitting' or not token: raise ValueError('Job is not an unresolved submission')
            try: links = self.jd.snapshot()
            except Exception: raise RuntimeError('JDownloader unavailable; submission left reserved') from None
            found = self._token_links(links,token)
            if not found and not acknowledge_unobserved:
                raise ValueError('Token not observed in JDownloader; absence is not proof the request failed. Confirm explicitly to abandon')
            if found:
                try:
                    self._remove_links(found)
                    remaining = self._token_links(self.jd.snapshot(),token)
                except Exception: raise RuntimeError('Could not confirm removal; submission left reserved') from None
                if remaining: raise RuntimeError('Token links still present in JDownloader; submission left reserved')
            with self.connection() as c, db.transaction(c):
                c.execute("INSERT OR REPLACE INTO meta VALUES(?,?)",('abandoned_token:'+token,str(job_id)))
                if action=='skip':
                    c.execute("UPDATE jobs SET status='skipped',link_uuids=NULL,error='Submission resolved by operator' WHERE id=? AND status='submitting' AND submission_token=?",(job_id,token))
                else:
                    c.execute("UPDATE jobs SET status='new',next_try=0,submission_token=NULL,package=NULL,link_uuids=NULL,error='Submission resolved by operator' WHERE id=? AND status='submitting' AND submission_token=?",(job_id,token))
        finally: self._tick_lock.release()

    @staticmethod
    def _token_links(links,token):
        return [l for l in links if token in str(l.get('package','')) or token in str(l.get('comment',''))]

    def _remove_links(self,links):
        remover = getattr(self.jd,'remove_links',None)
        if remover: remover(links)
        else: self.jd.remove([l['uuid'] for l in links])

    def _purge_abandoned(self,links):
        with self.connection() as c: tokens = [r[0][len('abandoned_token:'):] for r in c.execute("SELECT key FROM meta WHERE key LIKE 'abandoned_token:%'")]
        stale = [l for t in tokens for l in self._token_links(links,t)]
        if not stale: return links
        try: self._remove_links(stale)
        except Exception: pass
        ids = {l['uuid'] for l in stale}
        return [l for l in links if l['uuid'] not in ids]

    def _purge_stale_grabber(self,links):
        """Remove own mirrors still sitting in the linkgrabber after their attempt ended. Only tokens this
        database issued itself; the running submission and everything added by the user stay."""
        grabbed = [l for l in links if l.get('_grabber')]
        if not grabbed: return links
        with self.connection() as c:
            known = {r[0] for r in c.execute("SELECT group_key FROM download_groups WHERE group_key LIKE 'mw-%'")}
            active = {r[0] for r in c.execute("SELECT submission_token FROM jobs WHERE status IN ('submitting','queued') AND submission_token IS NOT NULL")}
        stale = []
        for l in grabbed:
            tokens = set(TOKEN_PATTERN.findall(str(l.get('package') or '')+' '+str(l.get('comment') or '')))
            if tokens and tokens <= known and not tokens & active: stale.append(l)
        stale = stale[:MAX_STALE_REMOVALS]
        if not stale: return links
        try: self._remove_links(stale)
        except Exception: return links
        ids = {l['uuid'] for l in stale}
        return [l for l in links if l['uuid'] not in ids]

    def _purge_filed_downloads(self,links):
        """Drop download list entries of jobs whose file is in the library; only the entry goes, never a file.
        Ownership is proven by UUID, so anything the user added stays, as does everything still running."""
        listed = {l['uuid'] for l in links if not l.get('_grabber') and not l.get('running')}
        if not listed: return links
        filed, needed = set(), set()
        with self.connection() as c:
            rows = [(r['uuid'],r) for r in c.execute('SELECT l.uuid,j.status,j.media_file,j.move_error FROM download_links l '
                    'JOIN download_groups g ON g.id=l.group_id JOIN jobs j ON j.id=g.job_id')]
            for r in c.execute('SELECT link_uuids,status,media_file,move_error FROM jobs WHERE link_uuids IS NOT NULL'):
                rows += [(u,r) for u in json.loads(r['link_uuids'] or '[]')]
        for ident,r in rows:
            done = r['status']=='done' and r['media_file'] and r['move_error'] is None
            (filed if done else needed).add(ident)
        stale = sorted(listed & (filed-needed))[:MAX_STALE_REMOVALS]
        if not stale: return links
        try: self.jd.remove(stale)
        except Exception: return links
        return [l for l in links if l['uuid'] not in set(stale)]

    def _adopt_late(self,j,links):
        """Add mirrors that arrived after adoption to the job as further fallbacks."""
        from .jd import auxiliary
        token = j['submission_token']
        if not token: return
        known = set(json.loads(j['link_uuids'] or '[]'))
        late = [l for l in self._token_links(links,token)
                if l.get('_grabber') and l['uuid'] not in known and l.get('host')!='linkcrawlerretry']
        if not late: return
        with self.connection() as c:
            group = c.execute('SELECT id FROM download_groups WHERE job_id=? AND group_key=?',(j['id'],token)).fetchone()
        if group is None: return
        order = [h.lower() for h in self.get_settings(False)['providers'][j['provider_id']]['host_order']]
        late.sort(key=lambda l:next((i for i,h in enumerate(order) if h in (l.get('host') or '').lower()),len(order)))
        try: self.jd.park(late)
        except Exception: return  # still in the linkgrabber: next tick tries again
        uuids = json.loads(j['link_uuids'] or '[]')+[l['uuid'] for l in late]
        with self.connection() as c, db.transaction(c):
            priority = c.execute('SELECT coalesce(max(priority),-1) FROM download_links WHERE group_id=?',(group['id'],)).fetchone()[0]
            for l in late:
                priority += 1
                c.execute('INSERT OR IGNORE INTO download_links(uuid,group_id,name,url,host,lang,priority,extra) VALUES(?,?,?,?,?,?,?,?)',
                          (l['uuid'],group['id'],l.get('name'),l.get('url'),l.get('host'),j['lang'],priority,json.dumps({'auxiliary':auxiliary(l)})))
            c.execute('UPDATE download_groups SET exhausted=0,exhausted_by_error=0 WHERE id=?',(group['id'],))
            c.execute("UPDATE jobs SET link_uuids=? WHERE id=? AND status='queued'",(json.dumps(uuids),j['id']))
        j['link_uuids'] = json.dumps(uuids)
        for l in late: l.update(_grabber=False,enabled=auxiliary(l))

    def _mirrors_outstanding(self,j):
        """Fewer video links than submitted hoster pages, and the submission is still young."""
        if j['queued_at'] is None or self.clock()-j['queued_at']>LATE_LINK_GRACE: return False
        with self.connection() as c:
            row = c.execute("SELECT value FROM meta WHERE key='submitted_links'").fetchone()
            token,expected = json.loads(row[0]) if row else (None,0)
            if token is None or token!=j['submission_token']: return False
            rows = c.execute('SELECT l.extra FROM download_links l JOIN download_groups g ON g.id=l.group_id WHERE g.job_id=? AND g.group_key=?',(j['id'],token)).fetchall()
        return sum(not json.loads(r['extra'] or '{}').get('auxiliary') for r in rows) < expected

    def _controller_running(self):
        """True only when JD's global controller is known to be RUNNING. Clients without the
        optional controller_state() keep the legacy assumption; errors/unknown never count as stall."""
        probe = getattr(self.jd,'controller_state',None)
        if probe is None: return True
        try: return str(probe()).upper()=='RUNNING'
        except Exception: return False

    def _fallback(self,groups,links,cfg):
        now = int(self.clock()); byid = {l['uuid']:l for l in links}
        controller_running = self._controller_running()
        for g in groups:
            with self.connection() as c:
                ids = [r['uuid'] for r in c.execute('SELECT uuid,extra FROM download_links WHERE group_id=? ORDER BY priority,uuid',(g['id'],)) if not json.loads(r['extra'] or '{}').get('auxiliary')]
            present = [byid[u] for u in ids if u in byid]
            active = byid.get(g['active_uuid'])
            extra = json.loads(g['extra'] or '{}')
            stopping = extra.get('stopping_uuid')
            enabled = next((l for l in present if l.get('enabled',True)),None)
            if enabled and (not active or not active.get('enabled',True) or g['exhausted']):
                active = enabled
                g.update(active_uuid=active['uuid'],since=now,exhausted=0,exhausted_by_error=0)
            if active and not active.get('enabled',True) and not stopping:
                # Manual disabling is not a confirmed Hoster error.
                continue
            tried = json.loads(g['tried'] or '[]')
            progress = json.loads(g['progress'] or 'null'); problem = json.loads(g['problem'] or 'null')
            failed = not active or not active.get('enabled',True)
            if active:
                loaded = active.get('bytesLoaded') or 0
                status = active.get('status') or ''
                failed = failed or active.get('skipped',False) or bool(re.search(FAIL_PATTERN,status,re.I))
                if not progress or progress[0]!=active['uuid'] or loaded>progress[1]: progress=[active['uuid'],loaded,now]
                if problem and (problem[0]!=active['uuid'] or loaded>problem[1]): problem=None
                if not problem and re.search(PROBLEM_PATTERN,status,re.I): problem=[active['uuid'],loaded,now]
                failed = failed or bool(problem and cfg['problem_minutes'] and now-problem[2]>cfg['problem_minutes']*60)
                # Byte progress is the stall signal, independent of link.running (waiting links stall too).
                # A paused/stopped/unknown JD controller is not link failure: restart the timer.
                if not controller_running: progress[2] = now
                failed = failed or bool(cfg['stall_minutes'] and controller_running and not active.get('finished') and now-progress[2]>cfg['stall_minutes']*60)
                failed = failed or bool(cfg['max_link_minutes'] and now-(g['since'] or g['created'] or now)>cfg['max_link_minutes']*60)
            if failed and not g['exhausted']:
                if active and active['uuid'] not in tried: tried.append(active['uuid'])
                if active:
                    extra['stopping_uuid'] = active['uuid']
                    # Persist the handoff intent before disabling: survive a restart
                    # while JD asynchronously stops the previous connection.
                    with self.connection() as c, db.transaction(c):
                        c.execute('UPDATE download_groups SET extra=?,tried=? WHERE id=?',(json.dumps(extra),json.dumps(tried),g['id']))
                if active and active.get('enabled',True): self.jd.set_enabled([active['uuid']],False)
                # Do not enable a fallback while the old link is still stopping.
                if active and active.get('running'):
                    current = next((l for l in self.jd.snapshot() if l['uuid']==active['uuid']),None)
                    if current and current.get('running'): continue
                nxt = next((l for l in present if l['uuid'] not in tried),None)
                if nxt:
                    self.jd.set_enabled([nxt['uuid']],True); self.jd.start()
                    g.update(active_uuid=nxt['uuid'],since=now); progress=problem=None
                else: g.update(active_uuid=None,exhausted=1,exhausted_by_error=int(bool(active)))
                extra.pop('stopping_uuid',None)
            with self.connection() as c, db.transaction(c):
                c.execute('UPDATE download_groups SET active_uuid=?,since=?,progress=?,problem=?,tried=?,exhausted=?,exhausted_by_error=?,extra=? WHERE id=?',
                          (g['active_uuid'],g['since'],json.dumps(progress),json.dumps(problem),json.dumps(tried),g['exhausted'],g['exhausted_by_error'],json.dumps(extra),g['id']))
        return bool(groups) and all(g['exhausted'] for g in groups)

    def media_tick(self):
        from .media import process
        if not self._media_lock.acquire(False): return
        try: return process(self)
        finally: self._media_lock.release()

    # ---- bounded read models and runtime activity (no JD/provider calls, no full job scans) ----

    @contextmanager
    def _activity(self, kind, provider_id=None, job_id=None, series_title=None, season=None, episode=None, lang=None):
        """Record real in-process work for dashboards; always removed in finally (never lies after errors)."""
        entry = dict(kind=kind,job_id=job_id,provider_id=provider_id,series_title=series_title,season=season,episode=episode,lang=lang)
        with self._state_lock:
            self._activity_seq += 1; token = self._activity_seq
            if len(self._activities) < MAX_ACTIVITIES: self._activities[token] = entry
        try: yield
        finally:
            with self._state_lock: self._activities.pop(token,None)

    def _observe(self, links):
        """Cache which queued jobs JD was last seen actively downloading. None = unknown (JD unreachable)."""
        if links is None:
            with self._state_lock: self._observed = None
            return
        with self.connection() as c: queued = [(r['id'],r['link_uuids']) for r in c.execute("SELECT id,link_uuids FROM jobs WHERE status='queued'")]
        byid = {l['uuid']:l for l in links}; jobs = {}
        for job_id,raw in queued:
            present = [byid[u] for u in json.loads(raw or '[]') if u in byid]
            if not present: continue
            running = any(not l.get('finished') and not l.get('skipped') and not l.get('_grabber') and l.get('enabled',True) and
                          (l.get('running') or l.get('state')=='running') for l in present)
            jobs[job_id] = 'downloading' if running else 'waiting'
        with self._state_lock: self._observed = {'at':self.clock(),'jobs':jobs}

    def _observations(self):
        with self._state_lock: obs = self._observed
        return obs['jobs'] if obs and 0 <= self.clock()-obs['at'] <= OBSERVATION_TTL else {}

    def _public(self, row, obs=None, moving=()):
        now = int(self.clock()); st = row['status']
        if st == 'new': phase = 'paused' if not row['active'] else 'deferred' if row['next_try'] > now else 'ready'
        elif st == 'submitting': phase = 'submitting'
        elif st == 'queued': phase = (obs or {}).get(row['id'],'queued')
        elif st == 'done':
            phase = ('moved' if row['moved'] else 'moving' if row['id'] in moving else 'move_failed' if row['has_move_error']
                     else 'awaiting_move' if row['has_file'] else 'done')
        else: phase = st
        item = {k:row[k] for k in ('id','episode_id','series_id','provider_id','series_title','season','episode','kind','lang','status',
                                   'attempts','rounds','next_try','queued_at','done_at')}
        item.update(title=row['series_title'],episode_title=row['episode_title'],phase=phase,moved=bool(row['moved']),
                    error='Dependency/action error' if row['has_error'] or row['has_move_error'] else None)
        return item

    def jobs_page(self, provider=None, view='queue', series_id=None, page=1, per_page=50, state='all'):
        """One bounded page of sanitized jobs. Views: queue (not-terminal jobs plus downloaded files still awaiting
        the media move), history (done), errors (failed, retrying with an error, move failures), series, all."""
        if view not in VIEWS: raise ValueError('Unknown view')
        if state not in EPISODE_STATES: raise ValueError('Unknown episode filter')
        if provider not in (None,'aw','bs'): raise ValueError('Unknown provider')
        if view == 'series' and series_id is None: raise ValueError('series view needs series_id')
        if isinstance(per_page,bool) or not isinstance(per_page,int) or per_page < 1: raise ValueError('Invalid page size')
        per_page = min(per_page,MAX_PER_PAGE)
        where,order = VIEWS[view]; args = [series_id] if view == 'series' else []
        if provider: where += ' AND s.provider_id=?'; args.append(provider)
        if view != 'series' and series_id is not None: where += ' AND e.series_id=?'; args.append(series_id)
        if EPISODE_STATES[state]: where += ' AND ' + EPISODE_STATES[state]
        with self.connection() as c:
            total = c.execute('SELECT count(*) FROM jobs j JOIN episodes e ON e.id=j.episode_id JOIN series s ON s.id=e.series_id WHERE '+where,args).fetchone()[0]
            pages = max(1,-(-total//per_page)); page = min(max(1,int(page)),pages)
            rows = c.execute(ITEM_SQL+' WHERE '+where+' ORDER BY '+order+' LIMIT ? OFFSET ?',[*args,per_page,(page-1)*per_page]).fetchall()
        obs = self._observations(); moving = self._moving_ids()
        return {'items':[self._public(r,obs,moving) for r in rows],'total':total,'page':page,'per_page':per_page,'pages':pages}

    def _moving_ids(self):
        with self._state_lock: return {a['job_id'] for a in self._activities.values() if a['kind']=='moving'}

    def dashboard(self, provider=None, limit=10):
        """Read-only status snapshot: real current activity, the next scheduler picks and worker switches.
        Next jobs replay the scheduler's own selection (select_candidate, same eligibility SQL) on a bounded set:
        the first `limit` ready jobs per provider and tier. With a provider filter the order is that provider's own
        order (fresh before retry, by id). The provider cursor is read, never written."""
        if provider not in (None,'aw','bs'): raise ValueError('Unknown provider')
        if isinstance(limit,bool) or not isinstance(limit,int) or limit < 0: raise ValueError('Invalid limit')
        limit = min(limit,MAX_DASHBOARD); now = int(self.clock())
        pf = ' AND s.provider_id=?' if provider else ''; pa = [provider] if provider else []
        with self.connection() as c:
            queued = c.execute(ITEM_SQL+" WHERE j.status='queued'"+pf+' ORDER BY j.queued_at,j.id LIMIT ?',[*pa,MAX_ACTIVITIES]).fetchall()
            deferred = c.execute('SELECT count(*) FROM jobs j JOIN episodes e ON e.id=j.episode_id JOIN series s ON s.id=e.series_id WHERE '+
                                 SCHEDULABLE+' AND '+LANG_OK+' AND j.next_try>?'+pf,[now,*pa]).fetchone()[0]
            cursor = c.execute("SELECT value FROM meta WHERE key='scheduler:last_provider'").fetchone()
            pool = []
            if limit:
                providers = [provider] if provider else [r[0] for r in c.execute('SELECT id FROM providers ORDER BY id')]
                for p in providers:
                    for retried in (0,1):
                        pool += [dict(r) for r in c.execute(ITEM_SQL+' WHERE '+SCHEDULABLE+' AND '+LANG_OK+' AND j.next_try<=? AND s.provider_id=? AND '
                                 '(j.attempts>0 OR j.rounds>0)=? ORDER BY j.id LIMIT ?',(now,p,retried,limit))]
        pool.sort(key=lambda j:(bool(j['attempts'] or j['rounds']),j['id']))
        last = cursor[0] if cursor else 'bs'; picks = []
        while pool and len(picks) < limit:
            j = select_candidate(pool,last); pool.remove(j); picks.append(j); last = j['provider_id']
        obs = self._observations()
        with self._state_lock: explicit = [dict(a) for a in self._activities.values()]
        if provider: explicit = [a for a in explicit if a['provider_id'] in (None,provider)]
        rank = {'moving':0,'resolving':0,'submitting':0,'scanning':0,'notifying':0,'downloading':1,'waiting':2,'queued':3}
        passive = [dict(kind=obs.get(r['id'],'queued'),**{k:v for k,v in _who(dict(r)).items()}) for r in queued]
        activity = sorted(explicit,key=lambda a:rank[a['kind']])+sorted(passive,key=lambda a:rank[a['kind']])
        cfg = self.config
        return {'activity':activity,'next_jobs':[self._public(j,obs) for j in picks],'deferred_count':deferred,
                'workers':{'queue_enabled':bool(cfg.get('queue_interval')),'scan_enabled':bool(cfg.get('scan_interval')),'media_enabled':bool(cfg.get('media_interval'))}}
