"""Regressions: state transactions, dry runs, current preferences and durable media notifications."""
import importlib.util
import json
import multiprocessing
import os
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
WATCHER = next(ROOT.glob('*-watch.py'))
PREFIX = WATCHER.stem[:2].upper()
OPTION = 'specials' if PREFIX == 'BS' else 'films'


def load_module(path, name, env):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    with patch.dict(os.environ, env):
        spec.loader.exec_module(module)
    return module


def state_operation(path, state_path, operation, started, done, errors):
    try:
        jd = load_module(path, 'jd_child', {'JDCTL_CONFIG': os.devnull})
        jd.STATE_PATH = state_path
        jd.CFG['autopush'] = False
        jd.api = lambda *a: 'RUNNING'
        jd.dl_links = lambda: [{'uuid': 1, 'enabled': True, 'running': True}]
        jd.lg_packages = lambda: [{'uuid': 2, 'name': 'New'}]
        jd.lg_links = lambda ids: [
            {'uuid': n, 'name': f'episode-{n}.mp4', 'url': f'https://example.invalid/{n}',
             'host': 'example.invalid', 'enabled': True, 'availability': 'ONLINE', 'bytesTotal': 100}
            for n in (2, 3)]
        started.set()
        if operation == 'watch':
            jd.watch_once()
        else:
            jd.push([2], dry_run=False, start=False, single=True)
    except BaseException as exc:
        errors.put(repr(exc))
    finally:
        done.set()


class StateTransactionsTest(unittest.TestCase):
    def test_watch_and_push_wait_for_other_process_and_preserve_state(self):
        for operation in ('watch', 'push'):
            with self.subTest(operation=operation), tempfile.TemporaryDirectory() as tmp:
                jd = load_module(ROOT / 'jdctl/jdctl.py', 'jd_parent', {'JDCTL_CONFIG': os.devnull})
                jd.STATE_PATH = str(Path(tmp) / 'state.json')
                ctx = multiprocessing.get_context('spawn')
                started, done, errors = ctx.Event(), ctx.Event(), ctx.Queue()
                child = ctx.Process(target=state_operation, args=(str(ROOT / 'jdctl/jdctl.py'), jd.STATE_PATH,
                                                                 operation, started, done, errors))
                try:
                    with jd.state_lock():
                        jd.save_state({'groups': [], 'lg_seen': {}})
                        child.start()
                        self.assertTrue(started.wait(10), 'child failed to start')
                        self.assertFalse(done.wait(0.2), 'state operation did not wait for transaction lock')
                        jd.save_state({'groups': [{'package': 'Existing', 'key': '',
                                                  'links': [{'uuid': 1, 'name': 'existing.mp4', 'lang': 'de'}],
                                                  'active': 1, 'tried': [], 'progress': None}], 'lg_seen': {}})
                    child.join(10)
                    self.assertFalse(child.is_alive(), 'transaction deadlocked')
                    self.assertEqual(child.exitcode, 0)
                    if not errors.empty():
                        self.fail(errors.get())
                    groups = jd.load_state()['groups']
                    self.assertEqual(groups[0]['package'], 'Existing')
                    self.assertEqual(len(groups), 1 if operation == 'watch' else 2)
                finally:
                    if child.is_alive():
                        child.terminate()
                        child.join()
                    errors.close()

    def test_autopush_can_reenter_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            jd = load_module(ROOT / 'jdctl/jdctl.py', 'jd_nested', {'JDCTL_CONFIG': os.devnull})
            jd.STATE_PATH = str(Path(tmp) / 'state.json')
            jd.CFG['autopush'] = True
            jd.CFG['autopush_settle_seconds'] = 0
            pkg = {'uuid': 2, 'name': 'New', 'childCount': 1, 'bytesTotal': 100}
            jd.save_state({'groups': [], 'lg_seen': {'2': [[1, 100], 0]}})
            with patch.object(jd, 'dl_links', return_value=[]), \
                 patch.object(jd, 'lg_packages', return_value=[pkg]), \
                 patch.object(jd, 'lg_links', return_value=[]), \
                 patch.object(jd, 'api', side_effect=lambda path, *a: False if path.endswith('isCollecting') else None):
                jd.watch_once()
            self.assertEqual(jd.load_state()['lg_seen'], {})

    def test_lock_released_after_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            jd = load_module(ROOT / 'jdctl/jdctl.py', 'jd_error', {'JDCTL_CONFIG': os.devnull})
            jd.STATE_PATH = str(Path(tmp) / 'state.json')
            with patch.object(jd, 'dl_links', side_effect=jd.ApiError('offline')):
                with self.assertRaises(jd.ApiError):
                    jd.watch_once()
            with jd.state_lock():
                jd.save_state({'groups': [], 'lg_seen': {}})


class WatcherRegressionsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.folder = Path(self.tmp.name)
        self.m = load_module(WATCHER, 'watch_regression', {PREFIX + '_WATCH_CONFIG': os.devnull})
        self.m.CFG.update(db=str(self.folder / 'watch.db'), languages=['de'], max_active=1, max_queue_per_run=1)
        self.db = self.m.db_open()
        self.addCleanup(lambda: self.db.close())
        self.db.execute(f"INSERT INTO series(id,slug,title,{OPTION},added_at) VALUES(1,'test','Test',1,0)")
        self.db.commit()

    def episode(self, number=1, season=1, langs=('de',), status='new', lang='de'):
        eid = self.db.execute("INSERT INTO episodes(series_id,url,season,episode,first_seen) VALUES(1,?,?,?,0)",
                              (f'/episode/{season}/{number}', season, number)).lastrowid
        for available in langs:
            if PREFIX == 'BS':
                self.db.execute('INSERT INTO episode_langs VALUES(?,?,?,0)', (eid, available, f'/ep/{available}'))
            else:
                self.db.execute('INSERT INTO episode_langs VALUES(?,?,0)', (eid, available))
        jid = None
        if status:
            jid = self.db.execute('INSERT INTO jobs(episode_id,lang,status,created_at) VALUES(?,?,?,0)',
                                   (eid, lang, status)).lastrowid
        self.db.commit()
        return eid, jid

    def queued(self):
        handed = []
        with patch.object(self.m, 'jd_links', return_value={}), \
             patch.object(self.m, 'queue_job', side_effect=lambda db,j,dry=False: handed.append(dict(j))):
            self.m.queue(self.db)
        return handed

    def snapshot(self):
        return '\n'.join(self.db.iterdump())

    def test_dry_queue_fetch_error_preserves_all_job_fields(self):
        _, jid = self.episode()
        self.db.execute("UPDATE jobs SET attempts=3,next_try=0,error='previous failure' WHERE id=?", (jid,))
        self.db.commit()
        before = self.snapshot()
        with patch.object(self.m, 'fetch', side_effect=self.m.FetchError('offline')):
            self.m.queue(self.db, dry_run=True)
        self.assertEqual(self.snapshot(), before)

    def test_dry_queue_empty_hosters_preserves_job(self):
        self.episode()
        before = self.snapshot()
        with patch.object(self.m, 'fetch', return_value=''), patch.object(self.m, 'parse_episode_page', return_value=[]):
            self.m.queue(self.db, dry_run=True)
        self.assertEqual(self.snapshot(), before)

    def test_dry_queue_missing_language_path_preserves_job(self):
        if PREFIX != 'BS':
            self.skipTest('language paths are specific to bs-watch')
        self.episode()
        self.db.execute('DELETE FROM episode_langs')
        self.db.commit()
        before = self.snapshot()
        self.m.queue(self.db, dry_run=True)
        self.assertEqual(self.snapshot(), before)

    def test_full_dry_run_scans_and_plans_on_copy(self):
        self.episode(status=None)
        before = self.snapshot()
        def scan(db, full=False):
            db.execute("UPDATE series SET title='Scanned' WHERE id=1")
            db.commit()
        args = SimpleNamespace(dry_run=True, no_scan=False, full=False, no_check=True, no_media=False, no_queue=True)
        with patch.object(self.m, 'scan', side_effect=scan):
            self.m.cmd_run(self.db, args)
        self.assertEqual(self.snapshot(), before)

    def test_language_change_replans_pending_but_preserves_history(self):
        self.episode(langs=('de', 'en'))
        protected = []
        for number, status in enumerate(('queued', 'done', 'failed', 'skipped'), 2):
            _, jid = self.episode(number=number, langs=('de','en'), status=status)
            protected.append((jid, status))
        args = SimpleNamespace(series='test', lang=['en'], active=None, specials=None, films=None, handle=None)
        with patch.object(self.m, 'sync_series', return_value=(0,0)):
            self.m.cmd_set(self.db, args)
        self.m.plan_jobs(self.db)
        rows = self.db.execute('SELECT j.lang FROM jobs j JOIN episodes e ON e.id=j.episode_id WHERE e.episode=1').fetchall()
        self.assertEqual([r['lang'] for r in rows], ['en'])
        for jid, status in protected:
            self.assertEqual(self.db.execute('SELECT status FROM jobs WHERE id=?', (jid,)).fetchone()[0], status)

    def test_queue_filters_old_language_before_limit(self):
        self.episode(number=1, lang='en', langs=('de','en'))
        self.episode(number=2)
        handed = self.queued()
        self.assertEqual([(j['episode'], j['lang']) for j in handed], [(2,'de')])

    def test_config_language_change_reconciles_pending_jobs(self):
        self.episode(langs=('de','en'))
        self.m.CFG['languages'] = ['en']
        self.m.plan_jobs(self.db)
        self.assertEqual(self.db.execute('SELECT lang FROM jobs').fetchone()[0], 'en')

    def test_disabled_season_zero_is_neither_planned_nor_queued(self):
        self.episode(season=0, status=None)
        self.db.execute(f'UPDATE series SET {OPTION}=0')
        self.db.commit()
        self.assertEqual(self.m.plan_jobs(self.db), 0)
        self.db.execute("INSERT INTO jobs(episode_id,lang,status,created_at) VALUES(1,'de','new',0)")
        self.db.commit()
        self.assertEqual(self.queued(), [])
        self.db.execute(f'UPDATE series SET {OPTION}=1')
        self.db.commit()
        self.assertEqual([j['season'] for j in self.queued()], [0])

    def test_regular_season_not_blocked_by_disabled_special(self):
        self.episode(season=0)
        self.episode(number=2)
        self.db.execute(f'UPDATE series SET {OPTION}=0')
        self.db.commit()
        self.assertEqual([j['season'] for j in self.queued()], [1])

    def finished(self):
        _, jid = self.episode(status='done')
        source = self.folder / 'download.mp4'
        source.write_bytes(b'video')
        self.db.execute('UPDATE jobs SET file=?,done_at=1 WHERE id=?', (str(source),jid))
        self.db.commit()
        self.m.CFG.update(media_dir=str(self.folder/'media'), jellyfin_url='http://example.invalid',
                          jellyfin_api_key='dummy', jellyfin_settle_seconds=0)
        return jid

    def test_failed_notification_survives_reopen_and_job_removal(self):
        jid = self.finished()
        with patch.object(self.m, 'jellyfin_busy', return_value=None), \
             patch.object(self.m, 'notify_jellyfin', return_value=False) as notify:
            self.m.postprocess(self.db)
            path = self.db.execute('SELECT media_file FROM jobs WHERE id=?',(jid,)).fetchone()[0]
            self.assertTrue(Path(path).exists())
            self.assertEqual(notify.call_args.args[0], [path])
        self.db.execute('DELETE FROM jobs')
        self.db.commit()
        self.db.close()
        self.db = self.m.db_open()
        with patch.object(self.m, 'jellyfin_busy', return_value=None), \
             patch.object(self.m, 'notify_jellyfin', return_value=True) as notify, \
             patch.object(self.m, 'move_file') as move:
            self.m.postprocess(self.db)
            notify.assert_called_once_with([path])
            move.assert_not_called()
            self.m.postprocess(self.db)
            self.assertEqual(notify.call_count,1)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM jellyfin_pending').fetchone()[0], 0)

    def test_failed_notification_respects_settle_pause(self):
        self.finished()
        self.m.CFG['jellyfin_settle_seconds'] = 90
        with patch.object(self.m, 'jellyfin_busy', return_value=None), \
             patch.object(self.m, 'notify_jellyfin', return_value=False) as notify, \
             patch.object(self.m.time, 'time', return_value=1000):
            self.m.postprocess(self.db)
            self.m.postprocess(self.db)
            self.assertEqual(notify.call_count,1)
            self.assertEqual(self.db.execute('SELECT COUNT(*) FROM jellyfin_pending').fetchone()[0],1)
        with patch.object(self.m, 'jellyfin_busy', return_value=None), \
             patch.object(self.m, 'notify_jellyfin', return_value=True) as notify, \
             patch.object(self.m.time, 'time', return_value=1091):
            self.m.postprocess(self.db)
            notify.assert_called_once()

    def test_pending_notifications_retained_while_integration_disabled(self):
        self.db.execute("INSERT INTO jellyfin_pending VALUES('/media/file.mp4')")
        self.db.commit()
        self.m.CFG.update(media_dir=str(self.folder/'media'), jellyfin_url=None, jellyfin_api_key=None)
        with patch.object(self.m, 'notify_jellyfin') as notify:
            self.m.postprocess(self.db)
            notify.assert_not_called()
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM jellyfin_pending').fetchone()[0],1)

    def test_existing_database_gets_notification_table_without_data_loss(self):
        self.episode(status='done')
        self.db.execute('DROP TABLE jellyfin_pending')
        self.db.commit()
        self.db.close()
        self.db = self.m.db_open()
        self.assertEqual(self.db.execute('SELECT status FROM jobs').fetchone()[0],'done')
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM jellyfin_pending').fetchone()[0],0)


if __name__ == '__main__':
    unittest.main()
