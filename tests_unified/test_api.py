"""Loopback tests of the /api/v1 JSON API and the MW_WEB_UI switch (fake Application, real HTTP)."""
import base64
import http.client
import json
import threading
import unittest

from media_watcher import config, web
from tests_unified.test_web import FakeApplication


class ApiTest(unittest.TestCase):
    web_ui = True

    def setUp(self):
        self.app = FakeApplication()
        self.app.series = [dict(id=i, provider_id='aw' if i % 2 else 'bs', title=f'Show {i}', languages='["de"]',
                                completed_episodes=1, total_episodes=2, secret_path='/SECRET') for i in range(1, 6)]
        self.stop = threading.Event()
        self.server = web.create_server(self.app, {'host': '127.0.0.1', 'port': 0, 'jd_web': '',
                                                   'web_ui': self.web_ui}, self.stop)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.host = '127.0.0.1:%s' % self.server.server_port

    def tearDown(self):
        self.stop.set(); self.server.shutdown(); self.server.server_close(); self.thread.join(2)

    def req(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection(self.host, timeout=3)
        data = json.dumps(body) if body is not None and not isinstance(body, (str, bytes)) else body
        hdrs = dict(headers or {})
        if isinstance(body, dict) or isinstance(body, list):
            hdrs.setdefault('Content-Type', 'application/json')
        conn.request(method, path, data, hdrs)
        r = conn.getresponse(); text = r.read().decode(); conn.close()
        try:
            return r.status, json.loads(text)
        except ValueError:
            return r.status, text


class ApiReadTest(ApiTest):
    def test_series_list_is_filtered_paged_and_redacted(self):
        code, doc = self.req('GET', '/api/v1/series?per_page=2&page=2')
        self.assertEqual(code, 200)
        self.assertEqual((doc['total'], doc['pages'], doc['page'], len(doc['items'])), (5, 3, 2, 2))
        self.assertEqual(doc['items'][0]['languages'], ['de'])
        self.assertNotIn('SECRET', json.dumps(doc))
        code, doc = self.req('GET', '/api/v1/series?provider=aw')
        self.assertEqual(doc['total'], 3)
        self.assertEqual(self.req('GET', '/api/v1/series?provider=evil')[0], 400)
        self.assertEqual(self.req('GET', '/api/v1/series?page=0')[0], 400)
        self.assertEqual(self.req('GET', '/api/v1/series?per_page=99999')[1]['per_page'], 200)

    def test_series_detail_and_missing(self):
        code, doc = self.req('GET', '/api/v1/series/2')
        self.assertEqual(code, 200)
        self.assertEqual(doc['series']['title'], 'Show 2')
        self.assertIn('items', doc['jobs'])
        self.assertEqual(self.req('GET', '/api/v1/series/99')[0], 404)

    def test_jobs_views_and_job_redaction(self):
        rows = [dict(id=1, provider_id='aw', status='queued', phase='queued', series_title='A', file='/SECRET', url='SECRET-URL'),
                dict(id=2, provider_id='aw', status='failed', series_title='B', error='SECRET-ERROR')]
        self.app.list_jobs = lambda **kw: rows
        code, doc = self.req('GET', '/api/v1/jobs?view=queue')
        self.assertEqual([j['id'] for j in doc['items']], [1])
        code, doc = self.req('GET', '/api/v1/jobs?view=errors')
        self.assertEqual(doc['items'][0]['error'], 'Dependency/action error')
        self.assertNotIn('SECRET', json.dumps(self.req('GET', '/api/v1/jobs?view=all')[1]))
        self.assertEqual(self.req('GET', '/api/v1/jobs?view=evil')[0], 400)
        self.assertEqual(self.req('GET', '/api/v1/jobs?view=series')[0], 400)

    def test_status_and_settings_never_expose_secrets(self):
        self.assertEqual(self.req('GET', '/api/v1/status')[0], 200)
        code, doc = self.req('GET', '/api/v1/settings')
        self.assertEqual(code, 200)
        self.assertEqual(doc['settings']['global'], {'queue_interval': 15})
        self.assertEqual(doc['settings']['aw'], {'languages': ['de']})
        self.assertEqual(doc['schema']['provider']['max_attempts'], 'int')
        self.assertNotIn('NEVER-EXPOSE', json.dumps(doc))
        self.assertEqual(self.req('GET', '/api/v1/nope')[0], 404)


class ApiWriteTest(ApiTest):
    def test_every_action_reaches_the_application(self):
        self.assertEqual(self.req('POST', '/api/v1/series', {'provider': 'aw', 'value': 'slug', 'languages': ['de'],
                                                            'start_season': 2, 'include_extras': True})[0], 201)
        self.assertEqual(self.req('POST', '/api/v1/series/1/sync', {})[0], 200)
        self.assertEqual(self.req('POST', '/api/v1/series/1/preferences', {'active': False, 'languages': ['de', 'en']})[0], 200)
        self.assertEqual(self.req('POST', '/api/v1/series/1/remove', {})[0], 200)
        self.assertEqual(self.req('POST', '/api/v1/jobs/7/retry', {})[0], 200)
        self.assertEqual(self.req('POST', '/api/v1/jobs/7/skip', {})[0], 200)
        self.assertEqual(self.req('POST', '/api/v1/jobs/8/resolve', {'action': 'skip', 'acknowledge_unobserved': True})[0], 200)
        self.assertEqual(self.req('POST', '/api/v1/settings/aw', {'max_attempts': 5, 'retry_minutes': 30.5})[0], 200)
        self.assertEqual(self.req('POST', '/api/v1/settings/global', {'queue_interval': 20})[0], 200)
        calls = [c for c in self.app.calls]
        self.assertEqual(calls[0][:3], ('add', 'aw', 'slug'))
        self.assertEqual(calls[0][3]['start_season'], 2)
        self.assertIn(('sync', 1), calls)
        self.assertIn(('prefs', 1, {'active': False, 'languages': ['de', 'en']}), calls)
        self.assertIn(('remove', 1), calls)
        self.assertIn(('retry', 7), calls)
        self.assertIn(('skip', 7), calls)
        self.assertIn(('resolve', 8, 'skip', True), calls)
        self.assertIn(('settings', 'aw', {'max_attempts': 5, 'retry_minutes': 30.5}), calls)
        self.assertIn(('settings', 'global', {'queue_interval': 20.0}), calls)

    def test_invalid_input_is_rejected_without_calling_the_application(self):
        bad = [('/api/v1/series', {'provider': 'x', 'value': 'a'}),
               ('/api/v1/series', {'provider': 'aw', 'value': ''}),
               ('/api/v1/series', {'provider': 'aw', 'value': 'a', 'bogus': 1}),
               ('/api/v1/series/1/preferences', {'active': 'yes'}),
               ('/api/v1/series/1/preferences', {'start_season': -1}),
               ('/api/v1/series/1/preferences', {'start_season': True}),
               ('/api/v1/jobs/8/resolve', {'action': 'delete'}),
               ('/api/v1/jobs/8/resolve', {'action': 'skip', 'acknowledge_unobserved': 'x'}),
               ('/api/v1/settings/aw', {'max_attempts': 2.5}),
               ('/api/v1/settings/aw', {'jellyfin_api_key': 'x'}),
               ('/api/v1/settings/global', {'web_password': 'x'}),
               ('/api/v1/settings/aw', {'retry_minutes': float('inf')}),
               ('/api/v1/settings/aw', {'languages': 'de'})]
        for path, body in bad:
            with self.subTest(path=path, body=body):
                self.assertEqual(self.req('POST', path, body if body.get('retry_minutes') != float('inf') else '{"retry_minutes": Infinity}',
                                          {'Content-Type': 'application/json'})[0], 400)
        self.assertEqual(self.app.calls, [])
        self.assertEqual(self.req('POST', '/api/v1/series/1/preferences', '[]', {'Content-Type': 'application/json'})[0], 400)
        self.assertEqual(self.req('POST', '/api/v1/series/1/preferences', '{bad', {'Content-Type': 'application/json'})[0], 400)
        self.assertEqual(self.req('POST', '/api/v1/unknown', {})[0], 404)

    def test_requires_json_content_type_and_same_origin(self):
        self.assertEqual(self.req('POST', '/api/v1/jobs/1/retry', '{}', {'Content-Type': 'application/x-www-form-urlencoded'})[0], 415)
        self.assertEqual(self.req('POST', '/api/v1/jobs/1/retry', '{}')[0], 415)
        self.assertEqual(self.req('POST', '/api/v1/jobs/1/retry', {}, {'Origin': 'http://evil.example'})[0], 403)
        self.assertEqual(self.req('POST', '/api/v1/jobs/1/retry', {}, {'Origin': 'http://' + self.host})[0], 200)
        self.assertEqual(self.app.calls, [('retry', 1)])

    def test_application_errors_become_json_errors_without_details(self):
        def boom(ident): raise RuntimeError('SECRET /path')
        self.app.retry_job = boom
        code, doc = self.req('POST', '/api/v1/jobs/1/retry', {})
        self.assertEqual(code, 503)
        self.assertNotIn('SECRET', json.dumps(doc))
        def refuse(ident): raise ValueError('Skip active jobs before removing series')
        self.app.remove_series = refuse
        self.assertEqual(self.req('POST', '/api/v1/series/1/remove', {})[0], 400)

    def test_source_website_failure_is_named_without_details(self):
        from media_watcher.providers.http import FetchError
        def missing(*a, **kw): raise FetchError('website request failed: HTTP 404 https://SECRET.example')
        self.app.add_series = missing
        code, doc = self.req('POST', '/api/v1/series', {'provider': 'aw', 'value': 'nope'})
        self.assertEqual(code, 502)
        self.assertIn('Source website', doc['error'])
        self.assertNotIn('SECRET', json.dumps(doc))

    def test_api_key_as_bearer_token(self):
        key = 'k' * 40
        self.server.config.update(web_api_key=key)
        good = {'Authorization': 'Bearer ' + key}
        self.assertEqual(self.req('GET', '/api/v1/series', headers=good)[0], 200)
        self.assertEqual(self.req('POST', '/api/v1/jobs/1/retry', {}, good)[0], 200)
        for bad in ({}, {'Authorization': 'Bearer ' + key[:-1]}, {'Authorization': 'Bearer \xe4'}, {'Authorization': key},
                    {'Authorization': 'Basic ' + base64.b64encode(b':').decode()}):
            with self.subTest(bad=bad):
                self.assertEqual(self.req('GET', '/api/v1/series', headers=bad)[0], 401)
        # Only the key configured: the HTML UI, its forms and the JD proxy must not be an open back door.
        self.server.config['jd_web'] = 'http://127.0.0.1:1'
        for path in ('/', '/settings', '/csrf', '/jd/', '/events', '/healthz'):
            self.assertEqual(self.req('GET', path)[0], 401, path)
        self.assertEqual(self.req('POST', '/jobs/1/retry', 'csrf=x', {'Content-Type': 'application/x-www-form-urlencoded'})[0], 401)
        self.server.config.update(web_user='u', web_password='p')
        basic = {'Authorization': 'Basic ' + base64.b64encode(b'u:p').decode()}
        self.assertEqual(self.req('GET', '/api/v1/series', headers=basic)[0], 200)
        self.assertEqual(self.req('GET', '/api/v1/series', headers=good)[0], 200)

    def test_basic_auth_protects_the_api(self):
        self.server.config.update(web_user='u', web_password='p')
        self.assertEqual(self.req('GET', '/api/v1/series')[0], 401)
        self.assertEqual(self.req('POST', '/api/v1/jobs/1/retry', {})[0], 401)
        auth = {'Authorization': 'Basic ' + base64.b64encode(b'u:p').decode()}
        self.assertEqual(self.req('GET', '/api/v1/series', headers=auth)[0], 200)
        self.assertEqual(self.req('POST', '/api/v1/jobs/1/retry', {}, auth)[0], 200)


class WebUiSwitchTest(ApiTest):
    web_ui = False

    def test_jd_proxy_is_independent_of_the_ui_switch_but_needs_the_key(self):
        self.server.config.update(jd_web='http://127.0.0.1:1', web_api_key='k' * 40)
        self.assertEqual(self.req('GET', '/jd/')[0], 401)
        self.assertEqual(self.req('GET', '/jd/', headers={'Authorization': 'Bearer ' + 'k' * 40})[0], 502)
        self.server.config['jd_web'] = ''
        self.assertEqual(self.req('GET', '/jd/', headers={'Authorization': 'Bearer ' + 'k' * 40})[0], 404)

    def test_html_ui_events_csrf_forms_are_off_but_api_and_health_stay(self):
        for path in ('/', '/status', '/series', '/queue', '/add', '/settings', '/events', '/csrf'):
            with self.subTest(path=path):
                self.assertEqual(self.req('GET', path)[0], 404)
        self.assertEqual(self.req('POST', '/jobs/1/retry', 'csrf=x', {'Content-Type': 'application/x-www-form-urlencoded'})[0], 404)
        self.assertEqual(self.req('GET', '/api/v1/series')[0], 200)
        self.assertEqual(self.req('GET', '/api/status')[0], 200)
        self.assertEqual(self.req('GET', '/healthz')[0] in (200, 503), True)
        self.assertEqual(self.req('POST', '/api/v1/jobs/1/retry', {})[0], 200)


class WebUiConfigTest(unittest.TestCase):
    def load(self, env):
        return config.load(dict(env, MW_CONFIG='/nonexistent/media-watcher.json'))

    def test_api_key_from_environment_is_validated_and_redacted(self):
        self.assertEqual(self.load({})['web_api_key'], '')
        key = 'a1' * 20
        cfg = self.load({'MW_API_KEY': key})
        self.assertEqual(cfg['web_api_key'], key)
        self.assertNotIn(key, json.dumps(config.redact(cfg)))
        for bad in ('HIER-API-KEY-EINTRAGEN', 'short', 'x' * 20 + ' ' + 'y' * 20, '\xe4' * 40):
            with self.assertRaises(ValueError):
                self.load({'MW_API_KEY': bad})

    def test_default_on_and_env_switch(self):
        self.assertTrue(self.load({})['web_ui'])
        for off in ('0', 'false', 'No', 'off'):
            self.assertFalse(self.load({'MW_WEB_UI': off})['web_ui'])
        for on in ('1', 'true', 'YES', 'on'):
            self.assertTrue(self.load({'MW_WEB_UI': on})['web_ui'])
        with self.assertRaises(ValueError):
            self.load({'MW_WEB_UI': 'maybe'})


class ApiRealDatabaseTest(unittest.TestCase):
    """The JSON API against the real Application and SQLite schema (JD never contacted)."""

    def setUp(self):
        import tempfile
        from pathlib import Path
        from media_watcher import db
        from media_watcher.services import Application
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        cfg = config.load({'MW_CONFIG': str(Path(self.tmp.name) / 'absent'), 'MW_DB': str(Path(self.tmp.name) / 'a.db'),
                           'MW_QUEUE_INTERVAL': '0', 'MW_SCAN_INTERVAL': '0', 'MW_MEDIA_INTERVAL': '0'})
        self.app = Application(cfg, clock=lambda: 1000)
        with self.app.connection() as c, db.transaction(c):
            c.execute("INSERT INTO series(id,provider_id,slug,title,languages,active,added_at) VALUES(1,'aw','x','Real Show','[\"de\"]',1,0)")
            c.execute("INSERT INTO episodes(id,series_id,url,season,episode,first_seen) VALUES(1,1,'https://f.invalid/1',1,1,0)")
            c.execute("INSERT INTO episode_langs(episode_id,lang,path,first_seen) VALUES(1,'de','p',0)")
            c.execute("INSERT INTO jobs(id,episode_id,lang,status,created_at) VALUES(1,1,'de','new',0)")
        self.stop = threading.Event()
        self.server = web.create_server(self.app, {'host': '127.0.0.1', 'port': 0, 'jd_web': ''}, self.stop)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True); self.thread.start()
        self.addCleanup(lambda: (self.stop.set(), self.server.shutdown(), self.server.server_close(), self.thread.join(3)))

    def call(self, method, path, body=None):
        conn = http.client.HTTPConnection('127.0.0.1', self.server.server_port, timeout=10)
        try:
            conn.request(method, path, json.dumps(body) if body is not None else None,
                         {'Content-Type': 'application/json'} if body is not None else {})
            r = conn.getresponse(); return r.status, json.loads(r.read().decode())
        finally: conn.close()

    def test_reads_and_actions_round_trip(self):
        code, doc = self.call('GET', '/api/v1/series')
        self.assertEqual((code, doc['items'][0]['title'], doc['items'][0]['languages']), (200, 'Real Show', ['de']))
        code, doc = self.call('GET', '/api/v1/series/1')
        self.assertEqual((code, doc['jobs']['total']), (200, 1))
        code, doc = self.call('GET', '/api/v1/jobs?view=queue')
        self.assertEqual((code, doc['items'][0]['id']), (200, 1))
        self.assertEqual(self.call('POST', '/api/v1/jobs/1/skip', {})[0], 200)
        self.assertEqual(self.call('GET', '/api/v1/jobs?view=queue')[1]['total'], 0)
        self.assertEqual(self.call('GET', '/api/v1/jobs?view=all')[1]['items'][0]['status'], 'skipped')
        self.assertEqual(self.call('POST', '/api/v1/series/1/preferences', {'active': False, 'handle': 'rs'})[0], 200)
        self.assertEqual(self.call('GET', '/api/v1/series/1')[1]['series']['active'] in (0, False), True)
        self.assertEqual(self.call('POST', '/api/v1/settings/aw', {'max_attempts': 7})[0], 200)
        self.assertEqual(self.call('GET', '/api/v1/settings')[1]['settings']['aw']['max_attempts'], 7)
        self.assertEqual(self.call('GET', '/api/v1/series/99')[0], 404)
        self.assertEqual(self.call('POST', '/api/v1/series/99/sync', {})[0] in (404, 503), True)


class SeriesStateTest(unittest.TestCase):
    """Search, state filter, episode filter and bulk retry against the real SQLite schema."""
    setUp = ApiRealDatabaseTest.setUp
    call = ApiRealDatabaseTest.call

    def seed(self):
        from media_watcher import db
        with self.app.connection() as c, db.transaction(c):
            c.execute('DELETE FROM jobs'); c.execute('DELETE FROM episode_langs'); c.execute('DELETE FROM episodes'); c.execute('DELETE FROM series')
            for sid, title, active in [(1, 'Über Alles', 1), (2, 'Complete Show', 1), (3, 'Broken Show', 1), (4, 'Paused Broken', 0), (5, 'Paused Show', 0)]:
                c.execute("INSERT INTO series(id,provider_id,slug,title,languages,active,added_at) VALUES(?,'aw',?,?,'[\"de\"]',?,0)", (sid, 's%d' % sid, title, active))
            # id, series, episode, status, error, move_error
            rows = [(1, 1, 1, 'done', None, None), (2, 1, 2, 'new', None, None), (3, 2, 1, 'done', None, None),
                    (4, 3, 1, 'done', None, None), (5, 3, 2, 'failed', 'x', None), (6, 3, 3, 'new', 'x', None),
                    (7, 3, 4, 'done', None, 'move'), (8, 3, 5, 'new', None, None), (9, 3, 6, 'skipped', 'x', None),
                    (10, 4, 1, 'failed', 'x', None), (11, 5, 1, 'new', None, None)]
            for jid, sid, number, status, error, move_error in rows:
                c.execute('INSERT INTO episodes(id,series_id,url,season,episode,first_seen) VALUES(?,?,?,1,?,0)', (jid, sid, 'https://f.invalid/%d' % jid, number))
                c.execute("INSERT INTO episode_langs(episode_id,lang,path,first_seen) VALUES(?,'de','p',0)", (jid,))
                c.execute("INSERT INTO jobs(id,episode_id,lang,status,error,move_error,attempts,next_try,created_at) VALUES(?,?,'de',?,?,?,2,99999,0)",
                          (jid, jid, status, error, move_error))

    def titles(self, query):
        code, doc = self.call('GET', '/api/v1/series' + query)
        self.assertEqual(code, 200, doc)
        return [s['title'] for s in doc['items']]

    def test_series_states_search_and_filter_before_paging(self):
        self.seed()
        states = {s['title']: (s['state'], s['failed_episodes']) for s in self.call('GET', '/api/v1/series')[1]['items']}
        self.assertEqual(states, {'Über Alles': ('open', 0), 'Complete Show': ('complete', 0), 'Broken Show': ('error', 3),
                                  'Paused Broken': ('error', 1), 'Paused Show': ('paused', 0)})
        self.assertEqual(self.titles('?q=%C3%BCber'), ['Über Alles'])
        self.assertEqual(self.titles('?q=show&state=hide_complete'), ['Broken Show', 'Paused Show'])
        self.assertEqual(self.titles('?state=errors'), ['Broken Show', 'Paused Broken'])
        self.assertEqual(self.titles('?state=open'), ['Über Alles'])
        code, doc = self.call('GET', '/api/v1/series?state=errors&per_page=1&page=2')
        self.assertEqual((doc['total'], doc['pages'], doc['items'][0]['title']), (2, 2, 'Paused Broken'))
        self.assertEqual(self.call('GET', '/api/v1/series?state=evil')[0], 400)
        self.assertEqual(self.call('GET', '/api/v1/series?q=' + 'x' * 201)[0], 400)

    def test_episode_filter_of_one_series(self):
        self.seed()
        def ids(state):
            code, doc = self.call('GET', '/api/v1/series/3?state=' + state)
            self.assertEqual(code, 200, doc)
            self.assertEqual((doc['series']['state'], doc['series']['failed_episodes']), ('error', 3))
            return [j['id'] for j in doc['jobs']['items']]
        self.assertEqual(ids('all'), [4, 5, 6, 7, 8, 9])
        self.assertEqual(ids('hide_complete'), [5, 6, 7, 8, 9])
        self.assertEqual(ids('errors'), [5, 6, 7])
        self.assertEqual(ids('open'), [8])
        self.assertEqual(self.call('GET', '/api/v1/series/3?state=evil')[0], 400)

    def test_retry_failed_resets_only_failed_downloads_of_that_series(self):
        self.seed()
        import tempfile
        from media_watcher import db
        source = tempfile.NamedTemporaryFile(); self.addCleanup(source.close)
        with self.app.connection() as c, db.transaction(c):
            c.execute('UPDATE jobs SET file=? WHERE id=7', (source.name,))  # downloaded file still there
        self.assertEqual(self.call('POST', '/api/v1/series/3/retry_failed', {}), (200, {'ok': True, 'retried': 2}))
        with self.app.connection() as c:
            jobs = {r['id']: (r['status'], r['error'], r['attempts'], r['next_try']) for r in c.execute('SELECT * FROM jobs')}
        self.assertEqual(jobs[5], ('new', None, 0, 0))
        self.assertEqual(jobs[6], ('new', None, 0, 0))
        self.assertEqual(jobs[7][0], 'done')       # downloaded already: the media move is retried by its worker
        self.assertEqual(jobs[9][0], 'skipped')    # deliberately skipped stays skipped
        self.assertEqual(jobs[10], ('failed', 'x', 2, 99999))  # other series untouched
        self.assertEqual(self.call('POST', '/api/v1/series/99/retry_failed', {})[0], 404)


if __name__ == '__main__':
    unittest.main()
