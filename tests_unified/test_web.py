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
    def add_series(self, provider, value, **kw):
        self.calls.append(('add', provider, value, kw))
        self.series.append(dict(id=len(self.series)+1, provider_id=provider, title=value, **kw))
        return len(self.series)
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
    def test_both_provider_add_flow_and_escaped_filtered_overview(self):
        for provider in ('aw','bs'):
            self.assertEqual(self.post('/add', {'provider':provider,'value':'<script>'+provider,'languages':'de,en-sub'})[0],303)
        status, _, text = self.req('GET','/?provider=bs')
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
        self.assertEqual(json.loads(text),{'series':[],'jobs':[]})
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
