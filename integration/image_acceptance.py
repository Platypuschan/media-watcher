#!/usr/bin/env python3
"""Real container acceptance: synthetic old DBs -> offline importer -> shared application.

No production files or real hosting services. The optional JD/source receiver is an explicitly fake
HTTP boundary; SQLite, importer CLI, app services, web and file moves run as shipped in the images.
"""
import base64
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
import time
import unittest
import uuid

from fixtures import create_sources, fixture_pages, hashes

ENGINE = os.environ.get('CONTAINER_ENGINE', 'podman')
APP = os.environ.get('WATCH_IMAGE', 'localhost/media-watcher:local')
IMPORTER = os.environ.get('IMPORTER_IMAGE', 'localhost/media-watcher-importer:local')
HERE = Path(__file__).resolve().parent


def engine(*args, check=True, timeout=60):
    p = subprocess.run([ENGINE, *map(str, args)], capture_output=True, text=True, timeout=timeout)
    if check and p.returncode:
        raise AssertionError(f'{ENGINE} {args}: {p.returncode}\n{p.stdout}\n{p.stderr}')
    return p


class ImagesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.root.chmod(0o755)
        self.sources = self.root / 'sources'
        self.out = self.root / 'out'
        self.out.mkdir(mode=0o777)
        self.out.chmod(0o777)
        self.config = self.root / 'config'
        self.config.mkdir(mode=0o755)
        self.output = self.root / 'downloads'
        self.output.mkdir(mode=0o777)
        self.output.chmod(0o777)
        self.media = self.root / 'media'
        self.media.mkdir(mode=0o777)
        self.media.chmod(0o777)
        self.names = []
        self.addCleanup(self.cleanup_containers)

    def cleanup_containers(self):
        for name in reversed(self.names):
            engine('rm', '-f', name, check=False)
        # Runtime-created subdirectories belong to UID568, not necessarily the
        # host test runner. Remove only this test's disposable bind mounts as
        # that identity before TemporaryDirectory performs its host cleanup.
        engine('run', '--rm', '--network', 'none', '--entrypoint', 'python',
               '-v', str(self.out) + ':/out', '-v', str(self.output) + ':/output',
               '-v', str(self.media) + ':/media', APP, '-c',
               "from pathlib import Path; import shutil; "
               "[(shutil.rmtree(p) if p.is_dir() and not p.is_symlink() else p.unlink()) "
               "for root in ('/out','/output','/media') for p in Path(root).iterdir()]")

    def name(self):
        name = 'media-unified-test-' + uuid.uuid4().hex[:12]
        self.names.append(name)
        return name

    def import_sources(self, *extra, output='media-watcher.db', check=True):
        args = ['run', '--name', self.name(), '--network', 'none', '--read-only',
                '--tmpfs', '/tmp:rw,mode=1777',
                '-v', str(self.sources) + ':/legacy:ro', '-v', str(self.out) + ':/out', IMPORTER]
        for provider in ('aw', 'bs'):
            args += ['--' + provider + '-db', '/legacy/' + provider + '.db',
                     '--' + provider + '-state', '/legacy/' + provider + '-state.json',
                     '--' + provider + '-config', '/legacy/' + provider + '-config.json']
        args += ['--output', '/out/' + output, '--report', '/out/import-report.json']
        return engine(*args, *extra, check=check)

    def start_app(self, run_workers=False, db_name='media-watcher.db'):
        # The configured provider roots model mounted libraries, not missing mounts.
        for provider in ('aw','bs'):
            root=self.media/provider
            root.mkdir(mode=0o777,exist_ok=True)
            root.chmod(0o777)
        settings = {'db': '/data/' + db_name, 'jd_api': 'http://127.0.0.1:19090', 'jd_web': '',
                    'queue_interval': 1 if run_workers else 0, 'scan_interval': 0,
                    'media_interval': 1 if run_workers else 0,
                    'providers': {p: {'base_url': 'http://127.0.0.1:19090', 'request_delay': 0,
                                     'languages': ['de'], 'media_dir': '/media/' + p} for p in ('aw', 'bs')}}
        (self.config / 'media-watcher.json').write_text(json.dumps(settings))
        name = self.name()
        engine('run', '-d', '--name', name, '--network', 'none',
               '-v', str(self.out) + ':/data', '-v', str(self.config) + ':/config:ro',
               '-v', str(self.output) + ':/output', '-v', str(self.media) + ':/media',
               '-e', 'MW_WEB_USER=fixture', '-e', 'MW_WEB_PASSWORD=fixture-only', APP)
        return name

    def python(self, name, code, check=True):
        return engine('exec', name, 'python', '-c', code, check=check)

    def http(self, name, path='/', auth=True, port=8080):
        token = base64.b64encode(b'fixture:fixture-only').decode()
        headers = {'Authorization': 'Basic ' + token} if auth else {}
        code = ("import urllib.request,urllib.error,json; r=urllib.request.Request(%r,headers=%r); "
                "\ntry:\n s=urllib.request.urlopen(r,timeout=3); print(json.dumps({'status':s.status,'body':s.read().decode()}))"
                "\nexcept urllib.error.HTTPError as e: print(json.dumps({'status':e.code,'body':e.read().decode()}))") % ('http://127.0.0.1:' + str(port) + path, headers)
        return json.loads(self.python(name, code).stdout)

    def post(self, name, path, values):
        token = json.loads(self.http(name, '/csrf')['body'])['token']
        auth = base64.b64encode(b'fixture:fixture-only').decode()
        code = ("import http.client,json,urllib.parse; c=http.client.HTTPConnection('127.0.0.1',8080,timeout=15); "
                "c.request('POST',%r,urllib.parse.urlencode(%r),%r); r=c.getresponse(); "
                "print(json.dumps({'status':r.status,'body':r.read().decode()})); c.close()") % (
                    path, dict(values, csrf=token), {'Authorization':'Basic ' + auth,
                    'Cookie':'mw_csrf=' + token, 'Origin':'http://127.0.0.1:8080',
                    'Content-Type':'application/x-www-form-urlencoded'})
        return json.loads(self.python(name, code).stdout)

    def wait_status(self, name, condition=lambda s: True, timeout=25):
        end = time.monotonic() + timeout
        last = ''
        while time.monotonic() < end:
            try:
                response = self.http(name, '/api/status')
                last = response['body']
                if response['status'] == 200:
                    body = json.loads(last)
                    if condition(body):
                        return body
            except (AssertionError, ValueError):
                pass
            time.sleep(.2)
        self.fail('app status timeout: ' + last + '\n' + engine('logs', name, check=False).stdout)

    def database_bytes(self):
        # Importer publishes 0600 as UID568. Docker CI's host UID need not match;
        # inspect via the shipped identity instead of chmodding sensitive output.
        result = engine('run', '--rm', '--network', 'none', '--entrypoint', 'python',
                        '-v', str(self.out) + ':/data', APP, '-c',
                        "from pathlib import Path; print(Path('/data/media-watcher.db').read_bytes().hex())")
        return bytes.fromhex(result.stdout.strip())

    def sql(self, query, params=()):
        code = ("import sqlite3,json; c=sqlite3.connect('/data/media-watcher.db'); "
                "c.row_factory=sqlite3.Row; print(json.dumps([dict(r) for r in c.execute(%r,%r)])); c.close()") % (query, params)
        result = engine('run', '--rm', '--network', 'none', '--entrypoint', 'python',
                        '-v', str(self.out) + ':/data', APP, '-c', code)
        return json.loads(result.stdout)

    def test_images_are_separate_and_only_one_web_port(self):
        p = engine('run', '--name', self.name(), '--network', 'none', '--entrypoint', 'python', APP, '-c',
                   "import importlib.util,os; assert os.getuid()==568; assert importlib.util.find_spec('legacy_importer') is None; import media_watcher.services")
        self.assertEqual(p.returncode, 0)
        p = engine('run', '--name', self.name(), '--network', 'none', '--entrypoint', 'python', IMPORTER, '-c',
                   "import importlib.util,os; assert os.getuid()==568; assert importlib.util.find_spec('legacy_importer'); assert importlib.util.find_spec('media_watcher.web') is None")
        self.assertEqual(p.returncode, 0)
        health = engine('image', 'inspect', '--format', '{{json .Config.Healthcheck}}', APP).stdout
        self.assertIn('health', health)
        ports = json.loads(engine('image', 'inspect', '--format', '{{json .Config.ExposedPorts}}', APP).stdout)
        self.assertEqual(set(ports), {'8080/tcp'})

    def test_offline_import_preserves_collisions_and_one_interface_serves_both(self):
        create_sources(self.sources)
        before = hashes(self.sources)
        self.import_sources()
        self.assertEqual(hashes(self.sources), before)
        self.assertEqual(len(self.sql('SELECT * FROM series')), 2)
        self.assertEqual(len(self.sql('SELECT * FROM episodes')), 10)
        self.assertEqual(len(self.sql('SELECT * FROM jobs')), 10)
        self.assertEqual({r['provider_id'] for r in self.sql('SELECT * FROM series')}, {'aw', 'bs'})
        extras = self.sql('SELECT s.provider_id,e.kind FROM episodes e JOIN series s ON s.id=e.series_id WHERE e.season=0')
        self.assertEqual({r['provider_id']: r['kind'] for r in extras}, {'aw': 'movie', 'bs': 'special'})
        failed = self.sql("SELECT attempts,rounds FROM jobs WHERE status='failed'")
        self.assertEqual(failed, [{'attempts': 2, 'rounds': 1}])
        self.assertEqual({r['uuid'] for r in self.sql('SELECT uuid FROM download_links')}, {101, 201})
        first = self.database_bytes()
        self.import_sources()
        self.assertEqual(self.database_bytes(), first)
        name = self.start_app()
        status = self.wait_status(name)
        self.assertEqual(len(status['series']), 2)
        self.assertEqual(self.http(name, auth=False)['status'], 401)
        root = self.http(name)['body']
        self.assertIn('<h1>Status</h1>', root)
        self.assertIn('Als Nächstes', root)
        self.assertNotIn('location.reload', root)
        self.assertIn('Fixture AW', root)
        self.assertIn('Fixture BS', root)
        series = self.http(name, '/series')['body']
        self.assertIn('<th>Folgen</th>', series)
        self.assertIn('Fixture AW', series)
        self.assertIn('Fixture BS', series)
        self.assertLessEqual(self.http(name, '/queue')['body'].count('<tr>'), 51)
        self.assertEqual(self.http(name, '/history')['status'], 200)
        only_aw = self.http(name, '/?provider=aw')['body']
        self.assertIn('Fixture AW', only_aw)
        self.assertNotIn('Fixture BS', only_aw)
        unavailable = self.python(name, "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8081/', timeout=1)", check=False)
        self.assertNotEqual(unavailable.returncode, 0)
        engine('exec', name, 'python', '-m', 'media_watcher', 'health')
        engine('stop', '-t', '15', name)
        self.assertEqual(engine('inspect', '--format', '{{.State.ExitCode}}', name).stdout.strip(), '0')
        engine('start', name)
        self.assertEqual(len(self.wait_status(name)['series']), 2)
        self.assertEqual(hashes(self.sources), before)

    def test_dry_run_and_corruption_do_not_publish_output(self):
        create_sources(self.sources)
        before = hashes(self.sources)
        self.import_sources('--dry-run')
        self.assertFalse((self.out / 'media-watcher.db').exists())
        self.assertEqual(hashes(self.sources), before)
        (self.sources / 'bs.db').write_bytes(b'not a sqlite database')
        p = self.import_sources(check=False)
        self.assertNotEqual(p.returncode, 0)
        self.assertFalse((self.out / 'media-watcher.db').exists())

    def test_read_only_wal_sources_are_not_mutated(self):
        connections = create_sources(self.sources, wal=True)
        try:
            self.assertTrue((self.sources / 'aw.db-wal').exists())
            before = hashes(self.sources)
            self.import_sources()
            self.assertEqual(hashes(self.sources), before)
            self.assertEqual(len(self.sql('SELECT * FROM jobs')), 10)
        finally:
            for c in connections:
                c.close()

    def test_runtime_rejects_legacy_database_without_import(self):
        create_sources(self.sources)
        shutil.copyfile(self.sources / 'aw.db', self.out / 'media-watcher.db')
        (self.out / 'media-watcher.db').chmod(0o666)
        before = self.database_bytes()
        name = self.start_app()
        end = time.monotonic() + 15
        while time.monotonic() < end:
            state = json.loads(engine('inspect', '--format', '{{json .State}}', name).stdout)
            if not state['Running']:
                self.assertNotEqual(state['ExitCode'], 0)
                break
            time.sleep(.2)
        else:
            self.fail('runtime did not reject legacy schema')
        self.assertEqual(self.database_bytes(), before)

    def test_operator_can_resolve_an_unobserved_submission_via_the_shipped_web(self):
        create_sources(self.sources)
        self.import_sources()
        name = self.start_app()
        self.wait_status(name)
        self.python(name, "import sqlite3; c=sqlite3.connect('/data/media-watcher.db'); "
                    "c.execute(\"UPDATE jobs SET status='submitting',submission_token='mw-acceptance-abandoned',link_uuids=NULL WHERE id=1\"); c.commit(); c.close()")
        pages = self.root / 'pages.json'
        pages.write_text(json.dumps(fixture_pages()))
        engine('cp', HERE / 'fake_jd.py', name + ':/run/media-watcher/fake_jd.py')
        engine('cp', pages, name + ':/run/media-watcher/pages.json')
        engine('exec', '-d', name, 'python', '/run/media-watcher/fake_jd.py', '--pages', '/run/media-watcher/pages.json')
        end = time.monotonic() + 5
        while time.monotonic() < end:
            try:
                if self.http(name, '/__state', port=19090)['status'] == 200: break
            except AssertionError: pass
            time.sleep(.1)
        self.assertIn('/jobs/1/resolve', self.http(name, '/queue')['body'])
        self.assertEqual(self.post(name, '/jobs/1/resolve', {'action':'skip'})['status'], 400)
        self.assertEqual(self.sql('SELECT status FROM jobs WHERE id=1')[0]['status'], 'submitting')
        self.assertEqual(self.post(name, '/jobs/1/resolve', {'action':'skip','acknowledge_unobserved':'1'})['status'], 303)
        self.assertEqual(self.sql('SELECT status FROM jobs WHERE id=1')[0]['status'], 'skipped')
        self.assertEqual(len(self.sql("SELECT * FROM meta WHERE key='abandoned_token:mw-acceptance-abandoned'")), 1)

    def test_unavailable_library_does_not_submit_downloads(self):
        create_sources(self.sources)
        self.import_sources()
        name=self.start_app(run_workers=True)
        self.wait_status(name)
        for provider in ('aw','bs'):
            (self.media/provider).rmdir()
        pages=self.root/'pages.json'
        pages.write_text(json.dumps(fixture_pages()))
        engine('cp',HERE/'fake_jd.py',name+':/run/media-watcher/fake_jd.py')
        engine('cp',pages,name+':/run/media-watcher/pages.json')
        engine('exec','-d',name,'python','/run/media-watcher/fake_jd.py','--pages','/run/media-watcher/pages.json')
        end=time.monotonic()+15
        blocked=set()
        while time.monotonic()<end:
            blocked={r['provider_id'] for r in self.sql("SELECT s.provider_id FROM jobs j JOIN episodes e ON e.id=j.episode_id JOIN series s ON s.id=e.series_id WHERE j.status='failed' AND j.error='Library preflight blocked: library_unavailable'")}
            if blocked=={'aw','bs'}: break
            time.sleep(.2)
        self.assertEqual(blocked,{'aw','bs'})
        state=json.loads(self.http(name,'/__state',port=19090)['body'])
        self.assertEqual([call for call in state['calls'] if call['path']=='linkgrabberv2/addLinks'],[])

    def test_shared_queue_recovers_imported_failures_without_duplicate_submissions(self):
        create_sources(self.sources)
        self.import_sources()
        name = self.start_app(run_workers=True)
        self.wait_status(name)
        pages = self.root / 'pages.json'
        pages.write_text(json.dumps(fixture_pages()))
        engine('cp', HERE / 'fake_jd.py', name + ':/run/media-watcher/fake_jd.py')
        engine('cp', pages, name + ':/run/media-watcher/pages.json')
        engine('exec', '-d', name, 'python', '/run/media-watcher/fake_jd.py', '--pages', '/run/media-watcher/pages.json')
        end = time.monotonic() + 30
        queued = None
        while time.monotonic() < end:
            self.wait_status(name)
            # The public status deliberately omits paths, UUIDs and tokens.
            jobs = self.sql('SELECT j.*,s.provider_id FROM jobs j JOIN episodes e ON e.id=j.episode_id JOIN series s ON s.id=e.series_id')
            fresh = [j for j in jobs if j['status'] == 'queued' and json.loads(j.get('link_uuids') or '[]') not in ([101], [201], [])]
            if fresh:
                queued = fresh[0]
                break
            time.sleep(.2)
        self.assertIsNotNone(queued, str([(j['id'],j['status'],j['error']) for j in self.sql('SELECT id,status,error FROM jobs')])+'\n'+engine('logs', name, check=False).stdout)
        assert queued is not None
        ids = queued['link_uuids']
        ids = json.loads(ids) if isinstance(ids, str) else ids
        before = json.loads(self.python(name, "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:19090/__state').read().decode())").stdout)
        adds = len([c for c in before['calls'] if c['path'] == 'linkgrabberv2/addLinks'])
        self.python(name, "import urllib.request; from pathlib import Path; Path('/data/jd-snapshot.json').write_bytes(urllib.request.urlopen('http://127.0.0.1:19090/__state').read())")
        engine('stop', '-t', '15', name)
        engine('start', name)
        self.wait_status(name)
        persisted = self.sql('SELECT status,submission_token,link_uuids FROM jobs WHERE id=?', (queued['id'],))[0]
        self.assertEqual(persisted['status'], 'queued')
        self.assertTrue(persisted['submission_token'])
        self.assertEqual(json.loads(persisted['link_uuids']), ids)
        engine('cp', HERE / 'fake_jd.py', name + ':/run/media-watcher/fake_jd.py')
        engine('cp', pages, name + ':/run/media-watcher/pages.json')
        engine('exec', '-d', name, 'python', '/run/media-watcher/fake_jd.py', '--pages', '/run/media-watcher/pages.json', '--state', '/data/jd-snapshot.json')
        time.sleep(2)
        restored = json.loads(self.python(name, "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:19090/__state').read().decode())").stdout)
        self.assertEqual(len([c for c in restored['calls'] if c['path'] == 'linkgrabberv2/addLinks']), adds)
        self.assertEqual(adds, 1)
        self.python(name, "import urllib.request,json; r=urllib.request.Request('http://127.0.0.1:19090/__finish',data=json.dumps({'uuids':%r}).encode(),headers={'Content-Type':'application/json'}); print(urllib.request.urlopen(r).read())" % ids)
        self.wait_status(name, lambda s: any(j['id'] == queued['id'] and j['status'] == 'done' for j in s['jobs']) and bool(self.sql('SELECT media_file FROM jobs WHERE id=?', (queued['id'],))[0]['media_file']), timeout=35)
        finished = self.sql('SELECT * FROM jobs WHERE id=?', (queued['id'],))[0]
        media_path = Path(finished['media_file']).relative_to('/media')
        self.assertEqual((self.media / media_path).read_bytes(), b'fixture-file-content-' + str(ids[0]).encode())
        self.wait_status(name, lambda s: any(j['status'] == 'queued' and j.get('provider_id') != queued.get('provider_id') for j in s['jobs']), timeout=25)


if __name__ == '__main__':
    unittest.main(verbosity=2)
