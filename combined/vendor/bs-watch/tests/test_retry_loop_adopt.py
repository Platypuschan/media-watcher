"""Wiederholschleife (max_link_minutes) und von Hand geladene Folgen (manual_match, check, adopt).

Die Datei ist in aw-watch und bs-watch identisch.
"""
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_regressions import OPTION, PREFIX, ROOT, WATCHER, load_module  # noqa: E402

JDCTL = ROOT / 'jdctl' / 'jdctl.py'


def jd_module(**cfg):
    jd = load_module(JDCTL, 'jd_loop', {'JDCTL_CONFIG': os.devnull})
    jd.CFG.update(cfg)
    return jd


class RetryLoopTest(unittest.TestCase):
    def run_watch(self, since_ago, limit=120):
        jd = jd_module(max_link_minutes=limit, autopush=False, stall_minutes=0)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        jd.STATE_PATH = str(Path(tmp.name) / 'state.json')
        now = time.time()
        links = {1: dict(uuid=1, name='a.mp4', enabled=True, running=True, status='Retry', bytesLoaded=5),
                 2: dict(uuid=2, name='b.mp4', enabled=False)}
        with jd.state_lock():
            jd.save_state({'groups': [{'package': 'P', 'key': '', 'created': now - since_ago,
                                       'links': [{'uuid': 1, 'name': 'a', 'lang': 'de'}, {'uuid': 2, 'name': 'b', 'lang': 'de'}],
                                       'active': 1, 'tried': [], 'progress': None}], 'lg_seen': {}})
        calls = []
        jd.dl_links = lambda: list(links.values())
        jd.api = lambda *a: calls.append(a) or 'RUNNING'
        jd.watch_once()
        return jd, calls

    def test_endless_retry_switches_to_next_hoster_after_limit(self):
        jd, calls = self.run_watch(since_ago=121 * 60)
        self.assertIn(('downloadsV2/setEnabled', False, [1], []), calls)
        self.assertIn(('downloadsV2/setEnabled', True, [2], []), calls)
        with jd.state_lock():
            g = jd.load_state()['groups'][0]
        self.assertEqual(g['active'], 2)
        self.assertGreater(g['since'], time.time() - 60)       # Zeitlimit beginnt für den neuen Link neu

    def test_within_limit_or_disabled_nothing_happens(self):
        for ago, limit in ((30 * 60, 120), (10 ** 6, 0)):
            _, calls = self.run_watch(since_ago=ago, limit=limit)
            self.assertFalse([c for c in calls if c[0] == 'downloadsV2/setEnabled'], (ago, limit))


class HosterProblemTest(unittest.TestCase):
    def run_watch(self, ago, status='Connection problems.', loaded=0, problem=True):
        jd = jd_module(max_link_minutes=0, autopush=False, stall_minutes=0, problem_minutes=10)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        jd.STATE_PATH = str(Path(tmp.name) / 'state.json')
        now = time.time()
        links = {1: dict(uuid=1, name='a.mp4', enabled=True, running=False, status=status, bytesLoaded=loaded),
                 2: dict(uuid=2, name='b.mp4', enabled=False)}
        with jd.state_lock():
            jd.save_state({'groups': [{'package': 'P', 'key': '', 'created': now,
                                       'links': [{'uuid': 1, 'name': 'a', 'lang': 'de'}, {'uuid': 2, 'name': 'b', 'lang': 'de'}],
                                       'active': 1, 'tried': [], 'progress': None,
                                       'problem': [1, 0, now - ago] if problem else None}], 'lg_seen': {}})
        calls = []
        jd.dl_links = lambda: list(links.values())
        jd.api = lambda *a: calls.append(a) or 'RUNNING'
        jd.watch_once()
        return jd, calls

    def test_problem_for_long_without_progress_switches_hoster(self):
        _, calls = self.run_watch(11 * 60)
        self.assertIn(('downloadsV2/setEnabled', True, [2], []), calls)

    def test_short_problem_or_progress_or_other_status_does_not_switch(self):
        for kw in (dict(ago=3 * 60), dict(ago=11 * 60, loaded=500), dict(ago=11 * 60, status='Waiting 30s', problem=False)):
            _, calls = self.run_watch(**kw)
            self.assertFalse([c for c in calls if c[0] == 'downloadsV2/setEnabled'], kw)

    def test_first_sighting_starts_clock(self):
        jd, calls = self.run_watch(0, problem=False)
        self.assertFalse(calls and [c for c in calls if c[0] == 'downloadsV2/setEnabled'])
        with jd.state_lock():
            self.assertIsNotNone(jd.load_state()['groups'][0]['problem'])


class ManualDownloadTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.m = load_module(WATCHER, 'watch_manual', {PREFIX + '_WATCH_CONFIG': os.devnull})
        self.m.CFG.update(db=str(Path(self.tmp.name) / 'w.db'), languages=['de'])
        self.db = self.m.db_open()
        self.addCleanup(self.db.close)
        self.db.execute(f"INSERT INTO series(id,slug,title,{OPTION},added_at) VALUES(1,'x','The Big Show',1,0)")
        self.eid = self.db.execute("INSERT INTO episodes(series_id,url,season,episode,first_seen) VALUES(1,'/e',1,2,0)").lastrowid
        self.jid = self.db.execute("INSERT INTO jobs(episode_id,lang,status,created_at,package,link_uuids,queued_at) "
                                   "VALUES(?,?,?,0,?,?,0)", (self.eid, 'de', 'queued', 'Big - S01E02 [DE]', '[10]')).lastrowid
        self.db.commit()
        self.job = self.m.job_info(self.db, self.jid)

    def link(self, **kw):
        base = dict(uuid=99, name='The.Big.Show.S01E02.mp4', package='x', state='finished', saveTo='/output/x', enabled=True)
        base.update(kw)
        return base

    def test_manual_match_rules(self):
        mm = self.m.manual_match
        self.assertTrue(mm(self.job, self.link()))
        self.assertTrue(mm(self.job, self.link(name='abc.mp4', package='Big - S01E02 [DE]')))
        self.assertTrue(mm(self.job, self.link(name='big show 1x02 720p.mkv')))
        self.assertFalse(mm(self.job, self.link(name='The.Big.Show.S01E03.mp4')))
        self.assertFalse(mm(self.job, self.link(name='Other.Series.S01E02.mp4')))
        self.assertFalse(mm(self.job, self.link(name='The.Big.Show.S01E12.mp4')))

    def run_check(self, links):
        with patch.object(self.m, 'jd_links', return_value={l['uuid']: l for l in links}), \
             patch.object(self.m.subprocess, 'run') as run, patch.object(self.m, 'log'):
            self.m.check(self.db)
        return run

    def test_check_adopts_manual_finished_file_and_removes_looping_link(self):
        looping = dict(uuid=10, name='x.mp4', state='running', enabled=True, saveTo='/output/x')
        run = self.run_check([looping, self.link()])
        row = self.db.execute('SELECT status, file FROM jobs WHERE id=?', (self.jid,)).fetchone()
        self.assertEqual(row['status'], 'done')
        self.assertEqual(row['file'], '/output/x/The.Big.Show.S01E02.mp4')
        self.assertIn('10', run.call_args[0][0])               # jdctl dl rm 10

    def test_check_ignores_files_of_other_jobs_and_unrelated_files(self):
        self.db.execute("INSERT INTO jobs(episode_id,lang,status,created_at,link_uuids) VALUES(?,?,?,0,'[99]')",
                        (self.eid, 'en', 'done'))
        self.db.commit()
        looping = dict(uuid=10, name='x.mp4', state='running', enabled=True, saveTo='/output/x')
        self.run_check([looping, self.link()])                  # 99 gehört schon einem anderen Job
        self.assertEqual(self.db.execute('SELECT status FROM jobs WHERE id=?', (self.jid,)).fetchone()[0], 'queued')

    def test_adopt_command_marks_job_done(self):
        a = SimpleNamespace(id=self.jid, link=99)
        with patch.object(self.m, 'jd_links', return_value={99: self.link(name='z.mp4')}), patch.object(self.m, 'log'):
            self.m.cmd_adopt(self.db, a)
        row = self.db.execute('SELECT status, file, link_uuids FROM jobs WHERE id=?', (self.jid,)).fetchone()
        self.assertEqual((row['status'], row['file'], json.loads(row['link_uuids'])), ('done', '/output/x/z.mp4', [99]))
        with patch.object(self.m, 'jd_links', return_value={}), self.assertRaises(SystemExit):
            self.m.cmd_adopt(self.db, a)


if __name__ == '__main__':
    unittest.main()
