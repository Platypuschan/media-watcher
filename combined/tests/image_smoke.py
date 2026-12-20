#!/usr/bin/env python3
"""Exercise the built image, not source mocks. No real JD/hoster or host volumes.

WATCH_IMAGE=localhost/media-watcher:candidate CONTAINER_ENGINE=podman python combined/tests/image_smoke.py
"""
import base64
import json
import os
import select
import subprocess
import time
import unittest
import uuid

ENGINE = os.environ.get('CONTAINER_ENGINE', 'podman')
IMAGE = os.environ.get('WATCH_IMAGE', 'localhost/media-watcher:candidate')


def engine(*args, check=True, timeout=30):
    p = subprocess.run([ENGINE, *map(str, args)], capture_output=True, text=True, timeout=timeout)
    if check and p.returncode:
        raise AssertionError(f'{ENGINE} {args}: {p.returncode}\n{p.stdout}\n{p.stderr}')
    return p


class ImageTest(unittest.TestCase):
    def start(self, *extra):
        name = 'watch-combined-test-' + uuid.uuid4().hex[:12]
        self.addCleanup(lambda: engine('rm', '-f', name, check=False))
        engine('run', '-d', '--name', name, '--network', 'none',
               '-e', 'JD_API=http://127.0.0.1:9',
               '-e', 'AW_WEB_USER=test', '-e', 'AW_WEB_PASSWORD=fixture-only',
               '-e', 'BS_WEB_USER=test', '-e', 'BS_WEB_PASSWORD=fixture-only',
               *extra, IMAGE)
        return name

    def python(self, name, code, check=True):
        return engine('exec', name, 'python', '-c', code, check=check)

    def wait_web(self, name, port, contains):
        deadline = time.monotonic() + 40
        token = base64.b64encode(b'test:fixture-only').decode()
        code = ("import urllib.request; r=urllib.request.Request('http://127.0.0.1:%s/',"
                "headers={'Authorization':'Basic %s'}); print(urllib.request.urlopen(r,timeout=2).read().decode())") % (port, token)
        while time.monotonic() < deadline:
            p = self.python(name, code, check=False)
            if p.returncode == 0:
                self.assertIn(contains, p.stdout)
                return p.stdout
            time.sleep(0.2)
        self.fail('UI not ready: ' + engine('logs', name, check=False).stdout)

    def test_both_webs_auth_state_and_restart(self):
        name = self.start()
        self.assertEqual(self.python(name, 'import os; print(os.getuid())').stdout.strip(), '568')
        for port, title in ((8080, 'aw-watch'), (8081, 'bs-watch')):
            self.wait_web(name, port, title)
            unauthorized = self.python(name, f"import urllib.request; urllib.request.urlopen('http://127.0.0.1:{port}/')", check=False)
            self.assertNotEqual(unauthorized.returncode, 0)
            self.assertIn('401', unauthorized.stderr)
            token = base64.b64encode(b'test:fixture-only').decode()
            stream = self.python(name, ("import urllib.request; r=urllib.request.Request('http://127.0.0.1:%s/events?path=/', "
                                        "headers={'Authorization':'Basic %s'}); s=urllib.request.urlopen(r,timeout=3); "
                                        "print(s.headers['Content-Type']); print(s.readline().decode()); s.close()") % (port, token))
            self.assertIn('text/event-stream', stream.stdout)
            self.assertIn('data:', stream.stdout)
        engine('exec', name, 'watch-healthcheck')
        configs = self.python(name, "from pathlib import Path; print(Path('/config/aw/aw-watch.json').read_text()); print(Path('/config/bs/bs-watch.json').read_text())").stdout
        for provider in ('aw', 'bs'):
            code = ("import sqlite3; c=sqlite3.connect('/data/%s/%s-watch.db'); "
                    "c.execute(\"INSERT INTO series(slug,title,added_at) VALUES(?,?,0)\","
                    "('fixture-%s','PROVIDER_%s')); c.commit()") % (provider, provider, provider, provider.upper())
            self.python(name, code)
        for port, own, other in ((8080, 'PROVIDER_AW', 'PROVIDER_BS'), (8081, 'PROVIDER_BS', 'PROVIDER_AW')):
            html = self.wait_web(name, port, own)
            self.assertNotIn(other, html)
        engine('stop', '-t', '12', name)
        self.assertEqual(engine('inspect', '--format', '{{.State.ExitCode}}', name).stdout.strip(), '0')
        engine('start', name)
        self.wait_web(name, 8080, 'PROVIDER_AW')
        self.wait_web(name, 8081, 'PROVIDER_BS')
        self.assertEqual(configs, self.python(name, "from pathlib import Path; print(Path('/config/aw/aw-watch.json').read_text()); print(Path('/config/bs/bs-watch.json').read_text())").stdout)

    def test_disabled_provider(self):
        name = self.start('-e', 'BS_ENABLED=0')
        self.wait_web(name, 8080, 'aw-watch')
        p = self.python(name, "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8081/', timeout=1)", check=False)
        self.assertNotEqual(p.returncode, 0)
        engine('exec', name, 'watch-healthcheck')
        self.assertEqual(self.python(name, "import os; print(os.path.exists('/config/bs/bs-watch.json'))").stdout.strip(), 'False')

    def test_shared_lock_busy_before_jd_network_access(self):
        name = self.start()
        self.wait_web(name, 8080, 'aw-watch')
        self.wait_web(name, 8081, 'bs-watch')
        for provider in ('aw', 'bs'):
            self.python(name, "import json; p='/config/%s/jdctl.json'; c=json.load(open(p)); c['shared_lock_wait']=0; open(p,'w').write(json.dumps(c))" % provider)
        hold = subprocess.Popen([ENGINE, 'exec', name, 'python', '-u', '-c',
                                 "import fcntl,time; f=open('/output/.jdctl.lock','a'); fcntl.flock(f,fcntl.LOCK_EX); print('locked',flush=True); time.sleep(15)"],
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(lambda: hold.poll() is None and hold.kill())
        try:
            assert hold.stdout is not None
            self.assertTrue(select.select([hold.stdout], [], [], 10)[0], 'lock fixture did not become ready')
            self.assertEqual(hold.stdout.readline().strip(), 'locked')
            for provider in ('aw', 'bs'):
                p = engine('exec', '-e', f'JDCTL_CONFIG=/config/{provider}/jdctl.json',
                           '-e', f'JDCTL_STATE=/data/{provider}/jdctl-state.json', name,
                           'jdctl', 'lg', 'add', '--single-episode', '--push', 'https://example.invalid/fixture', check=False)
                self.assertEqual(p.returncode, 75, p.stdout + p.stderr)
        finally:
            # Stopping the container also terminates the owned fixture exec.
            engine('stop', '-t', '12', name)
            hold.communicate(timeout=10)

    def test_image_declares_healthcheck(self):
        health = engine('image', 'inspect', '--format', '{{json .Config.Healthcheck}}', IMAGE)
        self.assertIn('watch-healthcheck', health.stdout)

    def test_health_detects_one_stale_provider_and_service_crash_exits(self):
        name = self.start('-e', 'WATCH_STOP_GRACE=1')
        self.wait_web(name, 8080, 'aw-watch')
        self.wait_web(name, 8081, 'bs-watch')
        engine('exec', name, 'watch-healthcheck')
        status = json.loads(self.python(name, "from pathlib import Path; print(Path('/run/aw-bs-watch/status.json').read_text())").stdout)
        bs_pid = status['providers']['bs']['pid']
        self.python(name, f"import os,signal; os.killpg({bs_pid},signal.SIGSTOP)")
        try:
            self.python(name, "import os,time; p='/run/aw-bs-watch/bs/bs-watch.heartbeat'; stamp=int(time.time())-1800; open(p,'w').write(str(stamp)); os.utime(p,(stamp,stamp))")
            unhealthy = engine('exec', name, 'watch-healthcheck', check=False)
            self.assertNotEqual(unhealthy.returncode, 0)
            self.assertIn('bs:', unhealthy.stderr)
        finally:
            self.python(name, f"import os,signal; os.killpg({bs_pid},signal.SIGCONT)")
        self.python(name, f"import os,signal; os.kill({bs_pid},signal.SIGKILL)")
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            state = json.loads(engine('inspect', '--format', '{{json .State}}', name).stdout)
            if not state['Running']:
                self.assertNotEqual(state['ExitCode'], 0)
                break
            time.sleep(.2)
        else:
            self.fail('supervisor did not exit after BS service crash')

    def test_both_disabled_fails_startup(self):
        p = engine('run', '--rm', '--network', 'none', '-e', 'AW_ENABLED=0', '-e', 'BS_ENABLED=0', IMAGE, check=False)
        self.assertNotEqual(p.returncode, 0)


if __name__ == '__main__':
    unittest.main(verbosity=2)
