import json
import tempfile
from pathlib import Path
import threading
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer


class JDControllerTest(unittest.TestCase):
    def serve(self,handler):
        server=ThreadingHTTPServer(('127.0.0.1',0),handler)
        threading.Thread(target=server.serve_forever,daemon=True).start()
        self.addCleanup(server.server_close);self.addCleanup(server.shutdown)
        return f'http://127.0.0.1:{server.server_port}'

    def test_controller_state_and_grabber_aware_removal(self):
        from media_watcher.jd import JDClient
        calls=[]
        class Handler(BaseHTTPRequestHandler):
            def log_message(self,*a): pass
            def do_GET(self):
                path=urllib.parse.urlsplit(self.path).path.strip('/'); calls.append(path)
                body=json.dumps({'data':{'downloadcontroller/getCurrentState':'pause'}.get(path)}).encode()
                self.send_response(200);self.send_header('Content-Length',str(len(body)));self.end_headers();self.wfile.write(body)
        jd=JDClient(self.serve(Handler))
        self.assertEqual(jd.controller_state(),'PAUSE')
        jd.remove_links([{'uuid':1,'_grabber':True},{'uuid':2,'_grabber':False}])
        self.assertEqual(calls,['downloadcontroller/getCurrentState','linkgrabberv2/removeLinks','downloadsV2/removeLinks'])

    def test_connection_refused_on_first_add_request_is_definitively_not_sent(self):
        import socket
        from media_watcher.jd import JDClient,NotSent,ApiError
        with socket.socket() as s: s.bind(('127.0.0.1',0)); port=s.getsockname()[1]
        jd=JDClient(f'http://127.0.0.1:{port}',timeout=1)
        with self.assertRaises(NotSent): jd.add(['http://x'],'p','tok')
        with self.assertRaises(ApiError) as caught: jd.snapshot()
        self.assertNotIsInstance(caught.exception,NotSent)

    def test_redirect_after_applied_add_is_not_classified_as_not_sent(self):
        import socket
        from media_watcher.jd import JDClient, NotSent, ApiError
        applied = []
        with socket.socket() as refused:
            refused.bind(('127.0.0.1', 0))
            port = refused.getsockname()[1]
            class Handler(BaseHTTPRequestHandler):
                def log_message(self, *args): pass
                def do_GET(self):
                    applied.append(self.path)
                    self.send_response(302)
                    self.send_header('Location', f'http://127.0.0.1:{port}/after-applied')
                    self.send_header('Content-Length', '0')
                    self.end_headers()
            jd = JDClient(self.serve(Handler), timeout=1)
            with self.assertRaises(ApiError) as caught:
                jd.add(['http://host/video'], 'p', 'tok')
            self.assertNotIsInstance(caught.exception, NotSent)
            self.assertEqual(len(applied), 1)

    def test_failure_after_first_add_request_is_not_not_sent(self):
        from media_watcher.jd import JDClient,NotSent,ApiError
        class Handler(BaseHTTPRequestHandler):
            def log_message(self,*a): pass
            def do_GET(self):
                self.send_response(200);self.send_header('Content-Length','4');self.end_headers();self.wfile.write(b'null')
        jd=JDClient(self.serve(Handler),timeout=1,collect_timeout=0.2,poll_interval=0.01)
        with self.assertRaises(ApiError) as caught: jd.add(['http://x'],'p','tok')
        self.assertNotIsInstance(caught.exception,NotSent)


class JDHTTPTest(unittest.TestCase):
    def test_native_add_and_restart_token_reconciliation(self):
        from media_watcher.jd import JDClient
        state={'lg':[],'dl':[],'calls':[]}
        class Handler(BaseHTTPRequestHandler):
            def log_message(self,*a): pass
            def do_GET(self):
                parsed=urllib.parse.urlsplit(self.path)
                params=[json.loads(urllib.parse.unquote(v)) for v in parsed.query.split('&')] if parsed.query else []
                path=parsed.path.strip('/'); state['calls'].append((path,params))
                result=None
                if path=='linkgrabberv2/addLinks':
                    opts=params[0]; state['lg']=[dict(uuid=8,packageUUID=4,name='video.srt',url='http://host/subtitle',host='host',enabled=True,comment=opts['comment']),dict(uuid=9,packageUUID=4,name='other.mkv',url='http://other/video',host='other',enabled=True,comment=opts['comment']),dict(uuid=7,packageUUID=4,name='video.mkv',url='http://host/video',host='host',enabled=True,comment=opts['comment'])]
                    state['package']=opts['packageName']
                elif path.endswith('queryPackages'):
                    result=[{'uuid':4,'name':state.get('package',''),'saveTo':state.get('folder','/downloads')}] if state['lg'] or state['dl'] else []
                elif path=='downloadsV2/queryLinks': result=state['dl']
                elif path=='linkgrabberv2/queryLinks': result=state['lg']
                elif path=='linkgrabberv2/isCollecting': result=False
                elif path=='linkgrabberv2/moveToDownloadlist': state['dl']=state['lg'];state['lg']=[]
                elif path.endswith('/setEnabled'):
                    for l in state['dl']+state['lg']:
                        if l['uuid'] in params[1]: l['enabled']=params[0]
                elif path=='downloadsV2/removeLinks': state['dl']=[l for l in state['dl'] if l['uuid'] not in params[0]]
                body=json.dumps({'data':result}).encode()
                self.send_response(200);self.send_header('Content-Length',str(len(body)));self.end_headers();self.wfile.write(body)
        server=ThreadingHTTPServer(('127.0.0.1',0),Handler)
        thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        self.addCleanup(server.server_close);self.addCleanup(server.shutdown)
        jd=JDClient(f'http://127.0.0.1:{server.server_port}',poll_interval=0.01,collect_timeout=1,host_order=['host'])
        links=jd.add(['http://host/video'],'Package [mw-token]','mw-token')
        self.assertEqual(links[0]['uuid'],7)
        self.assertEqual(jd.snapshot()[0]['package'],'Package [mw-token]')
        self.assertEqual(jd.snapshot()[0]['saveTo'],'/downloads')
        jd.set_enabled([7],False);self.assertFalse(next(l for l in jd.snapshot() if l['uuid']==7)['enabled'])
        jd.remove([7,8,9]);self.assertEqual(jd.snapshot(),[])
        self.assertEqual(sum(p=='linkgrabberv2/addLinks' for p,_ in state['calls']),1)
        # Full Application -> HTTP -> SQLite -> filesystem tracer bullet.
        from media_watcher import config
        from media_watcher.services import Application
        from tests_unified import test_core_services as fixtures
        with tempfile.TemporaryDirectory() as tmp:
            cfg=config.load({'MW_CONFIG':str(Path(tmp)/'absent'),'MW_DB':str(Path(tmp)/'shared.db')})
            app=Application(cfg,providers={'aw':fixtures.Provider('aw')},jd=jd,clock=lambda:1000)
            app.add_series('aw','show',start_season=1,start_episode=2)
            state['folder']=tmp
            app.tick()
            self.assertEqual(app.list_jobs()[0]['status'],'queued')
            with app.connection() as c:
                self.assertEqual(json.loads(c.execute('SELECT extra FROM download_links WHERE uuid=8').fetchone()[0])['auxiliary'],True)
            Path(tmp,'video.mkv').write_bytes(b'real video bytes')
            next(l for l in state['dl'] if l['uuid']==7)['finished']=True
            app.tick()
            app.update_settings('aw',{'media_dir':str(Path(tmp)/'media')})
            app.media_tick()
            moved=app.list_jobs()[0]['media_file']
            self.assertEqual(Path(moved).read_bytes(),b'real video bytes')
            self.assertFalse(Path(tmp,'video.mkv').exists())
