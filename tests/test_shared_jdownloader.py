"""Ein JDownloader für mehrere Watcher: gemeinsame Sperre, ein Download gleichzeitig, Exit 75 = belegt.

Die Datei ist in aw-watch und bs-watch identisch (WATCHER wird über *-watch.py gefunden).
"""
import fcntl
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_regressions import PREFIX, ROOT, WATCHER, load_module  # noqa: E402

JDCTL = ROOT / 'jdctl' / 'jdctl.py'


def jd_module(**cfg):
    jd = load_module(JDCTL, 'jd_shared', {'JDCTL_CONFIG': os.devnull})
    jd.CFG.update(cfg)
    return jd


def args(**kw):
    base = dict(urls=['https://example.invalid/x'], pkg='P', dir=None, push=True, single_episode=True, json=True)
    base.update(kw)
    return SimpleNamespace(**base)


class SharedLockTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.lock = str(Path(self.tmp.name) / 'shared' / 'jdctl.lock')

    def test_without_configuration_nothing_is_locked(self):
        jd = jd_module()
        with jd.shared_lock():
            pass
        self.assertFalse(os.path.exists(self.lock))

    def test_second_holder_gets_busy_and_lock_is_released_afterwards(self):
        jd = jd_module(shared_lock=self.lock, shared_lock_wait=0)
        with jd.shared_lock():
            os.makedirs(os.path.dirname(self.lock), exist_ok=True)
            with open(self.lock, 'a') as other:   # anderer Prozess/Container: eigene Dateibeschreibung
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with jd.shared_lock():                # im selben Thread wiederholbar (push innerhalb lg add)
                pass
        with open(self.lock, 'a') as other:
            fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaises(jd.Busy):
                with jd.shared_lock():
                    pass

    def test_environment_enables_lock_and_single_active(self):
        with patch.dict(os.environ, {'JDCTL_SHARED_LOCK': self.lock, 'JDCTL_SINGLE_ACTIVE': '1'}):
            jd = jd_module()
        self.assertEqual(jd.CFG['shared_lock'], self.lock)
        self.assertTrue(jd.CFG['single_active'])
        self.assertFalse(jd_module().CFG['single_active'])


class SingleActiveTest(unittest.TestCase):
    def test_running_or_waiting_download_blocks_adding(self):
        for link in ({'running': True, 'enabled': True}, {'enabled': True, 'status': 'Warte'}):
            jd = jd_module(single_active=True)
            with patch.object(jd, 'dl_links', return_value=[dict(uuid=1, **link)]), \
                 patch.object(jd, '_lg_add') as inner:
                with self.assertRaises(jd.Busy):
                    jd.lg_add(args())
                inner.assert_not_called()

    def test_finished_failed_and_disabled_links_do_not_block(self):
        jd = jd_module(single_active=True)
        links = [{'uuid': 1, 'finished': True, 'enabled': True},
                 {'uuid': 2, 'enabled': True, 'status': 'Plugin defect'},
                 {'uuid': 3, 'enabled': False}]
        with patch.object(jd, 'dl_links', return_value=links), patch.object(jd, '_lg_add', return_value=['ok']) as inner:
            self.assertEqual(jd.lg_add(args()), ['ok'])
            inner.assert_called_once()

    def test_off_by_default_and_not_for_plain_adds(self):
        busy = [{'uuid': 1, 'running': True, 'enabled': True}]
        jd = jd_module()
        with patch.object(jd, 'dl_links', return_value=busy), patch.object(jd, '_lg_add', return_value=[]) as inner:
            jd.lg_add(args())
            inner.assert_called_once()
        jd = jd_module(single_active=True)
        with patch.object(jd, 'dl_links', return_value=busy), patch.object(jd, '_lg_add', return_value=[]) as inner:
            jd.lg_add(args(single_episode=False))
            inner.assert_called_once()

    def test_command_exits_with_75_and_adds_nothing(self):
        env = dict(os.environ, JDCTL_CONFIG=os.devnull, JDCTL_SINGLE_ACTIVE='1')
        code = ("import sys, importlib.machinery, importlib.util\n"
                "l = importlib.machinery.SourceFileLoader('j', sys.argv[1]); s = importlib.util.spec_from_loader('j', l)\n"
                "j = importlib.util.module_from_spec(s); l.exec_module(j)\n"
                "calls = []\n"
                "def api(path, *a):\n"
                "    calls.append(path); return [{'uuid': 1, 'running': True, 'enabled': True}]\n"
                "j.api = api\n"
                "sys.argv = ['jdctl', 'lg', 'add', '--push', '--single-episode', '--json', 'https://example.invalid/x']\n"
                "try:\n    j.main()\nfinally:\n    assert not any('addLinks' in c for c in calls), calls\n")
        p = subprocess.run([sys.executable, '-c', code, str(JDCTL)], env=env, capture_output=True, text=True)
        self.assertEqual(p.returncode, 75, p.stderr)
        self.assertIn('belegt', p.stderr)


class WatcherBusyTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.m = load_module(WATCHER, 'watch_busy', {PREFIX + '_WATCH_CONFIG': os.devnull})
        self.m.CFG.update(db=str(Path(self.tmp.name) / 'w.db'), languages=['de'], max_active=5, max_queue_per_run=5)
        self.db = self.m.db_open()
        self.addCleanup(self.db.close)

    def test_busy_exit_keeps_job_new_without_using_an_attempt(self):
        job = {'series': 'S', 'season': 1, 'episode': 1, 'lang': 'de', 'url': '/x', 'lang_path': '/x', 'attempts': 0, 'id': 1}
        link = {'lang': 'de', 'hoster': 'VOE', 'redirect': '/r?t=1', 'path': '/serie/s/1/1-x/de/VOE', 'url': '/x'}
        done = subprocess.CompletedProcess([], 75, '', 'belegt: 1 Download(s) laufen')
        with patch.object(self.m, 'fetch', return_value=''), \
             patch.object(self.m, 'parse_episode_page', return_value=[link]), \
             patch.object(self.m, 'fail_job') as fail, \
             patch.object(self.m.subprocess, 'run', return_value=done), \
             patch.object(self.m, 'log'):
            if hasattr(self.m, 'resolve_redirect'):
                with patch.object(self.m, 'resolve_redirect', return_value=None):
                    result = self.m.queue_job(self.db, job)
            else:
                result = self.m.queue_job(self.db, job)
        self.assertEqual(result, 'busy')
        fail.assert_not_called()


if __name__ == '__main__':
    unittest.main()
