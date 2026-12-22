"""Representative synthetic NAS scale, actual SQL/Application/HTTP rendering.

No provider/JD calls, real user database, files or credentials are used.
"""
import http.client
import json
from pathlib import Path
import tempfile
import threading
import unittest

from media_watcher import config, db, web
from media_watcher.services import Application


class NoExternalCalls:
    def snapshot(self):
        raise AssertionError('UI must not probe JDownloader')


class UIScaleTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.tmp.cleanup)
        cfg = config.load({'MW_CONFIG':str(Path(cls.tmp.name)/'absent'),
                           'MW_DB':str(Path(cls.tmp.name)/'ui.db'),
                           'MW_QUEUE_INTERVAL':'0','MW_SCAN_INTERVAL':'0','MW_MEDIA_INTERVAL':'0'})
        cls.app = Application(cfg,jd=NoExternalCalls(),clock=lambda:1000)
        with cls.app.connection() as conn, db.transaction(conn):
            conn.executemany('INSERT INTO series(id,provider_id,slug,title,languages,active,added_at) VALUES(?,?,?,?,?,1,0)',
                [(sid,'aw' if sid%2 else 'bs',f'show-{sid}','Counter One' if sid==1 else f'Fixture {sid}','["de"]') for sid in range(1,530)])
            episodes, jobs = [], []
            for eid in range(1,26200):
                sid = 1 if eid<=15 else 2+(eid-16)%528
                number = eid if eid<=15 else 1+(eid-16)//528
                episodes.append((eid,sid,f'https://fixture.invalid/{eid}',number))
                done = eid<=11 if eid<=15 else eid%5!=0
                jobs.append((eid,eid,'done' if done else 'new', '/media/synthetic.mkv' if done else None))
            conn.executemany('INSERT INTO episodes(id,series_id,url,season,episode,first_seen) VALUES(?,?,?,1,?,0)',episodes)
            conn.executemany("INSERT INTO episode_langs(episode_id,lang,path,first_seen) VALUES(?,'de',?,0)",
                             [(row[0],row[2]) for row in episodes])
            conn.executemany("INSERT INTO jobs(id,episode_id,lang,status,media_file,created_at) VALUES(?,?,'de',?,?,0)",jobs)
        cls.stop = threading.Event()
        cls.server = web.create_server(cls.app,dict(host='127.0.0.1',port=0,jd_web=''),cls.stop)
        cls.thread = threading.Thread(target=cls.server.serve_forever,daemon=True)
        cls.thread.start()
        cls.addClassCleanup(cls.shutdown)

    @classmethod
    def shutdown(cls):
        cls.stop.set(); cls.server.shutdown(); cls.server.server_close(); cls.thread.join(3)

    def get(self,path):
        conn = http.client.HTTPConnection('127.0.0.1',self.server.server_port,timeout=10)
        try:
            conn.request('GET',path)
            response = conn.getresponse()
            return response.status,response.read().decode()
        finally: conn.close()

    def test_large_queue_history_and_series_detail_have_bounded_dom(self):
        for path in ('/queue','/history','/errors','/series/2'):
            with self.subTest(path=path):
                status,body = self.get(path)
                self.assertEqual(status,200)
                self.assertLess(len(body.encode()),80000)
                self.assertLessEqual(body.count('<form '),103)
                self.assertLessEqual(body.count('<tr>'),51)
        body = self.get('/queue')[1]
        self.assertNotIn('/jobs/1/retry',body)
        self.assertNotIn('location.reload',body)

    def test_series_counter_is_distinct_episodes_and_paginated(self):
        status,body = self.get('/series')
        self.assertEqual(status,200)
        self.assertIn('<td>11/15</td>',body)
        self.assertLessEqual(body.count('<tr>'),51)
        self.assertIn('529 Einträge',body)

    def test_api_is_bounded_even_with_full_import_size(self):
        status,body = self.get('/api/status')
        self.assertEqual(status,200)
        value = json.loads(body)
        self.assertEqual(value['pagination']['series']['total'],529)
        self.assertEqual(value['pagination']['jobs']['total'],26199)
        self.assertLessEqual(len(value['jobs']),50)
        self.assertLessEqual(len(value['series']),50)
        self.assertLess(len(body.encode()),100000)
        self.assertNotIn('https://fixture.invalid',body)
        self.assertNotIn('/media/synthetic.mkv',body)

    def test_disabled_workers_are_visible_on_the_homepage(self):
        status,body = self.get('/')
        self.assertEqual(status,200)
        self.assertIn('<h1>Status</h1>',body)
        self.assertIn('deaktiviert',body)
        self.assertIn('Als Nächstes',body)
        self.assertLess(len(body.encode()),20000)


if __name__ == '__main__':
    unittest.main()
