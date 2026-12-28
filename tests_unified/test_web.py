"""Loopback transport tests with an explicitly fake Application (no DB/service coverage)."""
import base64
import http.client
import threading
import unittest
import urllib.parse
from media_watcher import web


class FakeApplication:
    def __init__(self):
        self.series = []
        self.calls = []
    def list_series(self, provider=None):
        return [s for s in self.series if not provider or s['provider_id'] == provider]
    def list_jobs(self, provider=None, status=None):
        return []
    def dashboard(self, provider=None, limit=10):
        return {'activity': [], 'next_jobs': [], 'deferred_count': 0,
                'workers': {'queue_enabled': True, 'scan_enabled': True, 'media_enabled': True}}
    def jobs_page(self, provider=None, view='queue', series_id=None, page=1, per_page=50):
        rows = self.list_jobs(provider=provider)
        if series_id is not None:
            rows = [r for r in rows if r.get('series_id') == series_id]
        if view == 'queue':
            rows = [r for r in rows if r.get('status') in ('new','queued','submitting') or
                    (r.get('status') == 'done' and r.get('file') and not r.get('media_file'))]
        elif view == 'history':
            rows = [r for r in rows if r.get('status') in ('done','skipped')]
        elif view == 'errors':
            rows = [r for r in rows if r.get('status') == 'failed' or r.get('error') or r.get('move_error')]
        pages = max(1, (len(rows)+per_page-1)//per_page)
        page = min(page, pages)
        return dict(items=rows[(page-1)*per_page:page*per_page], total=len(rows), page=page, per_page=per_page, pages=pages)
    def add_series(self, provider, value, **kw):
        self.calls.append(('add', provider, value, kw))
        self.series.append(dict(id=len(self.series)+1, provider_id=provider, title=value, **kw))
        return len(self.series)
    def series_progress(self, ident):
        return dict(completed_episodes=0, total_episodes=0, failed_episodes=0)

    def get_series(self, ident):
        return next(s for s in self.series if s['id'] == ident)
    def sync_series(self, ident): self.calls.append(('sync', ident))
    def remove_series(self, ident): self.calls.append(('remove', ident))
    def set_series(self, ident, **kw): self.calls.append(('prefs', ident, kw))
    def retry_job(self, ident): self.calls.append(('retry', ident))
    def skip_job(self, ident): self.calls.append(('skip', ident))
    def resolve_submission(self, ident, action, acknowledge_unobserved=False):
        if action not in ('skip', 'retry'):
            raise ValueError('invalid action')
        self.calls.append(('resolve', ident, action, acknowledge_unobserved))
    def get_settings(self, redact=True):
        return {'web_password': 'NEVER-EXPOSE', 'queue_interval': 15, 'providers': {'aw': {'languages': ['de']}, 'bs': {}}}
    def update_settings(self, scope, values): self.calls.append(('settings', scope, values))


class WebTransportTest(unittest.TestCase):
    def setUp(self):
        self.app = FakeApplication()
        self.stop = threading.Event()
        self.server = web.create_server(self.app, {'host':'127.0.0.1','port':0,'jd_web':''}, self.stop)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.host = '127.0.0.1:%s' % self.server.server_port
    def tearDown(self):
        self.stop.set(); self.server.shutdown(); self.server.server_close(); self.thread.join(2)
    def req(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection(self.host, timeout=3)
        conn.request(method, path, body, headers or {})
        r = conn.getresponse(); result = (r.status, dict(r.getheaders()), r.read().decode()); conn.close()
        return result
    def token(self):
        _, headers, _ = self.req('GET','/')
        return headers['Set-Cookie'].split(';')[0].split('=',1)[1]
    def post(self, path, values):
        token = self.token()
        return self.req('POST', path, urllib.parse.urlencode(dict(values, csrf=token)),
            {'Cookie':'mw_csrf='+token,'Origin':'http://'+self.host,'Content-Type':'application/x-www-form-urlencoded'})
    def test_queue_describes_downloaded_files_awaiting_move(self):
        rows = [dict(id=4,provider_id='aw',status='done',series_title='Move me',phase='awaiting_move',file='/fixture/download.mkv')]
        self.app.list_jobs = lambda **kw: rows
        status, _, text = self.req('GET','/queue')
        self.assertEqual(status,200)
        self.assertIn('Warte auf Medienverschiebung',text)
        self.assertNotIn('<td>done</td>',text)

    def test_live_updates_are_compact_fragments_not_full_reloads(self):
        import json
        _, _, body = self.req('GET','/queue')
        self.assertNotIn('location.reload',body)
        self.assertIn('X-MW-Fragment',body)
        self.assertIn('live-content',body)
        status, _, fragment = self.req('GET','/queue',headers={'X-MW-Fragment':'1'})
        self.assertEqual(status,200)
        self.assertNotIn('<html',fragment)
        self.assertNotIn('<nav',fragment)
        self.assertIn('<h1>Queue</h1>',fragment)
        conn = http.client.HTTPConnection(self.host,timeout=3)
        try:
            conn.request('GET','/events?view=queue')
            response = conn.getresponse()
            line = response.readline()
            self.assertLess(len(line),150)
            self.assertEqual(set(json.loads(line.decode()[6:])),{'revision'})
        finally: conn.close()

    def test_api_status_is_bounded_and_redacts_dashboard(self):
        import json
        self.app.series = [dict(id=i,provider_id='aw',title=f'Show {i}',completed_episodes=11,total_episodes=15) for i in range(1,530)]
        self.app.list_jobs = lambda **kw: (_ for _ in ()).throw(AssertionError('unbounded job read'))
        self.app.jobs_page = lambda **kw: dict(items=[dict(id=1,status='queued',phase='waiting',file='SECRET-PATH',url='SECRET-URL')],total=26199,page=1,pages=524,per_page=50)
        self.app.dashboard = lambda **kw: dict(activity=[dict(kind='moving',series_title='Show',file='SECRET-PATH')],
            next_jobs=[dict(id=2,series_title='Next',submission_token='SECRET-TOKEN')],deferred_count=0,
            workers={'queue_enabled':True,'scan_enabled':False,'media_enabled':True})
        code, _, text = self.req('GET','/api/status')
        self.assertEqual(code,200)
        data = json.loads(text)
        self.assertEqual(len(data['series']),50)
        self.assertEqual(data['pagination']['jobs']['total'],26199)
        self.assertEqual(data['jobs'][0].get('phase'),'waiting')
        self.assertIn('dashboard',data)
        self.assertNotIn('SECRET',text)
        self.assertLess(len(text),15000)
        self.assertEqual(self.req('GET','/api/status?view=evil')[0],400)

    def test_series_detail_uses_bounded_job_query(self):
        self.app.series = [dict(id=1,provider_id='aw',title='One series',languages=['de'])]
        self.app.list_jobs = lambda **kw: (_ for _ in ()).throw(AssertionError('unbounded job read'))
        calls = []
        def paged(**kwargs):
            calls.append(kwargs)
            return dict(items=[],total=1000,page=1,pages=20,per_page=50)
        self.app.jobs_page = paged
        self.assertEqual(self.req('GET','/series/1')[0],200)
        self.assertEqual(calls[-1]['series_id'],1)
        self.assertEqual(calls[-1]['per_page'],50)

    def test_series_progress_and_pagination(self):
        self.app.series = [dict(id=i,provider_id='aw',title=f'Show {i}',active=True,
                                completed_episodes=11,total_episodes=15) for i in range(1,70)]
        status, _, text = self.req('GET','/series')
        self.assertEqual(status,200)
        self.assertIn('11/15',text)
        self.assertEqual(text.count('<td>11/15</td>'),50)
        self.assertNotIn('href="/series/51"',text)
        self.assertIn('href="/series/69"',self.req('GET','/series?page=2')[2])

    def test_queue_excludes_completed_and_bounds_action_forms(self):
        rows = [dict(id=i, provider_id='aw', status='new', series_title='Open') for i in range(1,106)]
        rows.append(dict(id=900,provider_id='aw',status='done',series_title='Already finished',media_file='/media/done.mkv'))
        self.app.list_jobs = lambda **kw: rows
        status, _, text = self.req('GET','/queue')
        self.assertEqual(status,200)
        self.assertNotIn('Already finished',text)
        self.assertEqual(text.count('<form '),100)
        self.assertIn('page=2',text)
        self.assertNotIn('/jobs/51/',text)
        status, _, text = self.req('GET','/queue?page=3&provider=aw')
        self.assertEqual(status,200)
        self.assertIn('/jobs/105/',text)
        self.assertNotIn('/jobs/1/',text)
        self.assertIn('provider=aw',text)
        self.assertEqual(self.req('GET','/queue?page=0')[0],400)
        self.assertEqual(self.req('GET','/queue?page=wrong')[0],400)
        self.assertIn('Already finished',self.req('GET','/history')[2])

    def test_status_is_home_with_real_activity_and_next_jobs(self):
        self.app.dashboard = lambda **kw: dict(activity=[dict(kind='moving',series_title='<Moving>',season=1,episode=2,lang='de')],
            next_jobs=[dict(id=4,series_title='Next show',season=2,episode=3,lang='de')], deferred_count=2,
            workers={'queue_enabled':False,'scan_enabled':False,'media_enabled':False})
        status, _, text = self.req('GET','/')
        self.assertEqual(status,200)
        self.assertIn('<h1>Status</h1>',text)
        self.assertIn('Verschiebe',text)
        self.assertIn('&lt;Moving&gt;',text)
        self.assertIn('Next show',text)
        self.assertIn('deaktiviert',text)
        self.assertIn('href="/series"',text)

    def test_both_provider_add_flow_and_escaped_filtered_overview(self):
        for provider in ('aw','bs'):
            self.assertEqual(self.post('/add', {'provider':provider,'value':'<script>'+provider,'languages':'de,en-sub'})[0],303)
        status, _, text = self.req('GET','/series?provider=bs')
        self.assertEqual(status,200)
        self.assertIn('&lt;script&gt;bs',text)
        self.assertNotIn('&lt;script&gt;aw',text)
        self.assertIn('/series/2',text)
        self.assertEqual(self.app.calls[1][1], 'bs')

    def test_series_and_jobs_actions_and_safe_settings(self):
        self.post('/add', {'provider':'aw','value':'one'})
        self.assertEqual(self.req('GET','/series/1')[0],200)
        for path in ('/series/1/sync','/series/1/preferences','/jobs/91/retry','/jobs/91/skip','/series/1/remove'):
            self.assertEqual(self.post(path, {'languages':'de','handle':'TEST','active':'1'})[0],303,path)
        self.assertEqual([c[0] for c in self.app.calls], ['add','sync','prefs','retry','skip','remove'])
        self.assertEqual(self.req('GET','/queue')[0],200)
        self.assertEqual(self.req('GET','/errors')[0],200)
        status, _, text = self.req('GET','/settings')
        self.assertEqual(status,200)
        self.assertNotIn('NEVER-EXPOSE',text)
        self.assertIn('value="de"',text)
        self.assertEqual(self.post('/settings/aw', {'retry_minutes':'4','languages':'de,en-sub'})[0],303)
        self.assertEqual(self.app.calls[-1], ('settings','aw',{'retry_minutes':4.0,'languages':['de','en-sub']}))
        self.assertEqual(self.post('/settings/global', {'db':'/evil'})[0],400)

    def test_explicit_ambiguous_submission_resolution_is_visible_and_csrf_protected(self):
        self.app.list_jobs = lambda **kw: [dict(id=8, provider_id='aw', status='submitting')]
        code, _, body = self.req('GET', '/queue')
        self.assertEqual(code, 200)
        self.assertIn('/jobs/8/resolve', body)
        self.assertIn('acknowledge_unobserved', body)
        self.assertNotIn('/jobs/8/retry', body)
        self.assertEqual(self.req('POST', '/jobs/8/resolve', 'action=skip',
                                 {'Origin':'http://' + self.host})[0], 403)
        self.assertEqual(self.post('/jobs/8/resolve', {'action':'skip'})[0], 303)
        self.assertEqual(self.app.calls[-1], ('resolve', 8, 'skip', False))
        self.assertEqual(self.post('/jobs/8/resolve', {'action':'retry', 'acknowledge_unobserved':'1'})[0], 303)
        self.assertEqual(self.app.calls[-1], ('resolve', 8, 'retry', True))
        self.assertEqual(self.post('/jobs/8/resolve', {'action':'other'})[0], 400)

    def test_api_csrf_header_auth_bounds_and_sse(self):
        import json
        status, headers, text = self.req('GET','/csrf')
        self.assertEqual(status,200)
        token = json.loads(text)['token']
        self.assertIn(token,headers['Set-Cookie'])
        h = {'Origin':'http://'+self.host,'Cookie':'mw_csrf='+token,'X-CSRF-Token':token}
        self.assertEqual(self.req('POST','/jobs/1/retry','',h)[0],303)
        self.assertEqual(self.req('POST','/jobs/1/retry','',dict(h,Origin='http://evil'))[0],403)
        self.assertEqual(self.req('POST','/jobs/1/retry','',{'Origin':'http://'+self.host})[0],403)
        self.assertEqual(self.req('POST','/add','x'*65537,h)[0],413)
        status, _, text = self.req('GET','/api/status?provider=aw')
        self.assertEqual(status,200)
        snapshot = json.loads(text)
        self.assertEqual(snapshot['series'],[])
        self.assertEqual(snapshot['jobs'],[])
        self.assertEqual(snapshot['pagination']['jobs']['per_page'],50)
        self.assertEqual(snapshot['dashboard']['activity'],[])
        conn = http.client.HTTPConnection(self.host,timeout=3)
        conn.request('GET','/events'); r = conn.getresponse()
        self.assertEqual(r.status,200)
        self.assertEqual(r.getheader('Content-Type'),'text/event-stream; charset=utf-8')
        self.assertTrue(r.readline().startswith(b'data: ')); conn.close()
        self.server.config.update(web_user='test',web_password='secret')
        self.assertEqual(self.req('GET','/api/status')[0],401)
        self.assertEqual(self.req('GET','/events')[0],401)
        auth = 'Basic '+base64.b64encode(b'test:secret').decode()
        self.assertEqual(self.req('GET','/',headers={'Authorization':auth})[0],200)

    def test_jd_proxy_http_websocket_auth_and_origin(self):
        from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
        import socket
        seen = []
        class FixtureJDHandler(BaseHTTPRequestHandler):
            # Loopback JD transport fixture, not a real JDownloader.
            def log_message(self,*args): pass
            def do_GET(self):
                seen.append(dict(self.headers))
                if self.headers.get('Upgrade') == 'websocket':
                    self.send_response(101); self.send_header('Upgrade','websocket'); self.send_header('Connection','Upgrade'); self.end_headers()
                    self.wfile.write(self.rfile.read(4)); self.wfile.flush()
                else:
                    self.send_response(200); self.send_header('Content-Length','2'); self.end_headers(); self.wfile.write(b'JD')
        jd = ThreadingHTTPServer(('127.0.0.1',0),FixtureJDHandler)
        t = threading.Thread(target=jd.serve_forever,daemon=True); t.start()
        try:
            self.server.config['jd_web'] = 'http://127.0.0.1:'+str(jd.server_port)
            status, _, text = self.req('GET','/jd/',headers={'Cookie':'mw_csrf='+self.token(),'Authorization':'Basic do-not-forward'})
            self.assertEqual((status,text),(200,'JD'))
            self.assertNotIn('Authorization',seen[-1]); self.assertNotIn('mw_csrf',seen[-1].get('Cookie',''))
            self.assertEqual(self.req('GET','/jd/ws',headers={'Connection':'Upgrade','Upgrade':'websocket','Origin':'http://evil'})[0],403)
            with socket.create_connection(('127.0.0.1',self.server.server_port),timeout=3) as sock:
                sock.sendall(('GET /jd/ws HTTP/1.1\r\nHost: '+self.host+'\r\nConnection: Upgrade\r\nUpgrade: websocket\r\nOrigin: http://'+self.host+'\r\n\r\n').encode())
                data = b''
                while b'\r\n\r\n' not in data: data += sock.recv(1)
                self.assertIn(b'101',data)
                sock.sendall(b'ping'); self.assertEqual(sock.recv(4),b'ping')
        finally:
            jd.shutdown(); jd.server_close(); t.join(2)

    def test_jd_websocket_survives_idle_beyond_http_deadlines(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        import socket
        import time
        class IdleJD(BaseHTTPRequestHandler):
            def log_message(self, *args): pass
            def do_GET(self):
                self.send_response(101)
                self.send_header('Upgrade', 'websocket')
                self.send_header('Connection', 'Upgrade')
                self.end_headers()
                self.wfile.flush()
                data = self.rfile.read(4)
                if data:
                    self.wfile.write(data)
                    self.wfile.flush()
                    self.rfile.read(1)  # Keep the upstream idle until relay shutdown.
        jd = ThreadingHTTPServer(('127.0.0.1', 0), IdleJD)
        jd.daemon_threads = True
        thread = threading.Thread(target=jd.serve_forever, daemon=True)
        thread.start()
        try:
            self.server.config['jd_web'] = 'http://127.0.0.1:' + str(jd.server_port)
            with socket.create_connection(('127.0.0.1', self.server.server_port), timeout=3) as sock:
                sock.sendall(('GET /jd/ws HTTP/1.1\r\nHost: ' + self.host +
                              '\r\nConnection: Upgrade\r\nUpgrade: websocket\r\nOrigin: http://' +
                              self.host + '\r\n\r\n').encode())
                header = b''
                while b'\r\n\r\n' not in header:
                    chunk = sock.recv(1)
                    self.assertTrue(chunk, 'proxy closed before upgrade')
                    header += chunk
                self.assertIn(b'101', header)
                # Exceed both the 5s upstream and 10s client HTTP timeouts.
                time.sleep(10.2)
                sock.sendall(b'ping')
                self.assertEqual(sock.recv(4), b'ping')
                self.stop.set()
                sock.settimeout(3)
                self.assertEqual(sock.recv(1), b'', 'shutdown must close an idle relay')
        finally:
            jd.shutdown(); jd.server_close(); thread.join(2)

    def test_ui_live_script_and_bounded_server(self):
        _, _, body = self.req('GET','/')
        self.assertIn('EventSource',body)
        self.assertTrue(hasattr(self.server,'request_limit'))
        self.app.series = [dict(id=1,provider_id='aw',title='Title',languages='["de", "de-sub"]')]
        _, _, body = self.req('GET','/series/1')
        self.assertIn('value="de,de-sub"',body)
        self.assertEqual(self.req('GET','/series/999')[0],404)
        self.assertEqual(self.req('GET','/?provider=evil')[0],400)

    def test_partial_body_is_rejected_without_action_and_add_validates_positions(self):
        import socket
        token = self.token()
        body = urllib.parse.urlencode({'csrf':token,'provider':'aw','value':'short'})
        with socket.create_connection(('127.0.0.1',self.server.server_port),timeout=3) as sock:
            request = ('POST /add HTTP/1.1\r\nHost: '+self.host+'\r\nOrigin: http://'+self.host+'\r\nCookie: mw_csrf='+token+'\r\nContent-Length: '+str(len(body)+20)+'\r\n\r\n'+body)
            sock.sendall(request.encode()); sock.shutdown(socket.SHUT_WR)
            response = sock.recv(4096)
            self.assertIn(b'400',response)
        self.assertEqual(self.app.calls,[])
        self.assertEqual(self.post('/add',{'provider':'aw','value':'test','start_season':'-1'})[0],400)
        self.assertEqual(self.app.calls,[])

    def test_slow_source_action_does_not_block_overview_or_other_provider(self):
        entered, release = threading.Event(),threading.Event()
        original = self.app.add_series
        def slow(provider,value,**kwargs):
            entered.set(); release.wait(3)
            return original(provider,value,**kwargs)
        self.app.add_series = slow
        result = []
        t = threading.Thread(target=lambda: result.append(self.post('/add',{'provider':'aw','value':'slow'})))
        t.start()
        try:
            self.assertTrue(entered.wait(2))
            self.assertEqual(self.req('GET','/?provider=bs')[0],200)
        finally:
            release.set(); t.join(3)
        self.assertEqual(result[0][0],303)
        self.app.add_series = lambda *a,**k: (_ for _ in ()).throw(RuntimeError('PASSWORD-SECRET'))
        status, _, text = self.post('/add',{'provider':'bs','value':'bad'})
        self.assertEqual(status,503); self.assertNotIn('PASSWORD-SECRET',text)
        self.assertEqual(self.req('HEAD','/')[0],405)

if __name__ == '__main__': unittest.main()
