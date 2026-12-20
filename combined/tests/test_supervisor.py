"""Stdlib regressions; no network, containers or external dependencies."""
import importlib.util
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]

def load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / (name + '.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module

class ContextTests(unittest.TestCase):
    def test_isolated_defaults_and_provider_overrides(self):
        supervisor = load('supervisor')
        original = dict(os.environ)
        contexts = supervisor.build_contexts({'JDCTL_CONFIG': '/wrong', 'JDCTL_STATE': '/wrong',
                                              'AW_JDCTL_CONFIG': '/custom/aw.json'})
        self.assertEqual(contexts['aw']['env']['JDCTL_CONFIG'], '/custom/aw.json')
        self.assertEqual(contexts['bs']['env']['JDCTL_CONFIG'], '/config/bs/jdctl.json')
        self.assertEqual(contexts['aw']['env']['JDCTL_STATE'], '/data/aw/jdctl-state.json')
        self.assertEqual(contexts['bs']['env']['BS_WEB_PORT'], '8081')
        self.assertEqual(contexts['aw']['env']['JDCTL_SINGLE_ACTIVE'], '1')
        self.assertEqual(contexts['aw']['env']['JDCTL_SHARED_LOCK'], '/output/.jdctl.lock')
        self.assertNotEqual(contexts['aw']['env']['TMPDIR'], contexts['bs']['env']['TMPDIR'])
        self.assertEqual(dict(os.environ), original)

    def test_child_environments_exclude_foreign_provider_and_jdownloader_values(self):
        supervisor = load('supervisor')
        env = {'PATH': '/usr/bin', 'JD_API': 'http://jd:3128',
               'JDCTL_SHARED_LOCK': '/output/.jdctl.lock', 'WATCH_STOP_GRACE': '2',
               'AW_SECRET': 'aw-only', 'AW_CUSTOM_CONFIG': 'aw-config',
               'BS_SECRET': 'bs-only', 'BS_CUSTOM_CONFIG': 'bs-config',
               'MYJDOWNLOADER_EMAIL': 'jd-only', 'MYJDOWNLOADER_PASSWORD': 'jd-secret',
               'MYJDOWNLOADER_CUSTOM_CONFIG': 'jd-config'}
        original = dict(env)
        global_original = dict(os.environ)
        contexts = supervisor.build_contexts(env)
        for name, foreign in (('aw', 'BS_'), ('bs', 'AW_')):
            child = contexts[name]['env']
            with self.subTest(provider=name):
                self.assertEqual({key: value for key, value in child.items()
                                  if key.startswith((foreign, 'MYJDOWNLOADER_'))}, {})
                for key, value in env.items():
                    if not key.startswith((foreign, 'MYJDOWNLOADER_')):
                        self.assertEqual(child[key], value)
        self.assertEqual(env, original)
        self.assertEqual(dict(os.environ), global_original)

    def test_rejects_unsafe_enabled_contexts_without_rewriting_config(self):
        supervisor = load('supervisor')
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            config = base / 'existing.json'
            raw = '{"db": "' + str(base / 'shared.db') + '", "custom": 42}\n'
            config.write_text(raw)
            alias = base / 'alias.json'
            alias.symlink_to(config)
            cases = [
                {'AW_ENABLED': '0', 'BS_ENABLED': '0'},
                {'AW_ENABLED': 'false'},
                {'AW_WEB_PORT': '8081'},
                {'AW_WEB_PORT': '-1'},
                {'AW_WEB_PORT': '65536'},
                {'AW_WATCH_CONFIG': str(config), 'BS_WATCH_CONFIG': str(alias)},
                {'AW_WATCH_CONFIG': str(config), 'BS_WATCH_CONFIG': str(base / 'bs.json')},
                {'AW_JDCTL_STATE': '/same', 'BS_JDCTL_CONFIG': '/same'},
                {'AW_DATA_DIR': '/data/shared', 'BS_DATA_DIR': '/data/shared'},
                {'AW_JDCTL_SHARED_LOCK': '/other'},
            ]
            (base / 'bs.json').write_text(raw)
            for env in cases:
                with self.subTest(env=env), self.assertRaises(ValueError):
                    supervisor.build_contexts(env)
            self.assertEqual(config.read_text(), raw)
            self.assertEqual(set(supervisor.build_contexts({'BS_ENABLED': '0', 'AW_WEB_PORT': '8081'})), {'aw'})
            self.assertEqual(len(supervisor.build_contexts({'AW_WEB_PORT': '0', 'BS_WEB_PORT': '0'})), 2)

    def test_reserved_runtime_paths_cannot_overwrite_config_or_state(self):
        supervisor = load('supervisor')
        for path in ('/run/aw-bs-watch/status.json', '/run/aw-bs-watch/status.tmp',
                     '/run/aw-bs-watch/aw/aw-watch.heartbeat', '/run/aw-bs-watch/bs/bs-watch.heartbeat'):
            for variable in ('AW_JDCTL_STATE', 'JDCTL_SHARED_LOCK'):
                with self.subTest(path=path, variable=variable), self.assertRaises(ValueError):
                    supervisor.build_contexts({variable: path})

    def test_existing_config_default_db_and_hardlink_collisions_are_checked(self):
        supervisor = load('supervisor')
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            aw = base / 'aw.json'
            bs = base / 'bs.json'
            aw.write_text('{}')
            bs.write_text('{"db": "/var/lib/aw-watch/aw-watch.db"}')
            with self.assertRaises(ValueError):
                supervisor.build_contexts({'AW_WATCH_CONFIG': str(aw), 'BS_WATCH_CONFIG': str(bs)})
            bs.unlink()
            os.link(aw, bs)
            with self.assertRaises(ValueError):
                supervisor.build_contexts({'AW_JDCTL_STATE': str(aw), 'BS_JDCTL_STATE': str(bs)})
            for variable in ('AW_DATA_DIR', 'AW_WATCH_CONFIG', 'AW_JDCTL_STATE', 'JDCTL_SHARED_LOCK'):
                with self.subTest(variable=variable), self.assertRaises(ValueError):
                    supervisor.build_contexts({variable: 'relative'})

FIXTURE = r'''
import json, os, pathlib, signal, subprocess, sys, time
name = sys.argv[1]
root = pathlib.Path(os.environ['WATCH_RUNTIME_DIR'])
(root / (name + '.env')).write_text(json.dumps(dict(os.environ)))
ready = root / (name + '.ready')
child = subprocess.Popen([sys.executable, '-c', 'import pathlib,signal,sys,time; signal.signal(signal.SIGTERM,signal.SIG_IGN); pathlib.Path(sys.argv[1]).touch(); time.sleep(120)', str(ready)])
while not ready.exists():
    time.sleep(.005)
(root / (name + '.grandchild')).write_text(str(child.pid))
heartbeat = pathlib.Path(os.environ['TMPDIR']) / (name + '-watch.heartbeat')
while True:
    if (root / (name + '.exit')).exists():
        sys.exit(0)
    heartbeat.write_text(str(int(time.time())))
    time.sleep(.05)
'''

def wait_until(predicate, timeout=5):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(.025)
    raise AssertionError('condition did not become true')

def running(pid):
    try:
        return Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()[0] != 'Z'
    except FileNotFoundError:
        return False

class ProcessTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.env = dict(os.environ, WATCH_RUNTIME_DIR=str(self.root), WATCH_STOP_GRACE='0.2',
                        JDCTL_SHARED_LOCK=str(self.root / '.jdctl.lock'))
        for name in ('aw', 'bs'):
            prefix = name.upper()
            self.env.update({prefix + '_WATCH_CONFIG': str(self.root / name / 'watch.json'),
                             prefix + '_DATA_DIR': str(self.root / name / 'data'),
                             prefix + '_JDCTL_CONFIG': str(self.root / name / 'jd.json'),
                             prefix + '_JDCTL_STATE': str(self.root / name / 'state.json')})

    def launch(self):
        commands = {name: [sys.executable, '-c', FIXTURE, name] for name in ('aw', 'bs')}
        code = 'import supervisor,sys; sys.exit(supervisor.run(commands=' + repr(commands) + '))'
        self.proc = subprocess.Popen([sys.executable, '-c', code], cwd=ROOT, env=self.env,
                                     stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        self.addCleanup(self.cleanup)
        wait_until(lambda: (self.root / 'status.json').exists())
        for name in ('aw', 'bs'):
            if self.env.get(name.upper() + '_ENABLED', '1') != '0':
                wait_until(lambda n=name: (self.root / (n + '.grandchild')).exists())
        return json.loads((self.root / 'status.json').read_text())

    def cleanup(self):
        if self.proc.poll() is None:
            os.kill(self.proc.pid, signal.SIGCONT)
            self.proc.terminate()
            try:
                self.proc.wait(timeout=4)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()
        self.proc.communicate()
        for file in self.root.glob('*.grandchild'):
            pid = int(file.read_text())
            if running(pid):
                os.kill(pid, signal.SIGKILL)

    def assert_groups_stopped(self, status):
        for provider in status['providers'].values():
            self.assertFalse(running(provider['pid']))
        for file in self.root.glob('*.grandchild'):
            self.assertFalse(running(int(file.read_text())))

    def test_sigterm_cleans_both_process_groups_and_isolated_environments(self):
        self.env.update({'AW_SECRET': 'aw-only', 'AW_CUSTOM_CONFIG': 'aw-config',
                         'BS_SECRET': 'bs-only', 'BS_CUSTOM_CONFIG': 'bs-config',
                         'MYJDOWNLOADER_EMAIL': 'jd-only', 'MYJDOWNLOADER_PASSWORD': 'jd-secret',
                         'MYJDOWNLOADER_CUSTOM_CONFIG': 'jd-config', 'JD_API': 'http://jd:3128'})
        original = dict(self.env)
        status = self.launch()
        self.assertEqual(status['supervisor_pid'], self.proc.pid)
        for name in ('aw', 'bs'):
            child = json.loads((self.root / (name + '.env')).read_text())
            self.assertEqual(child['JDCTL_CONFIG'], self.env[name.upper() + '_JDCTL_CONFIG'])
            self.assertEqual(child['TMPDIR'], str(self.root / name))
            foreign = 'BS_' if name == 'aw' else 'AW_'
            self.assertEqual({key: value for key, value in child.items()
                              if key.startswith((foreign, 'MYJDOWNLOADER_'))}, {})
            for key, value in self.env.items():
                if key.startswith(name.upper() + '_') or key in (
                        'PATH', 'JD_API', 'JDCTL_SHARED_LOCK', 'WATCH_RUNTIME_DIR', 'WATCH_STOP_GRACE'):
                    self.assertEqual(child[key], value)
        self.assertEqual(self.env, original)
        self.proc.terminate()
        self.assertEqual(self.proc.wait(timeout=4), 0)
        self.assert_groups_stopped(status)

    def test_unexpected_zero_exit_still_cleans_departed_leaders_grandchild(self):
        status = self.launch()
        (self.root / 'aw.exit').touch()
        self.assertNotEqual(self.proc.wait(timeout=4), 0)
        self.assert_groups_stopped(status)

    def test_health_detects_one_stale_provider_and_old_or_dead_supervisor(self):
        health = load('healthcheck')
        status = self.launch()
        wait_until(lambda: all(Path(p['heartbeat']).exists() for p in status['providers'].values()))
        health.check(self.env)
        aw = status['providers']['aw']
        os.kill(aw['pid'], signal.SIGSTOP)
        wait_until(lambda: Path(f"/proc/{aw['pid']}/stat").read_text().rsplit(')', 1)[1].split()[0] == 'T')
        path = Path(aw['heartbeat'])
        old = time.time() - 601
        path.write_text(str(int(old)))
        os.utime(path, (old, old))
        with self.assertRaises(ValueError):
            health.check(self.env)
        path.write_text(str(int(time.time())))
        health.check(self.env)
        # A healthy sibling must not hide an absent provider in a truncated status.
        os.kill(self.proc.pid, signal.SIGSTOP)
        wait_until(lambda: Path(f'/proc/{self.proc.pid}/stat').read_text().rsplit(')', 1)[1].split()[0] == 'T')
        for changed in ({'providers': {'bs': status['providers']['bs']}},
                        {'updated_at': time.time() - 20},
                        {'supervisor_start_ticks': 'wrong'},
                        {'state': 'stopping'}):
            stale = dict(status, updated_at=time.time(), **changed) if 'updated_at' not in changed else dict(status, **changed)
            (self.root / 'status.json').write_text(json.dumps(stale))
            with self.assertRaises(ValueError):
                health.check(self.env)
        os.kill(aw['pid'], signal.SIGCONT)
        os.kill(self.proc.pid, signal.SIGCONT)
        self.proc.terminate()
        self.proc.wait(timeout=4)
        with self.assertRaises(ValueError):
            health.check(self.env)

    def test_disabled_provider_health_and_short_missing_heartbeat_grace(self):
        health = load('healthcheck')
        self.env['BS_ENABLED'] = '0'
        self.env['WATCH_STARTUP_GRACE'] = '1'
        status = self.launch()
        self.assertEqual(set(status['providers']), {'aw'})
        aw = status['providers']['aw']
        os.kill(aw['pid'], signal.SIGSTOP)
        wait_until(lambda: Path(f"/proc/{aw['pid']}/stat").read_text().rsplit(')', 1)[1].split()[0] == 'T')
        path = Path(aw['heartbeat'])
        path.unlink(missing_ok=True)
        health.check(self.env)
        with self.assertRaises(ValueError):
            health.check(self.env, now=time.time() + 2)
        # An old heartbeat is never treated as fresh just because startup grace remains.
        path.write_text(str(int(time.time() - 60)))
        os.utime(path, (time.time() - 60, time.time() - 60))
        with self.assertRaises(ValueError):
            health.check(self.env)
        os.kill(aw['pid'], signal.SIGCONT)

    def test_health_tolerates_brief_nonatomic_heartbeat_write_but_not_corruption(self):
        import threading
        health = load('healthcheck')
        status = self.launch()
        bs = status['providers']['bs']
        os.kill(bs['pid'], signal.SIGSTOP)
        wait_until(lambda: Path(f"/proc/{bs['pid']}/stat").read_text().rsplit(')', 1)[1].split()[0] == 'T')
        path = Path(bs['heartbeat'])
        path.write_text('')
        def finish_write():
            time.sleep(.03)
            path.write_text(str(int(time.time())))
        writer = threading.Thread(target=finish_write)
        writer.start()
        try:
            health.check(self.env)
        finally:
            writer.join()
        path.write_text('corrupt')
        with self.assertRaises(ValueError):
            health.check(self.env)
        os.kill(bs['pid'], signal.SIGCONT)

    def test_heartbeat_with_future_content_is_rejected(self):
        health = load('healthcheck')
        status = self.launch()
        bs = status['providers']['bs']
        os.kill(bs['pid'], signal.SIGSTOP)
        wait_until(lambda: Path(f"/proc/{bs['pid']}/stat").read_text().rsplit(')', 1)[1].split()[0] == 'T')
        path = Path(bs['heartbeat'])
        path.write_text(str(int(time.time() + 300)))
        with self.assertRaises(ValueError):
            health.check(self.env)
        path.write_text(str(int(time.time())))
        health.check(self.env)
        os.kill(bs['pid'], signal.SIGCONT)

    def test_restart_discards_old_heartbeat_and_preserves_existing_configs(self):
        for name in ('aw', 'bs'):
            directory = self.root / name
            directory.mkdir()
            (directory / (name + '-watch.heartbeat')).write_text('1')
            (directory / 'watch.json').write_text('{"db": "' + str(directory / 'old.db') + '", "custom": 42}\n')
        before = {name: (self.root / name / 'watch.json').read_bytes() for name in ('aw', 'bs')}
        status = self.launch()
        for name in ('aw', 'bs'):
            path = Path(status['providers'][name]['heartbeat'])
            wait_until(lambda p=path: p.exists() and p.read_text() != '1')
            self.assertEqual((self.root / name / 'watch.json').read_bytes(), before[name])

    def test_failed_spawn_cleans_already_started_provider(self):
        commands = {'aw': [sys.executable, '-c', FIXTURE, 'aw'], 'bs': ['/not/a/real/entrypoint']}
        code = 'import supervisor; supervisor.run(commands=' + repr(commands) + ')'
        self.proc = subprocess.Popen([sys.executable, '-c', code], cwd=ROOT, env=self.env,
                                     stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        self.addCleanup(self.cleanup)
        self.assertNotEqual(self.proc.wait(timeout=4), 0)
        status = json.loads((self.root / 'status.json').read_text())
        self.assertEqual(status['state'], 'stopped')
        self.assert_groups_stopped(status)

if __name__ == '__main__':
    unittest.main()
