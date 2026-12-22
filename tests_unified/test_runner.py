"""Runner lifecycle tests: real process, signals, file locks and atomic status; fake work only where labelled."""
import contextlib
import io
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from media_watcher import runner


class RunnerTest(unittest.TestCase):
    def test_long_work_has_a_separate_bounded_execution_lease(self):
        now = 1000
        workers = {name: dict(state='ok', heartbeat=now, alive=True, stale_after=45,
                              task_timeout=3600) for name in ('web','queue','scan','media')}
        doc = dict(state='running', updated_at=now, pid=os.getpid(), workers=workers)
        workers['media'].update(state='running', heartbeat=now-120)
        self.assertTrue(runner.status_healthy(doc, now=now), 'legitimate long media move must not use the 45s idle deadline')
        workers['media']['heartbeat'] = now-3601
        self.assertFalse(runner.status_healthy(doc, now=now), 'hung operation still has a finite deadline')
        workers['media'].update(state='ok', heartbeat=now-46)
        self.assertFalse(runner.status_healthy(doc, now=now), 'completed worker must use its normal freshness deadline')
        workers['media'].update(state='running', heartbeat=now, alive=False)
        self.assertFalse(runner.status_healthy(doc, now=now), 'dead thread cannot be hidden by an execution lease')

    def test_db_lock_is_process_exclusive_and_released(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp)/'shared.db')
            with runner.instance_lock(path):
                cmd = [sys.executable,'-c','from media_watcher.runner import instance_lock; import sys;\nwith instance_lock(sys.argv[1]): pass',path]
                child = subprocess.run(cmd,capture_output=True,timeout=5)
                self.assertNotEqual(child.returncode,0)
            self.assertEqual(subprocess.run(cmd,capture_output=True,timeout=5).returncode,0)

    def test_independent_worker_failures_and_disabled_loops(self):
        class FakeWorkApplication:
            # Explicit fake work/dependency boundary, actual threads/status files.
            def __init__(self): self.scans = 0
            def tick(self): raise OSError('secret-do-not-log')
            def scan_tick(self): self.scans += 1
            def media_tick(self): raise AssertionError('disabled worker ran')
        with tempfile.TemporaryDirectory() as tmp:
            app = FakeWorkApplication(); stop = threading.Event()
            cfg = {'db':str(Path(tmp)/'db'),'host':'127.0.0.1','port':0,'jd_web':'',
                   'runtime_dir':tmp,'queue_interval':.05,'scan_interval':.05,'media_interval':0}
            t = threading.Thread(target=runner.serve_application,args=(app,cfg,stop))
            t.start()
            try:
                deadline = time.monotonic()+3
                while time.monotonic()<deadline:
                    try:
                        doc = json.loads((Path(tmp)/'status.json').read_text())
                        if app.scans >= 2 and doc['workers']['queue']['state'] == 'degraded': break
                    except (FileNotFoundError,KeyError): pass
                    time.sleep(.02)
                self.assertGreaterEqual(app.scans,2)
                self.assertEqual(doc['workers']['media']['state'],'disabled')
                self.assertEqual(doc['workers']['queue']['state'],'degraded')
                self.assertEqual(doc['workers']['queue']['task_timeout'], 600)
                self.assertNotIn('secret-do-not-log',json.dumps(doc))
                self.assertTrue(runner.status_healthy(doc))
                doc['workers']['scan']['heartbeat'] = 0
                self.assertFalse(runner.status_healthy(doc))
            finally:
                stop.set(); t.join(5)
            self.assertFalse(t.is_alive())
            self.assertFalse(runner.status_healthy(json.loads((Path(tmp)/'status.json').read_text())))

    def test_real_cli_process_health_and_sigterm_jd_offline(self):
        import http.client
        import socket
        with tempfile.TemporaryDirectory() as tmp:
            with socket.socket() as sock:
                sock.bind(('127.0.0.1',0)); port = sock.getsockname()[1]
            cfg = {'db':str(Path(tmp)/'real.db'),'runtime_dir':tmp,'host':'127.0.0.1','port':port,
                   'jd_api':'http://127.0.0.1:1','jd_web':'','queue_interval':1,'scan_interval':1,'media_interval':1}
            config = Path(tmp)/'config.json'; config.write_text(json.dumps(cfg))
            env = dict(os.environ,MW_CONFIG=str(config),MW_DB=cfg['db'])
            proc = subprocess.Popen([sys.executable,'-m','media_watcher'],env=env,stdout=subprocess.PIPE,stderr=subprocess.PIPE)
            try:
                deadline = time.monotonic()+7; doc = None
                while time.monotonic()<deadline and proc.poll() is None:
                    try:
                        doc = json.loads((Path(tmp)/'status.json').read_text())
                        if runner.status_healthy(doc): break
                    except (FileNotFoundError,ValueError): pass
                    time.sleep(.05)
                self.assertIsNone(proc.poll(), 'runtime exited before readiness')
                self.assertIsNotNone(doc)
                deadline = time.monotonic()+2
                while time.monotonic()<deadline:
                    doc = json.loads((Path(tmp)/'status.json').read_text())
                    if doc['workers']['queue']['state'] == 'degraded': break
                    time.sleep(.05)
                self.assertEqual(doc['workers']['queue']['state'],'degraded')
                conn = http.client.HTTPConnection('127.0.0.1',port,timeout=3)
                conn.request('GET','/api/status'); response = conn.getresponse()
                self.assertEqual(response.status,200)
                snapshot = json.loads(response.read())
                self.assertEqual(snapshot['series'],[])
                self.assertEqual(snapshot['jobs'],[])
                self.assertEqual(snapshot['pagination']['jobs']['per_page'],50)
                self.assertIn('dashboard',snapshot)
                conn.close()
                conn = http.client.HTTPConnection('127.0.0.1',port,timeout=3)
                conn.request('GET','/healthz'); response = conn.getresponse()
                self.assertEqual(response.status,200)
                self.assertEqual(json.loads(response.read())['workers']['queue'],'degraded'); conn.close()
                self.assertEqual(subprocess.run([sys.executable,'-m','media_watcher','health'],env=env,capture_output=True,timeout=3).returncode,0)
                second = subprocess.run([sys.executable,'-m','media_watcher','check'],env=env,capture_output=True,timeout=3)
                self.assertNotEqual(second.returncode,0)
                proc.send_signal(signal.SIGTERM); stdout, stderr = proc.communicate(timeout=5)
                self.assertEqual(proc.returncode,0,(stdout,stderr))
                self.assertEqual(subprocess.run([sys.executable,'-m','media_watcher','health'],env=env,capture_output=True,timeout=3).returncode,1)
                output = subprocess.run([sys.executable,'-m','media_watcher','config'],env=dict(env,MW_WEB_USER='test',MW_WEB_PASSWORD='HIDDEN'),capture_output=True,timeout=3)
                self.assertEqual(output.returncode,0)
                self.assertNotIn(b'HIDDEN',output.stdout)
            finally:
                if proc.poll() is None: proc.kill(); proc.wait()
                proc.stdout.close(); proc.stderr.close()

    def test_real_cli_all_workers_disabled_and_offline_check_reports_failure(self):
        import socket
        with tempfile.TemporaryDirectory() as tmp:
            with socket.socket() as sock:
                sock.bind(('127.0.0.1',0)); port = sock.getsockname()[1]
            config = Path(tmp)/'config.json'
            config.write_text(json.dumps({'db':str(Path(tmp)/'real.db'),'runtime_dir':tmp,'host':'127.0.0.1','port':port,
                                         'jd_api':'http://127.0.0.1:1','jd_web':'','queue_interval':0,'scan_interval':0,'media_interval':0}))
            env = dict(os.environ,MW_CONFIG=str(config))
            offline = subprocess.run([sys.executable,'-m','media_watcher','check'],env=env,capture_output=True,timeout=4)
            self.assertEqual(offline.returncode,1)
            for command in ('scan','media'):
                self.assertEqual(subprocess.run([sys.executable,'-m','media_watcher',command],env=env,capture_output=True,timeout=4).returncode,0)
            proc = subprocess.Popen([sys.executable,'-m','media_watcher'],env=env,stdout=subprocess.PIPE,stderr=subprocess.PIPE)
            try:
                deadline = time.monotonic()+4; doc = {}
                while time.monotonic()<deadline and proc.poll() is None:
                    try:
                        doc = json.loads((Path(tmp)/'status.json').read_text())
                        if runner.status_healthy(doc): break
                    except FileNotFoundError: pass
                    time.sleep(.02)
                self.assertTrue(runner.status_healthy(doc))
                self.assertEqual([doc['workers'][name]['state'] for name in ('queue','scan','media')],['disabled']*3)
                proc.terminate(); proc.communicate(timeout=4)
                self.assertEqual(proc.returncode,0)
            finally:
                if proc.poll() is None: proc.kill(); proc.wait()
                proc.stdout.close(); proc.stderr.close()

if __name__ == '__main__': unittest.main()
