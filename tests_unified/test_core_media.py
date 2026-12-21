import json
import tempfile
import threading
import unittest
from contextlib import closing
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from pathlib import Path
from media_watcher import config,db
from media_watcher.services import Application
from tests_unified import test_core_services as fixtures


class MediaHTTPTest(unittest.TestCase):
    def test_jellyfin_busy_then_failed_notify_survives_restart(self):
        state={'busy':True,'fail':True,'posts':[]}
        class Handler(BaseHTTPRequestHandler):
            def log_message(self,format,*args): pass
            def do_GET(self):
                if self.path.startswith('/ScheduledTasks'):
                    body=[{'Key':'RefreshLibrary','State':'Running' if state['busy'] else 'Idle'}]
                elif self.path=='/Library/VirtualFolders': body=[{'ItemId':'lib','Locations':['/jf'],'RefreshStatus':'Idle'}]
                else: body={'Items':[{'Path':'/jf/Example Show'}]}
                raw=json.dumps(body).encode(); self.send_response(200);self.send_header('Content-Length',str(len(raw)));self.end_headers();self.wfile.write(raw)
            def do_POST(self):
                body=json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                state['posts'].append((self.path,body,self.headers.get('Authorization')))
                self.send_response(503 if state['fail'] else 204);self.send_header('Content-Length','0');self.end_headers()
        server=ThreadingHTTPServer(('127.0.0.1',0),Handler)
        threading.Thread(target=server.serve_forever,daemon=True).start()
        self.addCleanup(server.server_close);self.addCleanup(server.shutdown)
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp); now=[1000]
            cfg=config.load({'MW_CONFIG':str(root/'absent'),'MW_DB':str(root/'shared.db')})
            app=Application(cfg,providers={'aw':fixtures.Provider('aw')},jd=fixtures.JD(),clock=lambda:now[0])
            app.add_series('aw','show',include_extras=True)
            file=root/'film.mkv';file.write_bytes(b'film')
            with closing(db.connect(app.db_path)) as c,db.transaction(c):
                film=c.execute("SELECT j.id FROM jobs j JOIN episodes e ON j.episode_id=e.id WHERE e.kind='movie'").fetchone()[0]
                c.execute("UPDATE jobs SET status='done',file=?,done_at=1000 WHERE id=?",(str(file),film))
            app.update_settings('aw',{'media_dir':str(root/'library'),'jellyfin_url':f'http://127.0.0.1:{server.server_port}',
                'jellyfin_api_key':'fixture-key','jellyfin_media_dir':'/jf','jellyfin_settle_seconds':0})
            app.media_tick();self.assertTrue(file.exists());self.assertEqual(state['posts'],[])
            state['busy']=False
            app.media_tick()
            self.assertFalse(file.exists())
            with closing(db.connect(app.db_path)) as c:
                self.assertEqual(c.execute('SELECT count(*) FROM jellyfin_pending').fetchone()[0],1)
            # Same persisted DB + imported notification queue, a new process object.
            app=Application(cfg,providers={},jd=fixtures.JD(),clock=lambda:now[0])
            state['fail']=False;now[0]+=1;app.media_tick()
            with closing(db.connect(app.db_path)) as c:
                self.assertEqual(c.execute('SELECT count(*) FROM jellyfin_pending').fetchone()[0],0)
            self.assertEqual(state['posts'][-1][0],'/Library/Media/Updated')
            self.assertTrue(state['posts'][-1][1]['Updates'][0]['Path'].startswith('/jf/Example Show/Season 00/'))
            self.assertEqual(state['posts'][-1][2],'MediaBrowser Token="fixture-key"')
