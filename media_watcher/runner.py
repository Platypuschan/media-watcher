"""Unified CLI and independent worker lifecycle. Imports do not start an application."""
from contextlib import contextmanager
import fcntl
import os
import json
import math
import signal
import tempfile
import threading
import time
from pathlib import Path


def atomic_status(path, document):
    path = Path(path)
    path.parent.mkdir(parents=True,exist_ok=True)
    temp = None
    try:
        with tempfile.NamedTemporaryFile(mode='w',dir=path.parent,prefix='.status-',delete=False) as f:
            temp = f.name
            json.dump(document,f,sort_keys=True,allow_nan=False)
            f.flush(); os.fsync(f.fileno())
        os.replace(temp,path)
    finally:
        if temp and os.path.exists(temp): os.unlink(temp)


def status_healthy(document, now=None):
    try:
        now = time.time() if now is None else now
        if document['state'] != 'running' or now-document['updated_at'] > 10 or document['updated_at'] > now+5:
            return False
        os.kill(int(document['pid']),0)
        for name in ('web','queue','scan','media'):
            worker = document['workers'][name]
            if worker['state'] == 'disabled' and name != 'web': continue
            if worker['state'] not in ('running','ok','degraded') or not worker['alive']:
                return False
            age = now-worker['heartbeat']
            # Work can legitimately take longer than the idle heartbeat interval
            # (large cross-filesystem copies, a full source scan, JD collection).
            # This is a finite execution lease, not an alive-thread heartbeat:
            # a permanently blocked operation eventually becomes unhealthy.
            limit = worker.get('task_timeout', worker['stale_after']) if worker['state'] == 'running' else worker['stale_after']
            if age < -5 or age > limit: return False
        return True
    except (KeyError,ValueError,TypeError,OSError):
        return False


def result_degraded(name, result):
    if not isinstance(result,dict): return False
    if name == 'scan': return bool(result)  # sync_all returns {series_id: sanitized error}.
    return (result.get('state') in ('jd_unavailable','failed','error') or
            result.get('jd_available') is False or result.get('dependency') == 'offline')


def serve_application(app, config, stop_event=None):
    """Independent bounded loops. A dependency error is degraded, never hidden by another worker."""
    from . import web
    stop = stop_event if stop_event is not None else threading.Event()
    mutex = threading.Lock()
    workers = {}
    threads = {}
    failed = threading.Event()
    status_path = Path(config['runtime_dir'])/'status.json'
    server = web.create_server(app,config,stop)  # Bind before advertising readiness, no JD startup request.
    server.timeout = .2

    def loop(name, method, interval):
        while not stop.is_set():
            with mutex:
                workers[name].update(heartbeat=time.time(),state='running')
            try:
                result = method()
                # Explicit service dependency state may also be returned rather than raised.
                degraded = result_degraded(name,result)
                state = 'degraded' if degraded else 'ok'
            except Exception:
                state = 'degraded'
            with mutex:
                workers[name].update(heartbeat=time.time(),state=state)
            if stop.wait(interval): break

    def web_loop():
        try:
            while not stop.is_set(): server.handle_request()
        except Exception:
            failed.set()
        finally:
            server.server_close()

    try:
        for name,method,interval in [('queue',app.tick,config['queue_interval']),('scan',app.scan_tick,config['scan_interval']),('media',app.media_tick,config['media_interval'])]:
            interval = float(interval)
            if interval < 0: raise ValueError('Worker interval cannot be negative')
            task_timeout = float(config.get(name+'_task_timeout_seconds', {'queue':600,'scan':21600,'media':21600}[name]))
            if task_timeout <= 0 or not math.isfinite(task_timeout):
                raise ValueError('Worker execution lease must be finite and positive')
            workers[name] = dict(state='disabled' if interval == 0 else 'running', heartbeat=time.time(),alive=interval != 0,stale_after=max(30,interval*3),task_timeout=task_timeout)
            if interval:
                threads[name] = threading.Thread(target=loop,args=(name,method,interval),name='mw-'+name,daemon=True)
        workers['web'] = dict(state='running',heartbeat=time.time(),alive=True,stale_after=10)
        threads['web'] = threading.Thread(target=web_loop,name='mw-web',daemon=True)
        for thread in threads.values(): thread.start()
        while not stop.is_set():
            with mutex:
                for name,thread in threads.items():
                    workers[name]['alive'] = thread.is_alive()
                    if not thread.is_alive(): workers[name]['state'] = 'dead'; failed.set()
                if threads['web'].is_alive(): workers['web']['heartbeat'] = time.time()
                document = dict(pid=os.getpid(),db=str(Path(config['db']).resolve()),state='running',updated_at=time.time(),workers={k:dict(v) for k,v in workers.items()})
            atomic_status(status_path,document)
            if failed.is_set(): break
            stop.wait(.2)
    finally:
        stop.set()
        deadline = time.monotonic()+10
        for thread in threads.values():
            if thread.ident is not None: thread.join(max(0,deadline-time.monotonic()))
        server.server_close()
        with mutex:
            document = dict(pid=os.getpid(),db=str(Path(config['db']).resolve()),state='stopped',updated_at=time.time(),workers={k:dict(v) for k,v in workers.items()})
        atomic_status(status_path,document)
    return 1 if failed.is_set() or any(t.is_alive() for t in threads.values()) else 0


def safe_config(value):
    """Redact credentials, including administrator URLs with userinfo or query secrets."""
    import urllib.parse
    if isinstance(value,dict):
        return {k: ('***' if any(s in k.lower() for s in ('password','secret','token','api_key','apikey')) and v else safe_config(v))
                for k,v in value.items() if not k.startswith('_')}
    if isinstance(value,list): return [safe_config(v) for v in value]
    if isinstance(value,str) and '://' in value:
        try:
            u = urllib.parse.urlsplit(value)
            host = u.hostname or ''
            if ':' in host: host = '['+host+']'
            if u.port: host += ':'+str(u.port)
            return urllib.parse.urlunsplit((u.scheme,host,u.path,'',''))
        except ValueError: return '***'
    return value


def main(argv=None):
    import argparse
    import sys
    from .config import load
    parser = argparse.ArgumentParser(prog='media-watcher',description='Shared AW/BS application')
    parser.add_argument('command',nargs='?',default='serve',choices=('serve','config','health','check','scan','media'))
    args = parser.parse_args(argv)
    try:
        cfg = load()
        if args.command == 'config':
            print(json.dumps(safe_config(cfg),sort_keys=True,indent=2)); return 0
        if args.command == 'health':
            try:
                document = json.loads((Path(cfg['runtime_dir'])/'status.json').read_text())
                healthy = document.get('db') == str(Path(cfg['db']).resolve()) and status_healthy(document)
            except (OSError,ValueError): healthy = False
            print('healthy' if healthy else 'unhealthy'); return 0 if healthy else 1
        # No core, JD, provider, or web import needed by config/health commands.
        from .services import Application
        with instance_lock(cfg['db']):
            app = Application(cfg)
            if args.command != 'serve':
                method = {'check':app.tick,'scan':app.scan_tick,'media':app.media_tick}[args.command]
                result = method()
                if result_degraded('queue' if args.command == 'check' else args.command,result):
                    print(args.command+' dependency unavailable',file=sys.stderr); return 1
                print(args.command+' completed'); return 0
            stop = threading.Event()
            previous = {}
            if threading.current_thread() is threading.main_thread():
                for sig in (signal.SIGTERM,signal.SIGINT):
                    previous[sig] = signal.signal(sig,lambda *_: stop.set())
            try:
                return serve_application(app,cfg,stop)
            finally:
                for sig,handler in previous.items(): signal.signal(sig,handler)
    except Exception:
        # Never echo exception strings: JD URLs and config values can contain secrets.
        print('media-watcher: operation failed (configuration, database lock, or dependency unavailable)',file=sys.stderr)
        return 1


@contextmanager
def instance_lock(db_path):
    """Lock next to the canonical DB, never a runtime-dir lock that another instance can bypass."""
    path = Path(db_path).expanduser().resolve()
    path.parent.mkdir(parents=True,exist_ok=True)
    with open(str(path)+'.instance.lock','a') as lock:
        try:
            fcntl.flock(lock,fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError('Another service instance owns this database') from None
        try:
            yield
        finally:
            fcntl.flock(lock,fcntl.LOCK_UN)
