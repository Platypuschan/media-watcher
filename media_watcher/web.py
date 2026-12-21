"""One shared, server-rendered UI; only the Application owns persistence."""
import base64
import binascii
import hmac
import html
import json
import re
import secrets
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

MAX_BODY = 65536
# Deliberately narrower than Application's administrative settings allowlist.
SAFE_SETTINGS = {
    'global': {'queue_interval': float, 'scan_interval': float, 'media_interval': float},
    'provider': {'languages': list, 'host_order': list,
                 'request_delay': float, 'retry_minutes': float, 'max_attempts': int,
                 'max_rounds': int, 'defer_hours': float, 'max_job_minutes': float,
                 'problem_minutes': float, 'stall_minutes': float, 'max_link_minutes': float,
                 'failed_grace_minutes': float},
}


def parse_values(values, allowed):
    result = {}
    for key, raw in values.items():
        if key == 'csrf':
            continue
        if key not in allowed or len(raw) != 1:
            raise ValueError('unsupported setting')
        value = raw[0]
        typ = allowed[key]
        if typ is list:
            result[key] = [s.strip() for s in value.split(',') if s.strip()]
        elif typ is bool:
            if value not in ('0','1'):
                raise ValueError('invalid boolean')
            result[key] = value == '1'
        else:
            result[key] = typ(value)
            if isinstance(result[key], (int,float)):
                import math
                if not math.isfinite(result[key]) or result[key] < 0:
                    raise ValueError('invalid number')
    return result


def esc(value):
    return html.escape(str(value if value is not None else ''), quote=True)


class Handler(BaseHTTPRequestHandler):
    server_version = 'media-watcher'

    def log_message(self, *args):
        pass  # URLs and user-controlled errors must not leak credentials.

    def send(self, body='', code=200, content_type='text/html; charset=utf-8', location=None):
        data = body.encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Referrer-Policy', 'same-origin')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('X-Frame-Options', 'SAMEORIGIN')
        if location:
            self.send_header('Location', location)
        token = self.csrf_cookie()
        if not token:
            token = getattr(self, 'page_token', None) or secrets.token_urlsafe(32)
            self.send_header('Set-Cookie', 'mw_csrf='+token+'; Path=/; HttpOnly; SameSite=Strict')
        self.end_headers()
        if self.command != 'HEAD': self.wfile.write(data)

    def csrf_cookie(self):
        from http.cookies import SimpleCookie, CookieError
        try:
            c = SimpleCookie(self.headers.get('Cookie',''))
            value = c['mw_csrf'].value if 'mw_csrf' in c else ''
            return value if re.fullmatch(r'[A-Za-z0-9_-]{43}', value) else ''
        except CookieError:
            return ''

    def authorized(self):
        cfg = self.server.config
        if not cfg.get('web_user'):
            return True
        try:
            scheme, token = self.headers.get('Authorization','').split(' ',1)
            decoded = base64.b64decode(token, validate=True).decode('utf-8') if scheme == 'Basic' else ''
            expected = cfg['web_user']+':'+cfg['web_password']
            if hmac.compare_digest(decoded.encode(),expected.encode()):
                return True
        except (ValueError, UnicodeError, binascii.Error):
            pass
        self.send_response(401)
        self.send_header('WWW-Authenticate', 'Basic realm="media-watcher", charset="UTF-8"')
        self.send_header('Content-Length','0')
        self.end_headers()
        return False

    def form(self, action, label, fields=''):
        return (f'<form method="post" action="{esc(action)}"><input type="hidden" name="csrf" '
                f'value="{esc(self.page_token)}">{fields}<button>{esc(label)}</button></form>')

    def page(self, title, body):
        return ('<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" '
                'content="width=device-width,initial-scale=1"><title>'+esc(title)+' · Media Watcher</title>'
                '<style>body{font:16px system-ui;max-width:1100px;margin:2em auto;padding:0 1em;'
                'background:#15191f;color:#eee}a{color:#8bc4ff}nav{display:flex;gap:1em;flex-wrap:wrap}'
                'table{width:100%;border-collapse:collapse}td,th{text-align:left;padding:.6em;border-bottom:1px solid #444}'
                'input,select,button{padding:.5em;margin:.2em;background:#252e39;color:#fff;border:1px solid #667}'
                'form{display:inline-block}label{display:block}section{padding:1em 0}</style>'
                '<nav><b>Media Watcher</b><a href="/">Series</a><a href="/queue">Queue</a>'
                '<a href="/errors">Errors</a><a href="/add">Add series</a><a href="/settings">Settings</a>'
                + ('<a href="/jd/">JDownloader</a>' if self.server.config.get('jd_web') else '')
                + '</nav><main><h1>'+esc(title)+'</h1>'+body+'</main>'
                '<script>if(["/","/queue","/errors"].includes(location.pathname)||/^\\/series\\/[0-9]+$/.test(location.pathname)){'
                'let previous;const events=new EventSource("/events"+location.search);'
                'events.onmessage=e=>{if(previous!==undefined&&previous!==e.data&&!document.querySelector("form :focus"))'
                '{events.close();location.reload()}previous=e.data};'
                'window.addEventListener("pagehide",()=>events.close(),{once:true})}</script></html>')

    def render(self, path, query):
        app = self.server.app
        provider = query.get('provider',[''])[0] or None
        if provider not in (None,'aw','bs'):
            raise ValueError('invalid provider')
        filters = '<p>Provider: <a href="?">All</a> · <a href="?provider=aw">AW</a> · <a href="?provider=bs">BS</a></p>'
        if path == '/':
            rows = app.list_series(provider=provider)
            body = filters+'<table><tr><th>Provider</th><th>Series</th></tr>'
            for s in rows:
                body += f'<tr><td>{esc(s["provider_id"])}</td><td><a href="/series/{int(s["id"])}">{esc(s["title"])}</a></td></tr>'
            return self.page('Series', body+'</table>')
        if path == '/add':
            fields = ('<label>Provider <select name="provider"><option>aw</option><option>bs</option></select></label>'
                      '<label>Series URL or slug <input name="value" required></label>'
                      '<label>Languages (comma-separated) <input name="languages" value="de,de-sub"></label>'
                      '<label>Include films/specials <input name="include_extras" type="checkbox" value="1"></label>'
                      '<label>Start season <input name="start_season" type="number" min="0" value="0"></label>'
                      '<label>Start episode <input name="start_episode" type="number" min="0" value="0"></label>'
                      '<label>Handle <input name="handle"></label>')
            return self.page('Add series', self.form('/add','Add',fields))
        if path in ('/queue','/errors'):
            jobs = app.list_jobs(provider=provider, status=query.get('status',[None])[0])
            if path == '/errors':
                jobs = [j for j in jobs if j.get('error') or j.get('move_error') or j.get('status') == 'failed']
            body = filters + self.jobs_table(jobs)
            return self.page('Queue' if path == '/queue' else 'Errors', body)
        match = re.fullmatch(r'/series/([1-9][0-9]*)',path)
        if match:
            ident = int(match[1]); s = app.get_series(ident)
            if not s:
                return None
            fields = ''
            for key, typ in {'languages':list,'handle':str,'include_extras':bool,'active':bool,'start_season':int,'start_episode':int}.items():
                value = s.get(key,'')
                if typ is list:
                    if isinstance(value,str):
                        try: value = json.loads(value)
                        except ValueError: value = value.split(',')
                    if isinstance(value,list): value = ','.join(value)
                if typ is bool:
                    field = f'<select name="{key}"><option value="1" {"selected" if value else ""}>Yes</option><option value="0" {"selected" if not value else ""}>No</option></select>'
                else:
                    field = f'<input name="{key}" value="{esc(value)}">'
                fields += f'<label>{esc(key)} {field}</label>'
            body = self.form(path+'/sync','Sync')+self.form(path+'/remove','Remove')
            body += '<section>'+self.form(path+'/preferences','Save preferences', fields)+'</section>'
            body += self.jobs_table([j for j in app.list_jobs(provider=s['provider_id']) if j.get('series_id') == ident])
            return self.page(s['title'],body)
        if path == '/settings':
            settings = app.get_settings(redact=True)
            body = '<p>Safe preferences only. Credentials and paths are administrator-managed. Worker interval changes take effect after restart.</p>'
            for scope in ('global','aw','bs'):
                allowed = SAFE_SETTINGS['global' if scope == 'global' else 'provider']
                fields = ''
                source = settings if scope == 'global' else settings.get('providers',{}).get(scope,{})
                for key, value in source.items():
                    if key not in allowed:
                        continue
                    if isinstance(value,list): value = ','.join(map(str,value))
                    if isinstance(value,bool): value = '1' if value else '0'
                    fields += f'<label>{esc(key)} <input name="{key}" value="{esc(value)}"></label>'
                body += '<section><h2>'+esc(scope)+'</h2>'+self.form('/settings/'+scope,'Save',fields)+'</section>'
            return self.page('Settings',body)
        return None

    def jobs_table(self,jobs):
        body = '<table><tr><th>Job</th><th>Provider / series</th><th>Episode / language</th><th>Status</th><th>Actions</th></tr>'
        for j in jobs:
            ident = int(j['id'])
            problem = ' · Dependency/action error' if j.get('error') or j.get('move_error') else ''
            actions = self.form(f'/jobs/{ident}/retry','Retry') + self.form(f'/jobs/{ident}/skip','Skip')
            if j.get('status') == 'submitting':
                fields = ('<p>Submission result unknown. Resolve only after checking JDownloader.</p>'
                          '<label>Action <select name="action"><option value="skip">Skip</option>'
                          '<option value="retry">Retry</option></select></label>'
                          '<label><input type="checkbox" name="acknowledge_unobserved" value="1">'
                          'Allow abandoning an unobserved submission; a late download may still appear.</label>')
                actions = self.form(f'/jobs/{ident}/resolve','Resolve submission',fields)
            body += (f'<tr><td>{ident}</td><td>{esc(j.get("provider_id"))} / {esc(j.get("series_title",j.get("series","")))}</td>'
                     f'<td>S{esc(j.get("season"))}E{esc(j.get("episode"))} / {esc(j.get("lang"))}</td>'
                     f'<td>{esc(j.get("status"))}{problem}</td><td>' + actions + '</td></tr>')
        return body+'</table>'

    def health(self):
        from pathlib import Path
        from .runner import status_healthy
        try:
            cfg = self.server.config
            doc = json.loads((Path(cfg['runtime_dir'])/'status.json').read_text())
            healthy = doc.get('db') == str(Path(cfg['db']).resolve()) and status_healthy(doc)
            valid = {'disabled','running','ok','degraded','dead'}
            workers = {key: (doc['workers'][key]['state'] if doc['workers'][key]['state'] in valid else 'unknown')
                       for key in ('web','queue','scan','media')}
            return {'healthy':bool(healthy),'workers':workers}
        except (OSError,ValueError,TypeError,KeyError):
            return {'healthy':False,'workers':{}}

    def status(self, query):
        provider = query.get('provider',[None])[0]
        if provider not in (None,'aw','bs'):
            raise ValueError('invalid provider')
        # Never publish service exception strings, URLs, paths, credentials, or settings.
        series_fields = {'id','provider_id','slug','title','languages','handle','include_extras','start_season','start_episode','active','last_full_sync'}
        job_fields = {'id','episode_id','series_id','provider_id','season','episode','lang','status','attempts','rounds','next_try','series_title','title'}
        series = [{k:v for k,v in s.items() if k in series_fields} for s in self.server.app.list_series(provider=provider)]
        jobs = []
        for row in self.server.app.list_jobs(provider=provider):
            job = {k:v for k,v in row.items() if k in job_fields}
            if row.get('error') or row.get('move_error'): job['error'] = 'Dependency/action error'
            jobs.append(job)
        return {'series':series,'jobs':jobs}

    def events(self, query):
        if not self.server.events_limit.acquire(blocking=False):
            return self.send('Too many live connections',503)
        self.send_response(200)
        self.send_header('Content-Type','text/event-stream; charset=utf-8')
        self.send_header('Cache-Control','no-store')
        self.send_header('X-Accel-Buffering','no')
        self.end_headers()
        self.close_connection = True
        last = None
        try:
            while not self.server.stop_event.is_set():
                try:
                    payload = json.dumps(self.status(query),sort_keys=True)
                except Exception:
                    payload = json.dumps({'unavailable': True})
                if payload != last:
                    self.wfile.write(('data: '+payload+'\n\n').encode()); last = payload
                else:
                    self.wfile.write(b': heartbeat\n\n')
                self.wfile.flush()
                self.server.stop_event.wait(2)
        except (OSError,ValueError):
            pass
        finally:
            self.server.events_limit.release()

    def proxy_request(self):
        """Adapted legacy HTTP/WebSocket byte relay, with verified TLS and strict boundaries."""
        import socket
        import ssl
        from http.cookies import SimpleCookie, CookieError
        parsed = urllib.parse.urlsplit(self.path)
        if not (parsed.path == '/jd' or parsed.path.startswith('/jd/')):
            return False
        target_url = self.server.config.get('jd_web')
        if not target_url:
            self.send('JDownloader proxy disabled',404); return True
        if not self.authorized(): return True
        if parsed.path == '/jd':
            self.send(code=303,location='/jd/'); return True
        upgrade = self.headers.get('Upgrade','').lower() == 'websocket'
        if (upgrade or self.command not in ('GET','HEAD')) and not self.same_origin():
            self.send('Cross-origin request rejected',403); return True
        try:
            n = int(self.headers.get('Content-Length','0'))
            if self.headers.get('Transfer-Encoding') or n < 0 or n > MAX_BODY:
                self.close_connection = True
                self.send('Invalid request body size',413); return True
            target = urllib.parse.urlsplit(target_url)
            if target.scheme not in ('http','https') or not target.hostname or target.username or target.query or target.fragment:
                raise ValueError('invalid configured proxy')
            suffix = self.path[len('/jd'):]
            decoded = urllib.parse.unquote(urllib.parse.urlsplit(suffix).path)
            if decoded.startswith('//') or any(part in ('.','..') for part in decoded.split('/')):
                self.send('Invalid proxy path',400); return True
            sock = socket.create_connection((target.hostname,target.port or (443 if target.scheme == 'https' else 80)),timeout=5)
            if target.scheme == 'https':
                sock = ssl.create_default_context().wrap_socket(sock,server_hostname=target.hostname)
        except (OSError,ValueError):
            self.send('JDownloader interface unavailable',502); return True
        hop = {'host','connection','keep-alive','proxy-connection','proxy-authorization','authorization','te','trailer','transfer-encoding','x-csrf-token','cookie'}
        hop.update(x.strip().lower() for x in self.headers.get('Connection','').split(','))
        hop.discard('upgrade') if upgrade else hop.add('upgrade')
        path = target.path.rstrip('/')+suffix
        lines = [f'{self.command} {path} HTTP/1.1', f'Host: {target.netloc}',
                 'Connection: '+('Upgrade' if upgrade else 'close'), 'X-Forwarded-Prefix: /jd']
        lines += [f'{k}: {v}' for k,v in self.headers.items() if k.lower() not in hop and not k.lower().startswith('x-forwarded-')]
        try:
            cookies = SimpleCookie(self.headers.get('Cookie',''))
            if 'mw_csrf' in cookies: del cookies['mw_csrf']
            if cookies: lines.append('Cookie: '+'; '.join(m.OutputString() for m in cookies.values()))
        except CookieError:
            pass
        self.close_connection = True
        try:
            sock.sendall(('\r\n'.join(lines)+'\r\n\r\n').encode('latin-1'))
            if n:
                data = self.rfile.read(n)
                if len(data) != n: return True
                sock.sendall(data)
            if upgrade:
                # Header/body timeouts must not become WebSocket idle limits.
                # Raw upstream reads use a short polling timeout so shutdown is
                # still observed; the buffered client reader cannot be retried
                # after a timeout, so leave it blocking and close it below.
                self.connection.settimeout(None)
                sock.settimeout(1)
                threading.Thread(target=_pump,args=(self.rfile.read1,sock,self.server.stop_event),daemon=True).start()
            _pump(sock.recv,self.connection,self.server.stop_event,idle_ok=upgrade)
        except (OSError,ValueError):
            pass
        finally:
            if upgrade:
                for connection in (sock, self.connection):
                    try: connection.shutdown(socket.SHUT_RDWR)
                    except OSError: pass
            sock.close()
        return True

    def do_GET(self):
        if self.proxy_request() or not self.authorized():
            return
        self.page_token = self.csrf_cookie() or secrets.token_urlsafe(32)
        parsed = urllib.parse.urlsplit(self.path)
        try:
            query = urllib.parse.parse_qs(parsed.query,max_num_fields=100)
            if parsed.path == '/csrf':
                return self.send(json.dumps({'token':self.page_token}),content_type='application/json')
            if parsed.path == '/healthz':
                document = self.health()
                return self.send(json.dumps(document),200 if document['healthy'] else 503,content_type='application/json')
            if parsed.path == '/api/status':
                return self.send(json.dumps(self.status(query)),content_type='application/json')
            if parsed.path == '/events':
                return self.events(query)
            body = self.render(parsed.path, query)
            self.send(body or 'Not found',200 if body else 404)
        except (KeyError,StopIteration):
            self.send('Not found',404)
        except ValueError:
            self.send('Invalid request',400)
        except Exception:
            self.send('Service temporarily unavailable',503)

    def same_origin(self):
        src = self.headers.get('Origin') or self.headers.get('Referer')
        if not src:
            return False
        try:
            parsed = urllib.parse.urlsplit(src)
            return parsed.scheme in ('http','https') and parsed.netloc == self.headers.get('Host') and not parsed.username
        except ValueError:
            return False

    def do_other(self):
        if self.proxy_request() or not self.authorized(): return
        self.send('Method not allowed',405)

    do_HEAD = do_PUT = do_DELETE = do_PATCH = do_OPTIONS = do_other

    def do_POST(self):
        if self.proxy_request() or not self.authorized():
            return
        if not self.same_origin():
            return self.send('Cross-origin request rejected',403)
        try:
            n = int(self.headers.get('Content-Length','-1'))
            if self.headers.get('Transfer-Encoding') or n < 0 or n > MAX_BODY:
                self.close_connection = True
                return self.send('Invalid request body size',413)
            data = self.rfile.read(n)
            if len(data) != n:
                raise ValueError('incomplete body')
            values = urllib.parse.parse_qs(data.decode('utf-8'),max_num_fields=100)
            get = lambda key, default='': values.get(key,[default])[0]
            token = self.csrf_cookie()
            supplied = self.headers.get('X-CSRF-Token') or get('csrf')
            if not token or not hmac.compare_digest(token,supplied):
                return self.send('CSRF token rejected',403)
            if urllib.parse.urlsplit(self.path).path == '/add':
                provider = get('provider')
                if provider not in ('aw','bs'):
                    raise ValueError('invalid provider')
                start_season, start_episode = int(get('start_season','0')), int(get('start_episode','0'))
                if start_season < 0 or start_episode < 0: raise ValueError('invalid start position')
                ident = self.server.app.add_series(provider,get('value'),
                    languages=[x.strip() for x in get('languages').split(',') if x.strip()] or None,
                    include_extras=get('include_extras') == '1', start_season=start_season,
                    start_episode=start_episode, handle=get('handle') or None)
                return self.send(code=303,location='/series/'+str(int(ident)))
            path = urllib.parse.urlsplit(self.path).path
            match = re.fullmatch(r'/series/([1-9][0-9]*)/(sync|remove|preferences)',path)
            if match:
                ident, action = int(match[1]),match[2]
                app = self.server.app
                if action == 'preferences':
                    fields = parse_values(values, {'languages':list,'handle':str,'include_extras':bool,'active':bool,'start_season':int,'start_episode':int})
                    app.set_series(ident, **fields)
                elif action == 'sync': app.sync_series(ident)
                else: app.remove_series(ident)
                return self.send(code=303,location='/' if action == 'remove' else f'/series/{ident}')
            match = re.fullmatch(r'/jobs/([1-9][0-9]*)/resolve',path)
            if match:
                self.server.app.resolve_submission(int(match[1]), get('action'),
                    acknowledge_unobserved=get('acknowledge_unobserved') == '1')
                return self.send(code=303,location='/queue')
            match = re.fullmatch(r'/jobs/([1-9][0-9]*)/(retry|skip)',path)
            if match:
                method = self.server.app.retry_job if match[2] == 'retry' else self.server.app.skip_job
                method(int(match[1]))
                return self.send(code=303,location='/queue')
            match = re.fullmatch(r'/settings/(global|aw|bs)',path)
            if match:
                scope = match[1]
                fields = parse_values(values, SAFE_SETTINGS['global' if scope == 'global' else 'provider'])
                self.server.app.update_settings(scope, fields)
                return self.send(code=303,location='/settings')
            self.send('Not found',404)
        except (ValueError, UnicodeError):
            self.send('Invalid request or action unavailable',400)
        except Exception:
            self.send('Action failed; check dependency status and retry',503)


def _pump(read, sock, stop, idle_ok=False):
    """Half-close relay; raw WebSocket reads may poll without treating idle as EOF."""
    import socket
    try:
        while not stop.is_set():
            try:
                data = read(65536)
            except TimeoutError:
                if idle_ok: continue
                break
            if not data: break
            sock.sendall(data)
    except (OSError,ValueError):
        pass
    finally:
        try: sock.shutdown(socket.SHUT_WR)
        except OSError: pass


class Server(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 64

    def __init__(self,*args,**kwargs):
        self.request_limit = threading.BoundedSemaphore(64)
        super().__init__(*args,**kwargs)

    def process_request(self,request,address):
        # Admit before starting a request thread, including slow/incomplete headers.
        if not self.request_limit.acquire(blocking=False):
            self.shutdown_request(request)
            return
        request.settimeout(10)
        try: super().process_request(request,address)
        except BaseException:
            self.request_limit.release()
            raise

    def process_request_thread(self,request,address):
        try: super().process_request_thread(request,address)
        finally: self.request_limit.release()

    def handle_error(self,request,address):
        pass  # No uncontrolled exception strings or request paths in logs.


def create_server(app, config, stop_event=None):
    if bool(config.get('web_user')) != bool(config.get('web_password')):
        raise ValueError('web authentication requires both user and password')
    server = Server((config.get('host','0.0.0.0'),int(config.get('port',8080))),Handler)
    server.daemon_threads = True
    server.events_limit = threading.BoundedSemaphore(16)
    server.app, server.config = app, dict(config)
    server.stop_event = stop_event if stop_event is not None else threading.Event()
    return server


def serve(app, config, stop_event=None):
    server = create_server(app,config,stop_event)
    server.timeout = .2
    try:
        while not server.stop_event.is_set():
            server.handle_request()
    finally:
        server.server_close()
