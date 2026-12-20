"""Failsafe gegen hängende Folgen: Zeitlimit je Folge, Zurückstellen statt Aufgeben, spätere Wiederholung.

Die Datei ist in aw-watch und bs-watch identisch.
"""
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_regressions import OPTION, PREFIX, WATCHER, load_module  # noqa: E402


class FailsafeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.m = load_module(WATCHER, 'watch_failsafe', {PREFIX + '_WATCH_CONFIG': os.devnull})
        self.m.CFG.update(db=str(Path(self.tmp.name) / 'w.db'), languages=['de'], max_attempts=2, max_rounds=3,
                          defer_hours=12, retry_minutes=30, max_job_minutes=240, max_queue_per_run=1, max_active=1)
        self.db = self.m.db_open()
        self.addCleanup(self.db.close)
        self.db.execute(f"INSERT INTO series(id,slug,title,{OPTION},added_at) VALUES(1,'x','Show',1,0)")
        self.jobs = []
        for ep in (1, 2):
            eid = self.db.execute("INSERT INTO episodes(series_id,url,season,episode,first_seen) VALUES(1,?,1,?,0)",
                                  (f'/e{ep}', ep)).lastrowid
            self.jobs.append(self.db.execute("INSERT INTO jobs(episode_id,lang,status,created_at) VALUES(?,?,?,0)",
                                             (eid, 'de', 'new')).lastrowid)
        self.db.commit()

    def row(self, jid):
        return self.db.execute('SELECT * FROM jobs WHERE id=?', (jid,)).fetchone()

    def fail(self, jid, **kw):
        with patch.object(self.m, 'log'):
            self.m.fail_job(self.db, self.m.job_info(self.db, jid), 'kaputt', **kw)

    def test_after_max_attempts_job_is_deferred_not_failed(self):
        j = self.jobs[0]
        self.fail(j)
        r = self.row(j)
        self.assertEqual((r['status'], r['attempts'], r['rounds']), ('new', 1, 0))
        self.assertLess(r['next_try'], time.time() + 31 * 60)
        self.fail(j)
        r = self.row(j)
        self.assertEqual((r['status'], r['attempts'], r['rounds']), ('new', 0, 1))
        self.assertGreater(r['next_try'], time.time() + 11 * 3600)

    def test_gives_up_after_max_rounds_and_final_is_immediate(self):
        j = self.jobs[0]
        for _ in range(2 * 3):
            self.fail(j)
        self.assertEqual(self.row(j)['status'], 'failed')
        self.db.execute("UPDATE jobs SET status='queued', attempts=0, rounds=0 WHERE id=?", (j,))
        self.fail(j, final=True)
        self.assertEqual(self.row(j)['status'], 'failed')

    def test_queue_moves_on_to_next_episode_and_returns_to_deferred_one(self):
        first, second = self.jobs
        self.fail(first)
        self.fail(first)                                    # zurückgestellt (12 h)
        queued = []
        with patch.object(self.m, 'jd_links', return_value={}), patch.object(self.m, 'log'), \
             patch.object(self.m, 'queue_job', side_effect=lambda db, j, dry=False: queued.append(j['id'])):
            self.m.queue(self.db)
            self.assertEqual(queued, [second])              # nächste Folge statt der hängenden
            self.db.execute("UPDATE jobs SET next_try = 0 WHERE id = ?", (first,))   # Wartezeit vorbei
            self.db.execute("UPDATE jobs SET status = 'done' WHERE id = ?", (second,))
            self.db.commit()
            self.m.queue(self.db)
        self.assertEqual(queued, [second, first])           # später erneut versucht

    def test_queue_prefers_fresh_episodes_over_retries(self):
        first, second = self.jobs
        self.fail(first)                                    # E1 hat einen Fehlversuch, Wartezeit abgelaufen
        self.db.execute("UPDATE jobs SET next_try = 0 WHERE id = ?", (first,))
        self.db.commit()
        queued = []
        with patch.object(self.m, 'jd_links', return_value={}), patch.object(self.m, 'log'), \
             patch.object(self.m, 'queue_job', side_effect=lambda db, j, dry=False: queued.append(j['id'])):
            self.m.queue(self.db)
        self.assertEqual(queued, [second])                  # frische Folge zuerst, nicht wieder die kaputte

    def run_check(self, queued_ago, limit=None):
        if limit is not None:
            self.m.CFG['max_job_minutes'] = limit
        j = self.jobs[0]
        self.db.execute("UPDATE jobs SET status='queued', link_uuids='[10]', queued_at=? WHERE id=?",
                        (int(time.time()) - queued_ago, j))
        self.db.commit()
        looping = {10: dict(uuid=10, name='x.mp4', state='running', enabled=True)}
        with patch.object(self.m, 'jd_links', return_value=looping), patch.object(self.m, 'log'), \
             patch.object(self.m.subprocess, 'run') as run:
            self.m.check(self.db)
        return self.row(j), run

    def test_job_over_time_limit_is_removed_and_counted(self):
        r, run = self.run_check(241 * 60)
        self.assertEqual((r['status'], r['attempts'], r['link_uuids']), ('new', 1, None))
        self.assertIn('10', run.call_args[0][0])            # jdctl dl rm 10: Platz in JDownloader frei
        self.assertIn('240 min', r['error'])

    def test_job_within_limit_or_limit_off_is_left_alone(self):
        self.assertEqual(self.run_check(60 * 60)[0]['status'], 'queued')
        self.assertEqual(self.run_check(10 ** 6, limit=0)[0]['status'], 'queued')

    def test_retry_command_resets_rounds(self):
        j = self.jobs[0]
        self.db.execute("UPDATE jobs SET status='failed', attempts=2, rounds=3 WHERE id=?", (j,))
        self.db.commit()
        with patch.object(self.m, 'log'):
            self.m.cmd_mark(self.db, type('A', (), {'action': 'retry', 'ids': [j]})())
        r = self.row(j)
        self.assertEqual((r['status'], r['attempts'], r['rounds']), ('new', 0, 0))

    def test_old_database_gets_rounds_column(self):
        self.db.execute('ALTER TABLE jobs DROP COLUMN rounds')
        self.db.commit()
        db = self.m.db_open()
        self.addCleanup(db.close)
        self.assertIn('rounds', {c['name'] for c in db.execute('PRAGMA table_info(jobs)')})


if __name__ == '__main__':
    unittest.main()
