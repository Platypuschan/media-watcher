"""Failover exhaustion must release the episode slot, including one-hoster jobs.

Shared unchanged between aw-watch and bs-watch. API and clock are simulated;
state files, CLI JSON generation and watcher DB transitions use production code.
"""
import contextlib
import io
import json
import os
import sys
import subprocess
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_regressions import OPTION, PREFIX, ROOT, WATCHER, load_module


class HosterExhaustionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.m = load_module(WATCHER, 'watch_exhaustion', {PREFIX + '_WATCH_CONFIG': os.devnull})
        self.m.CFG.update(db=self.tmp.name + '/watch.db', languages=['de'])
        self.db = self.m.db_open()
        self.addCleanup(self.db.close)
        self.db.execute(f"INSERT INTO series(id,slug,title,{OPTION},added_at) VALUES(1,'show','Show',1,0)")
        self.jobs = []
        for ep in (1, 2):
            eid = self.db.execute("INSERT INTO episodes(series_id,url,season,episode,first_seen) VALUES(1,?,1,?,0)",
                                  (f'/e{ep}', ep)).lastrowid
            self.jobs.append(self.db.execute("INSERT INTO jobs(episode_id,lang,status,created_at) VALUES(?,'de','new',0)",
                                             (eid,)).lastrowid)
        self.db.commit()

    def row(self, jid):
        return self.db.execute('SELECT * FROM jobs WHERE id=?', (jid,)).fetchone()

    def prepare(self, count=1, **cfg):
        self.now = 1000000
        self.jd = load_module(ROOT / 'jdctl/jdctl.py', 'jd_exhaustion', {'JDCTL_CONFIG': os.devnull})
        self.jd.CFG.update(autopush=False, max_link_minutes=0)
        self.jd.CFG.update(cfg)
        self.jd.STATE_PATH = str(self.tmp.name + '/jd-state.json')
        self.links = {10 + n: dict(uuid=10 + n, packageUUID=1, name=f'{n}.mp4',
                                  enabled=n == 0, running=False, status='Hosterprobleme', bytesLoaded=0)
                      for n in range(count)}
        group = dict(package='Episode', key='', created=self.now, active=10, tried=[], progress=None,
                     links=[dict(uuid=u, name=l['name'], lang='de') for u, l in self.links.items()])
        with self.jd.state_lock():
            self.jd.save_state({'groups': [group], 'lg_seen': {}})
        self.jd.dl_links = lambda *a: list(self.links.values())
        self.jd.dl_packages = lambda: [dict(uuid=1, name='Episode', saveTo='/output')]
        self.jd.api = self.api
        self.db.execute("UPDATE jobs SET status='queued', queued_at=?, link_uuids=? WHERE id=?",
                        (self.now, json.dumps(list(self.links)), self.jobs[0]))
        self.db.commit()

    def api(self, path, *args):
        if path == 'downloadsV2/setEnabled':
            enabled, uuids, _ = args
            for u in uuids:
                self.links[u]['enabled'] = enabled
                if not enabled:
                    self.links[u]['running'] = False
        return 'RUNNING'

    def watch(self, seconds):
        self.now += seconds
        with patch.object(self.jd.time, 'time', return_value=self.now), contextlib.redirect_stdout(io.StringIO()):
            self.jd.watch_once()

    def json_links(self):
        args = SimpleNamespace(state='all', pkg=None, name=None, host=None, lang=None, json=True)
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.jd.cmd_dl_list(args)
        return {l['uuid']: l for l in json.loads(output.getvalue())}

    def check(self, **kw):
        with patch.object(self.m, 'jd_links', side_effect=self.json_links), \
             patch.object(self.m.time, 'time', return_value=self.now), patch.object(self.m, 'log'), \
             patch.object(self.m.subprocess, 'run', return_value=SimpleNamespace(returncode=0)) as run:
            self.m.check(self.db, **kw)
        return run

    def test_only_hoster_exhausted_releases_slot_without_grace(self):
        self.prepare()
        self.watch(0)
        self.watch(61)
        self.check()
        first = self.row(self.jobs[0])
        self.assertEqual((first['status'], first['attempts'], first['link_uuids']), ('new', 1, None))
        self.assertGreater(first['next_try'], self.now)
        selected = []
        with patch.object(self.m, 'jd_links', side_effect=self.json_links), \
             patch.object(self.m.time, 'time', return_value=self.now), \
             patch.object(self.m, 'queue_job', side_effect=lambda db, j, dry=False: selected.append(j['id'])):
            self.m.queue(self.db)
        self.assertEqual(selected, [self.jobs[1]])

    def test_new_defaults_do_not_wait_an_hour(self):
        self.prepare()
        self.assertEqual(self.jd.DEFAULT_CONFIG['problem_minutes'], 1)
        self.assertEqual(self.jd.DEFAULT_CONFIG['stall_minutes'], 3)

    def test_two_hosters_are_tried_before_slot_is_released(self):
        self.prepare(count=2)
        self.watch(0)
        self.watch(61)
        self.check()
        self.assertEqual(self.row(self.jobs[0])['status'], 'queued')
        self.assertTrue(self.links[11]['enabled'])
        self.watch(0)
        self.watch(61)
        self.check()
        self.assertEqual(self.row(self.jobs[0])['status'], 'new')

    def test_manual_disable_is_not_exhaustion(self):
        self.prepare()
        self.links[10]['enabled'] = False
        self.watch(0)
        self.check()
        self.assertFalse(self.json_links()[10]['failover_exhausted'])
        self.assertEqual(self.row(self.jobs[0])['status'], 'queued')

    def test_reenabled_link_overrides_stale_exhaustion(self):
        self.prepare(count=2)
        self.watch(0)
        self.watch(61)
        self.watch(0)
        self.watch(61)
        self.links[11]['enabled'] = True
        self.check()
        self.assertFalse(any(l['failover_exhausted'] for l in self.json_links().values()))
        self.assertEqual(self.row(self.jobs[0])['status'], 'queued')

    def test_exhausted_dry_run_changes_nothing(self):
        self.prepare()
        self.watch(0)
        self.watch(61)
        run = self.check(dry_run=True)
        run.assert_not_called()
        self.assertEqual((self.row(self.jobs[0])['status'], self.row(self.jobs[0])['attempts']), ('queued', 0))

    def test_finished_video_wins_over_exhaustion(self):
        self.prepare()
        self.watch(0)
        self.watch(61)
        self.links[10]['finished'] = True
        self.check()
        self.assertEqual(self.row(self.jobs[0])['status'], 'done')

    def test_failed_cleanup_keeps_job_for_retry(self):
        self.prepare()
        self.watch(0)
        self.watch(61)
        for result in (SimpleNamespace(returncode=1), OSError('API unavailable'),
                       subprocess.TimeoutExpired('jdctl', 120)):
            with self.subTest(result=result), patch.object(self.m, 'jd_links', side_effect=self.json_links), \
                 patch.object(self.m.time, 'time', return_value=self.now), patch.object(self.m, 'log'), \
                 patch.object(self.m.subprocess, 'run', side_effect=[result]):
                self.m.check(self.db)
            self.assertEqual((self.row(self.jobs[0])['status'], self.row(self.jobs[0])['attempts']), ('queued', 0))
        self.check()
        self.assertEqual(self.row(self.jobs[0])['status'], 'new')

    def test_permanent_cleanup_failure_respects_job_time_limit(self):
        for result in (SimpleNamespace(returncode=1), OSError('API unavailable'),
                       subprocess.TimeoutExpired('jdctl', 120)):
            with self.subTest(result=result):
                self.prepare()
                self.db.execute('UPDATE jobs SET attempts=0, rounds=0 WHERE id=?', (self.jobs[0],))
                self.db.commit()
                self.watch(0)
                self.watch(61)
                self.now += (self.m.CFG['max_job_minutes'] + 1) * 60
                with patch.object(self.m, 'jd_links', side_effect=self.json_links), \
                     patch.object(self.m.time, 'time', return_value=self.now), patch.object(self.m, 'log'), \
                     patch.object(self.m.subprocess, 'run', side_effect=[result]):
                    self.m.check(self.db)
                self.assertEqual(self.row(self.jobs[0])['status'], 'new')
                self.assertIn('Bereinigung', self.row(self.jobs[0])['error'])
                self.assertFalse(self.links[10]['enabled'])

    def test_cleanup_failure_with_disabled_job_time_limit_keeps_job_queued(self):
        self.prepare()
        self.m.CFG['max_job_minutes'] = 0
        self.watch(0)
        self.watch(61)
        self.now += 30 * 24 * 60 * 60
        for result in (SimpleNamespace(returncode=1), OSError('API unavailable'),
                       subprocess.TimeoutExpired('jdctl', 120)):
            with self.subTest(result=result), patch.object(self.m, 'jd_links', side_effect=self.json_links), \
                 patch.object(self.m.time, 'time', return_value=self.now), patch.object(self.m, 'log'), \
                 patch.object(self.m.subprocess, 'run', side_effect=[result]):
                self.m.check(self.db)
            self.assertEqual((self.row(self.jobs[0])['status'], self.row(self.jobs[0])['attempts']), ('queued', 0))

    def test_keep_failed_links_still_releases_slot(self):
        self.prepare()
        self.m.CFG['remove_failed_links'] = False
        self.watch(0)
        self.watch(61)
        run = self.check()
        run.assert_not_called()
        self.assertEqual(self.row(self.jobs[0])['status'], 'new')

    def test_controller_stop_resets_stall_clock(self):
        self.prepare(stall_minutes=3)
        self.links[10].update(status='', running=True)
        self.watch(0)
        with patch.object(self.jd, 'api', return_value='STOPPED'):
            self.watch(600)
        self.watch(0)
        self.check()
        self.assertEqual(self.row(self.jobs[0])['status'], 'queued')
        self.watch(181)
        self.check()
        self.assertEqual(self.row(self.jobs[0])['status'], 'new')

    def test_exhaustion_does_not_leak_to_other_groups(self):
        self.prepare()
        self.watch(0)
        self.watch(61)
        self.links[99] = dict(uuid=99, packageUUID=2, name='foreign.mp4', enabled=False, running=False)
        self.jd.dl_packages = lambda: [dict(uuid=1, name='Episode'), dict(uuid=2, name='Foreign')]
        exported = self.json_links()
        self.assertTrue(exported[10]['failover_exhausted'])
        self.assertFalse(exported[99]['failover_exhausted'])
        run = self.check()
        self.assertEqual(run.call_args.args[0], [self.m.CFG['jdctl'], 'dl', 'rm', '10'])

    def test_running_retry_does_not_reset_no_progress_timer(self):
        self.prepare(stall_minutes=3)
        self.links[10]['status'] = 'Warte auf Download'
        self.watch(0)
        self.links[10]['running'] = True
        self.watch(60)
        self.links[10]['running'] = False
        self.watch(60)
        self.links[10]['running'] = True
        self.watch(61)
        self.check()
        self.assertEqual(self.row(self.jobs[0])['status'], 'new')

    def test_real_progress_keeps_slow_download_active(self):
        self.prepare(stall_minutes=3)
        self.links[10].update(status='Downloading', running=True)
        for _ in range(10):
            self.links[10]['bytesLoaded'] = (_ + 1) * 10
            self.watch(120)
            self.check()
            self.assertTrue(self.links[10]['enabled'])
            self.assertEqual(self.row(self.jobs[0])['status'], 'queued')

    def test_retry_resetting_byte_counter_does_not_count_as_progress(self):
        self.prepare(stall_minutes=3)
        self.links[10].update(status='', bytesLoaded=100)
        self.watch(0)
        for loaded in (0, 100, 0, 100):
            self.links[10]['bytesLoaded'] = loaded
            self.watch(60)
        self.check()
        self.assertEqual(self.row(self.jobs[0])['status'], 'new')


if __name__ == '__main__':
    unittest.main()
