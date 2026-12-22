"""Bounded dashboard read models and truthful runtime activity (real temp DB, fake transport)."""
import os
import tempfile
import threading
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock
from media_watcher import config, db, media
from media_watcher.services import Application
from tests_unified import test_core_services as fixtures


def ep(season, episode, langs=('de',), kind='episode', title=None):
    return {'url': f'http://source/{season}/{episode}', 'season': season, 'episode': episode, 'title': title or f'T{season}x{episode}',
            'kind': kind, 'languages': {l: l for l in langs}}


class Source(fixtures.Provider):
    shows = {}
    def get_series(self, slug, languages):
        return {'slug': slug, 'title': slug.title(), 'seasons': [1], 'episodes': self.shows[slug]}


class ViewsBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.cfg = config.load({'MW_CONFIG': str(Path(self.tmp.name) / 'absent'), 'MW_DB': str(Path(self.tmp.name) / 'v.db')})
        self.jd = fixtures.JD(); self.now = 1000
        self.source = Source('x'); self.source.shows = {}
        self.app = Application(self.cfg, providers={p: self.source for p in ('aw', 'bs')}, jd=self.jd, clock=lambda: self.now)

    def add(self, provider, slug, episodes, **kw):
        self.source.shows[slug] = episodes
        return self.app.add_series(provider, slug, **kw)

    def sql(self, query, args=()):
        with closing(db.connect(self.app.db_path)) as c, db.transaction(c):
            return c.execute(query, args).rowcount

    def one(self, query, args=()):
        with closing(db.connect(self.app.db_path)) as c:
            return c.execute(query, args).fetchone()[0]

    def job(self, slug, season, episode, lang='de'):
        return self.one('SELECT j.id FROM jobs j JOIN episodes e ON e.id=j.episode_id JOIN series s ON s.id=e.series_id '
                        'WHERE s.slug=? AND e.season=? AND e.episode=? AND j.lang=?', (slug, season, episode, lang))

    def set_status(self, job_id, status, **cols):
        cols = dict(cols, status=status)
        self.sql('UPDATE jobs SET ' + ','.join(k + '=?' for k in cols) + ' WHERE id=?', [*cols.values(), job_id])

    def forbid_full_scan(self):
        self.app.list_jobs = mock.Mock(side_effect=AssertionError('unbounded list_jobs used by a read model'))
        self.jd.snapshot = mock.Mock(side_effect=AssertionError('read model called JD'))


class SeriesCounterTest(ViewsBase):
    def test_distinct_episode_counters_follow_trackable_rules(self):
        self.add('aw', 'a', [ep(1, 1, ('de', 'de-sub')), ep(1, 2), ep(1, 3), ep(1, 4, ('en',)), ep(0, 1, kind='movie'), ep(1, 5, kind='special')],
                 languages=['de', 'de-sub'])
        self.sql("UPDATE episodes SET ignored=1 WHERE season=1 AND episode=3")
        # two language jobs for the same episode count once
        self.sql("INSERT INTO jobs(episode_id,lang,status,created_at) SELECT id,'de-sub','done',1 FROM episodes WHERE season=1 AND episode=1")
        self.set_status(self.job('a', 1, 1), 'done')
        self.set_status(self.job('a', 1, 2), 'failed')
        self.set_status(self.job('a', 1, 3), 'done')  # history of an episode since ignored still counts
        self.forbid_full_scan()
        row = next(s for s in self.app.list_series() if s['slug'] == 'a')
        self.assertEqual((row['completed_episodes'], row['total_episodes']), (2, 3))
        self.assertIn('source_slug', row)

    def test_start_position_extras_and_language_rules(self):
        self.add('aw', 'b', [ep(1, 1), ep(1, 2), ep(1, 3), ep(0, 1, kind='movie'), ep(2, 1, ('en',))], start_season=1, start_episode=2)
        self.add('bs', 'c', [ep(1, 1), ep(0, 1, kind='movie'), ep(1, 2, kind='special')], include_extras=True)
        by = {s['slug']: s for s in self.app.list_series()}
        self.assertEqual((by['b']['completed_episodes'], by['b']['total_episodes']), (0, 2))
        self.assertEqual(by['c']['total_episodes'], 3)
        self.app.set_series(by['b']['id'], include_extras=True, start_season=0, start_episode=0)
        self.assertEqual(next(s for s in self.app.list_series() if s['slug'] == 'b')['total_episodes'], 4)  # not the en-only episode
        self.app.set_series(by['b']['id'], languages=['en'])
        self.assertEqual(next(s for s in self.app.list_series() if s['slug'] == 'b')['total_episodes'], 1)

    def test_paused_series_keeps_history_and_provider_filter(self):
        sid = self.add('aw', 'p', [ep(1, 1), ep(1, 2)]); self.add('bs', 'q', [ep(1, 1)])
        self.set_status(self.job('p', 1, 1), 'done')
        self.app.set_series(sid, active=0)
        rows = self.app.list_series(provider='aw')
        self.assertEqual([(r['slug'], r['completed_episodes'], r['total_episodes']) for r in rows], [('p', 1, 2)])
        self.assertEqual([r['slug'] for r in self.app.list_series('bs')], ['q'])


class JobsPageTest(ViewsBase):
    def setUp(self):
        super().setUp()
        self.sid = self.add('aw', 'show', [ep(1, n) for n in range(1, 11)])
        self.add('bs', 'other', [ep(1, 1)])
        g = lambda n: self.job('show', 1, n)
        self.set_status(g(1), 'submitting', submission_token='tok', package='pkg')
        self.set_status(g(2), 'queued', link_uuids='[1]')
        self.set_status(g(3), 'done', file='/dl/a.mkv', done_at=10)           # awaiting move
        self.set_status(g(4), 'done', file='/dl/b.mkv', media_file='/lib/b.mkv', done_at=20)  # moved
        self.set_status(g(5), 'done', done_at=5)                                # historical, no file
        self.set_status(g(6), 'failed', error='boom http://secret/x')
        self.set_status(g(7), 'skipped')
        self.set_status(g(8), 'new', attempts=1, error='No links for selected language', next_try=9999)
        self.set_status(g(9), 'done', file='/dl/c.mkv', move_error='Media move failed', done_at=30)
        self.ids = {n: g(n) for n in range(1, 11)}
        self.forbid_full_scan()

    def page(self, **kw): return self.app.jobs_page(**kw)

    def test_views_select_expected_jobs(self):
        i = self.ids
        queue = {j['id'] for j in self.page(view='queue', per_page=100)['items'] if j['provider_id'] == 'aw'}
        self.assertEqual(queue, {i[1], i[2], i[3], i[8], i[9], i[10]})
        self.assertNotIn(i[5], queue); self.assertNotIn(i[4], queue); self.assertNotIn(i[6], queue); self.assertNotIn(i[7], queue)
        history = [j['id'] for j in self.page(view='history', provider='aw', per_page=100)['items']]
        self.assertEqual(history, [i[9], i[4], i[3], i[5]])  # newest first
        errors = {j['id'] for j in self.page(view='errors', provider='aw', per_page=100)['items']}
        self.assertEqual(errors, {i[6], i[8], i[9]})
        series = [j['id'] for j in self.page(view='series', series_id=self.sid, per_page=100)['items']]
        self.assertEqual(series, [i[n] for n in range(1, 11)])
        self.assertEqual(self.page(view='all', provider='aw', per_page=100)['total'], 10)
        self.assertEqual(self.page(view='all', per_page=100)['total'], 11)

    def test_queue_orders_active_work_first(self):
        i = self.ids
        ids = [j['id'] for j in self.page(view='queue', provider='aw', per_page=100)['items']]
        self.assertEqual(ids[:3], [i[1], i[2], i[3]])

    def test_pagination_is_bounded_and_clamped(self):
        p = self.page(view='all', provider='aw', per_page=4, page=3)
        self.assertEqual((p['total'], p['page'], p['per_page'], p['pages'], len(p['items'])), (10, 3, 4, 3, 2))
        p = self.page(view='all', provider='aw', per_page=4, page=99)
        self.assertEqual((p['page'], len(p['items'])), (3, 2))
        p = self.page(view='all', provider='aw', per_page=4, page=-5)
        self.assertEqual((p['page'], p['items'][0]['id']), (1, self.ids[1]))
        self.assertLessEqual(self.page(view='all', per_page=10**9)['per_page'], 200)
        empty = self.page(view='errors', provider='bs')
        self.assertEqual((empty['items'], empty['total'], empty['pages'], empty['page']), ([], 0, 1, 1))

    def test_validation(self):
        for kw in ({'view': 'nope'}, {'view': 'series'}, {'provider': 'xx'}, {'view': 'queue', 'per_page': 0}):
            with self.assertRaises(ValueError): self.page(**kw)

    def test_items_are_sanitized_and_labelled(self):
        item = next(j for j in self.page(view='all', provider='aw', per_page=100)['items'] if j['id'] == self.ids[6])
        for secret in ('file', 'media_file', 'link_uuids', 'submission_token', 'package', 'move_error', 'url', 'language_path'):
            self.assertNotIn(secret, item)
        self.assertNotIn('secret', repr(item))
        self.assertEqual(item['error'], 'Dependency/action error')
        self.assertEqual((item['series_title'], item['season'], item['episode'], item['lang'], item['status'], item['provider_id']),
                         ('Show', 1, 6, 'de', 'failed', 'aw'))
        phases = {j['id']: j['phase'] for j in self.page(view='all', provider='aw', per_page=100)['items']}
        self.assertEqual((phases[self.ids[2]], phases[self.ids[3]], phases[self.ids[4]], phases[self.ids[5]], phases[self.ids[9]], phases[self.ids[8]], phases[self.ids[10]]),
                         ('queued', 'awaiting_move', 'moved', 'done', 'move_failed', 'deferred', 'ready'))


class DashboardTest(ViewsBase):
    def seed_two_providers(self):
        self.add('aw', 'x', [ep(1, n) for n in range(1, 5)]); self.add('bs', 'y', [ep(1, n) for n in range(1, 4)])

    def test_empty_dashboard_shape(self):
        self.forbid_full_scan()
        d = self.app.dashboard()
        self.assertEqual(d, {'activity': [], 'next_jobs': [], 'deferred_count': 0,
                             'workers': {'queue_enabled': True, 'scan_enabled': True, 'media_enabled': True}})
        self.app.config.update(queue_interval=0, media_interval=0)
        self.assertEqual(self.app.dashboard()['workers'], {'queue_enabled': False, 'scan_enabled': True, 'media_enabled': False})

    def test_queued_without_observation_is_not_called_downloading(self):
        self.add('aw', 'x', [ep(1, 1), ep(1, 2)])
        self.set_status(self.job('x', 1, 1), 'queued', link_uuids='[1]')
        self.forbid_full_scan()
        a = self.app.dashboard()['activity']
        self.assertEqual([(x['kind'], x['series_title'], x['season'], x['episode'], x['lang'], x['provider_id']) for x in a], [('queued', 'X', 1, 1, 'de', 'aw')])
        self.assertEqual(set(a[0]), {'kind', 'job_id', 'provider_id', 'series_title', 'season', 'episode', 'lang'})

    def test_observation_distinguishes_downloading_waiting_and_unavailable(self):
        self.add('aw', 'x', [ep(1, 1)])
        self.app.tick()
        self.assertEqual(self.app.dashboard()['activity'][0]['kind'], 'queued')  # just submitted, JD not observed yet
        self.app.tick()
        self.assertEqual(self.app.dashboard()['activity'][0]['kind'], 'downloading')
        self.jd.links[0].update(running=False, status='Waiting 30s')
        self.app.tick()
        self.assertEqual(self.app.dashboard()['activity'][0]['kind'], 'waiting')
        self.jd.links[0].update(running=True)
        self.app.tick()
        self.assertEqual(self.app.dashboard()['activity'][0]['kind'], 'downloading')
        # JD unavailable: observation can no longer be vouched for
        real = self.jd.snapshot
        self.jd.snapshot = mock.Mock(side_effect=OSError('down'))
        self.assertEqual(self.app.tick(), {'state': 'jd_unavailable'})
        self.jd.snapshot = real
        self.assertEqual(self.app.dashboard()['activity'][0]['kind'], 'queued')
        self.app.tick()
        self.now += 10_000  # stale observation expires without new ticks
        self.assertEqual(self.app.dashboard()['activity'][0]['kind'], 'queued')

    def test_finished_job_leaves_activity(self):
        self.add('aw', 'x', [ep(1, 1)])
        self.app.tick(); self.app.tick()
        link=self.jd.links[0]
        (Path(self.tmp.name)/str(link['name'])).write_bytes(b'finished video fixture')
        link.update(finished=True, running=False, saveTo=self.tmp.name)
        self.app.tick()
        self.assertEqual(self.app.dashboard()['activity'], [])

    def test_resolving_and_submitting_activity_and_cleanup_on_error(self):
        self.add('aw', 'x', [ep(1, 1)])
        seen = []
        def links(job, lang):
            seen.append(self.app.dashboard()['activity']); return [{'url': 'http://h', 'hoster': 'h'}]
        self.source.get_links = links
        original = self.jd.add
        def add(*args):
            seen.append(self.app.dashboard()['activity']); return original(*args)
        self.jd.add = add
        self.app.tick()
        self.assertEqual([[a['kind'] for a in s] for s in seen], [['resolving'], ['submitting']])
        self.assertEqual((seen[0][0]['series_title'], seen[0][0]['season'], seen[0][0]['episode'], seen[0][0]['lang']), ('X', 1, 1, 'de'))
        # error in the provider must not leave a lying 'resolving'
        self.set_status(self.job('x', 1, 1), 'new', next_try=0); self.jd.links = []
        self.source.get_links = mock.Mock(side_effect=RuntimeError('source down'))
        self.assertEqual(self.app.tick()['state'], 'source_error')
        self.assertEqual(self.app.dashboard()['activity'], [])

    def test_scan_activity_and_cleanup(self):
        sid = self.add('aw', 'x', [ep(1, 1)])
        seen = []
        original = self.source.get_series
        def get_series(slug, langs):
            seen.append(self.app.dashboard()['activity']); return original(slug, langs)
        self.source.get_series = get_series
        self.app.sync_series(sid)
        self.assertEqual([(a['kind'], a['series_title'], a['job_id'], a['episode']) for a in seen[0]], [('scanning', 'X', None, None)])
        self.assertEqual(self.app.dashboard()['activity'], [])
        self.source.get_series = mock.Mock(side_effect=RuntimeError('x'))
        self.assertEqual(self.app.scan_tick(), {sid: 'Source scan failed'})
        self.assertEqual(self.app.dashboard()['activity'], [])

    def media_app(self, copy=False):
        self.add('aw', 'x', [ep(1, 1)])
        root = Path(self.tmp.name); src = root / 'dl' / 'x.mkv'; src.parent.mkdir(); src.write_bytes(b'v')
        self.app.update_settings('aw', {'media_dir': str(root / 'lib')})
        self.set_status(self.job('x', 1, 1), 'done', file=str(src), done_at=5)
        return src

    def test_media_move_activity_resets_after_success_and_error(self):
        src = self.media_app(); seen = []
        original = media.move_file
        def spy(a, b):
            seen.append(self.app.dashboard()['activity']); return original(a, b)
        with mock.patch.object(media, 'move_file', spy):
            self.app.media_tick()
        self.assertEqual([[(a['kind'], a['series_title'], a['lang']) for a in s] for s in seen], [[('moving', 'X', 'de')]])
        self.assertEqual(self.app.dashboard()['activity'], [])
        self.assertIsNotNone(self.one('SELECT media_file FROM jobs WHERE id=?', (self.job('x', 1, 1),)))
        # failure path
        self.sql('UPDATE jobs SET media_file=NULL,file=?', (str(src),)); src.write_bytes(b'v')
        for f in Path(self.tmp.name, 'lib').rglob('*'):
            if f.is_file(): f.unlink()
        def boom(a, b):
            seen.append(self.app.dashboard()['activity']); raise OSError('disk full /secret')
        with mock.patch.object(media, 'move_file', boom):
            self.app.media_tick()
        self.assertEqual(seen[-1][0]['kind'], 'moving')
        self.assertEqual(self.app.dashboard()['activity'], [])
        self.assertTrue(self.one('SELECT move_error FROM jobs'))

    def test_cross_filesystem_copy_reports_moving_while_copying(self):
        src = self.media_app(); seen = []
        real_replace = os.replace; state = {'first': True}
        def replace(a, b):
            if state['first'] and a == str(src):
                state['first'] = False; raise OSError(18, 'cross-device')
            return real_replace(a, b)
        real_copy = media.shutil.copyfileobj
        def copy(a, b, *args):
            seen.append(self.app.dashboard()['activity']); return real_copy(a, b, *args)
        with mock.patch.object(media.os, 'replace', replace), mock.patch.object(media.shutil, 'copyfileobj', copy):
            self.app.media_tick()
        self.assertEqual([a['kind'] for a in seen[0]], ['moving'])
        self.assertFalse(src.exists())
        self.assertEqual(self.app.dashboard()['activity'], [])

    def test_activity_is_thread_safe_and_bounded(self):
        self.add('aw', 'x', [ep(1, 1)])
        errors = []
        def work():
            try:
                for _ in range(50):
                    with self.app._activity('scanning', provider_id='aw', series_title='X'): self.app.dashboard()
            except Exception as e: errors.append(e)
        ts = [threading.Thread(target=work) for _ in range(8)]
        [t.start() for t in ts]; [t.join() for t in ts]
        self.assertEqual(errors, [])
        self.assertEqual(self.app.dashboard()['activity'], [])
        with self.assertRaises(RuntimeError):
            with self.app._activity('scanning', provider_id='aw'): raise RuntimeError()
        self.assertEqual(self.app.dashboard()['activity'], [])

    def mixed(self):
        self.add('aw', 'x', [ep(1, n) for n in range(1, 6)], languages=['de'])
        self.add('bs', 'y', [ep(1, n) for n in range(1, 5)], languages=['de'])
        pz = self.add('aw', 'paused', [ep(1, 1)])
        self.app.set_series(pz, active=0)
        self.sql("UPDATE episodes SET ignored=1 WHERE id=(SELECT e.id FROM episodes e JOIN series s ON s.id=e.series_id WHERE s.slug='x' AND e.season=1 AND e.episode=2)")
        self.set_status(self.job('x', 1, 4), 'new', attempts=1, next_try=0)        # retry tier, eligible
        self.set_status(self.job('y', 1, 1), 'new', attempts=2, next_try=0)        # retry tier, eligible
        self.set_status(self.job('y', 1, 3), 'new', attempts=1, next_try=99999)    # deferred
        self.set_status(self.job('x', 1, 5), 'new', rounds=1, next_try=99999)      # deferred
        # a job whose language was dropped by series preferences stays out of scheduling
        self.sql("INSERT INTO jobs(episode_id,lang,created_at) SELECT id,'en',1 FROM episodes e WHERE e.series_id=(SELECT id FROM series WHERE slug='y') AND e.episode=4")
        self.sql("INSERT INTO episode_langs VALUES((SELECT id FROM episodes e WHERE e.series_id=(SELECT id FROM series WHERE slug='y') AND e.episode=4),'en','p',1)")

    def run_scheduler(self):
        order = []
        for _ in range(30):
            r = self.app.tick()
            if r.get('state') == 'submitted':
                order.append(r['job_id'])
                name=f"owned-fixture-{r['job_id']}.mkv"
                (Path(self.tmp.name)/name).write_bytes(b'finished scheduler fixture')
                self.jd.links[0].update(name=name, finished=True, running=False, saveTo=self.tmp.name)
            elif r.get('state') == 'idle': break
        return order

    def test_next_jobs_match_real_scheduler_order_without_touching_cursor(self):
        self.mixed()
        self.sql("INSERT OR REPLACE INTO meta VALUES('scheduler:last_provider','aw')")
        before = self.one("SELECT value FROM meta WHERE key='scheduler:last_provider'")
        self.forbid_full_scan()
        real = self.app.dashboard(limit=50)
        self.assertEqual(self.one("SELECT value FROM meta WHERE key='scheduler:last_provider'"), before)
        self.assertEqual(len(self.app.dashboard(limit=3)['next_jobs']), 3)
        self.assertEqual([j['id'] for j in self.app.dashboard(limit=3)['next_jobs']], [j['id'] for j in real['next_jobs']][:3])
        self.assertEqual(real['deferred_count'], 2)
        self.assertEqual(self.app.dashboard(provider='aw')['deferred_count'], 1)
        del self.app.list_jobs, self.jd.snapshot
        self.jd.snapshot = fixtures.JD.snapshot.__get__(self.jd)
        expected = [j['id'] for j in real['next_jobs']]
        self.assertEqual(self.run_scheduler(), expected)
        self.assertEqual(len(expected), 6)
        self.assertEqual([j['phase'] for j in real['next_jobs']][:1], ['ready'])

    def test_next_jobs_provider_filter_keeps_own_order_and_limit_zero(self):
        self.mixed()
        full = [j['id'] for j in self.app.dashboard(limit=50)['next_jobs']]
        own = [j['id'] for j in self.app.dashboard(provider='bs', limit=50)['next_jobs']]
        self.assertEqual(own, [i for i in full if i in set(own)])
        self.assertTrue(own and all(j['provider_id'] == 'bs' for j in self.app.dashboard(provider='bs')['next_jobs']))
        self.assertEqual(self.app.dashboard(limit=0)['next_jobs'], [])
        with self.assertRaises(ValueError): self.app.dashboard(provider='zz')

    def test_next_jobs_bounded_even_with_many_jobs(self):
        self.add('aw', 'big', [ep(1, n) for n in range(1, 401)])
        d = self.app.dashboard(limit=5)
        self.assertEqual(len(d['next_jobs']), 5)
        self.assertEqual([j['episode'] for j in d['next_jobs']], [1, 2, 3, 4, 5])


if __name__ == '__main__':
    unittest.main()
