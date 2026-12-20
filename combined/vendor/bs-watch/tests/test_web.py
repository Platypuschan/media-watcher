"""Offline-Tests für die Weboberfläche und die Funktionen dahinter (hinzufügen, neu laden, entfernen).

JDownloader wird durch ein kleines jdctl-Ersatzskript simuliert, bs.to durch ein ersetztes fetch().
Aufruf: python3 -m unittest discover -s tests
"""
import base64
import http.client
import importlib.util
import json
import os
import tempfile
import threading
import time
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import bs_fixtures as fx  # noqa: E402

TMP = tempfile.mkdtemp()
CONF = os.path.join(TMP, "bs-watch.json")
JD_LINKS = os.path.join(TMP, "jd-links.json")
JD_LOG = os.path.join(TMP, "jd-calls.log")
JDCTL = os.path.join(TMP, "jdctl")
with open(JDCTL, "w") as f:
    f.write(f"""#!/bin/sh
echo "$*" >> {JD_LOG}
case "$*" in
  "dl -s all --json") cat {JD_LINKS} ;;
esac
""")
os.chmod(JDCTL, 0o755)
with open(CONF, "w") as f:
    json.dump({"db": os.path.join(TMP, "web.db"), "jdctl": JDCTL, "request_delay": 0}, f)

_old_conf = os.environ.get("BS_WATCH_CONFIG")
os.environ["BS_WATCH_CONFIG"] = CONF
spec = importlib.util.spec_from_file_location("bs_web", os.path.join(HERE, "..", "bs-watch-web.py"))
web = importlib.util.module_from_spec(spec)
spec.loader.exec_module(web)
if _old_conf is not None:                    # andere Testmodule setzen die Variable selbst
    os.environ["BS_WATCH_CONFIG"] = _old_conf
bw = web.bw

SEASONS = [0, 1]
SERIES = fx.season_page("Web-Test", "Web Test", 1, SEASONS, ["de", "des", "jps"], [
    (1, "Eins", {"de": ["VOE"]}), (2, "Zwei", {}), (3, "Drei <b>", {})])
PAGES = {
    "/serie/Web-Test": SERIES,
    "/serie/Web-Test/1": SERIES,
    "/serie/Web-Test/1/des": fx.season_page("Web-Test", "Web Test", 1, SEASONS, ["des", "de", "jps"], [
        (1, "One", {}), (2, "Zwei", {"des": ["VOE"]}), (3, "Three", {})]),
    "/serie/Web-Test/1/jps": fx.season_page("Web-Test", "Web Test", 1, SEASONS, ["jps", "de", "des"], [
        (3, "Drei <b>", {"jps": ["VOE"]})]),
    "/serie/Web-Test/0": fx.season_page("Web-Test", "Web Test", 0, SEASONS, ["de"], [
        (1, "Das Special", {"de": ["VOE"]})]),
}


def fake_fetch(path):
    if path in PAGES:
        return PAGES[path]
    raise bw.FetchError(f"{path}: nicht gefunden")


def jd_set(links):
    with open(JD_LINKS, "w") as f:
        json.dump(links, f)


def jd_calls():
    open(JD_LOG, "a").close()
    try:
        with open(JD_LOG) as f:
            return f.read().splitlines()
    finally:
        open(JD_LOG, "w").close()


def fresh_db():
    for suffix in ("", "-journal"):
        if os.path.exists(bw.CFG["db"] + suffix):
            os.remove(bw.CFG["db"] + suffix)
    return bw.db_open()


class CoreTest(unittest.TestCase):
    def setUp(self):
        self._fetch, bw.fetch = bw.fetch, fake_fetch
        jd_set([])
        jd_calls()

    def tearDown(self):
        bw.fetch = self._fetch

    def test_add_with_backlog_plans_everything(self):
        db = fresh_db()
        s, n_eps, todo, n_seasons = bw.add_series(db, "https://bs.to/serie/Web-Test", ["de", "de-sub"], True, backlog=True)
        self.assertEqual((s["title"], n_eps, todo, n_seasons), ("Web Test", 4, 4, 1))
        self.assertEqual(bw.plan_jobs(db), 3)      # Folge 3 nur EN-Sub (nicht gewünscht, nicht gelesen) → kein Job
        with self.assertRaises(ValueError):
            bw.add_series(db, "Web-Test", backlog=True)
        db.close()

    def test_add_failure_leaves_nothing_behind(self):
        db = fresh_db()
        bw.fetch = lambda p: SERIES if p == "/serie/Web-Test" else (_ for _ in ()).throw(bw.FetchError("x"))
        with self.assertRaises(bw.FetchError):
            bw.add_series(db, "Web-Test", backlog=True)
        self.assertEqual(db.execute("SELECT COUNT(*) FROM series").fetchone()[0], 0)
        self.assertEqual(db.execute("SELECT COUNT(*) FROM episodes").fetchone()[0], 0)
        db.close()

    def test_reset_removes_links_and_replans(self):
        db = fresh_db()
        bw.add_series(db, "Web-Test")               # ohne Backlog: alles „bekannt“
        self.assertEqual(bw.plan_jobs(db), 0)
        e1 = db.execute("SELECT id FROM episodes WHERE episode = 1 AND season = 1").fetchone()["id"]
        j = bw.reset_episode(db, e1)                # ignorierte Episode → wird geladen
        self.assertEqual((j["status"], j["lang"]), ("new", "de"))
        self.assertEqual(jd_calls(), [])

        db.execute("UPDATE jobs SET status = 'queued', link_uuids = '[11, 12]', attempts = 2 WHERE id = ?", (j["id"],))
        db.commit()
        jd_set([{"uuid": 11, "state": "running"}, {"uuid": 99, "state": "waiting"}])
        j2 = bw.reset_episode(db, e1)
        self.assertEqual((j2["status"], j2["attempts"], j2["link_uuids"]), ("new", 0, None))
        self.assertEqual(jd_calls(), ["dl -s all --json", "dl rm 11"])   # nur noch vorhandene Links

        e3 = db.execute("SELECT id FROM episodes WHERE episode = 3 AND season = 1").fetchone()["id"]
        self.assertIsNone(bw.reset_episode(db, e3))   # nur EN-Sub
        db.execute("UPDATE series SET active = 0")
        db.commit()
        with self.assertRaises(ValueError):
            bw.reset_episode(db, e1)                  # pausierte Serie
        with self.assertRaises(ValueError):
            bw.reset_episode(db, 12345)
        db.close()

    def test_reset_refuses_when_jd_down_and_download_running(self):
        db = fresh_db()
        bw.add_series(db, "Web-Test", backlog=True)
        bw.plan_jobs(db)
        j = db.execute("SELECT * FROM jobs LIMIT 1").fetchone()
        db.execute("UPDATE jobs SET status = 'queued', link_uuids = '[5]' WHERE id = ?", (j["id"],))
        db.commit()
        os.remove(JD_LINKS)                          # cat schlägt fehl → kein JSON
        try:
            with self.assertRaises(ValueError):
                bw.reset_episode(db, j["episode_id"])
            self.assertEqual(db.execute("SELECT status FROM jobs WHERE id = ?", (j["id"],)).fetchone()[0], "queued")
        finally:
            jd_set([])
        db.close()

    def test_parse_code(self):
        self.assertEqual(bw.parse_code("S01E03"), (1, 3))
        self.assertEqual(bw.parse_code("s00e04"), (0, 4))
        with self.assertRaises(Exception):
            bw.parse_code("Film 04")


class WebTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._fetch, bw.fetch = bw.fetch, fake_fetch
        jd_set([])
        fresh_db().close()
        web.WORKER.start()
        cls.srv = web.ThreadingHTTPServer(("127.0.0.1", 0), web.Handler)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.port = cls.srv.server_address[1]

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()
        bw.fetch = cls._fetch

    def req(self, method, path, body=None, headers=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        h = {"Host": f"127.0.0.1:{self.port}"}
        if body is not None:
            h.update({"Content-Type": "application/x-www-form-urlencoded",
                      "Origin": f"http://127.0.0.1:{self.port}"})
        h.update(headers or {})
        c.request(method, path, body=body, headers=h)
        r = c.getresponse()
        try:
            return r.status, r.getheader("Location"), r.read().decode()
        finally:
            c.close()

    def wait_worker(self):
        for _ in range(100):
            if not web.WORKER.pending():
                return
            time.sleep(0.05)
        self.fail("Aktion nicht abgearbeitet")

    def test_flow(self):
        st, _, body = self.req("GET", "/")
        self.assertEqual(st, 200)
        self.assertIn("Alles aktuell", body)
        self.assertIn("+ Serie hinzufügen", body)

        st, loc, _ = self.req("POST", "/add", "url=https%3A%2F%2Fbs.to%2Fserie%2FWeb-Test&lang=de&lang=de-sub&specials=1")
        self.assertEqual((st, loc), (303, "/"))
        self.wait_worker()
        st, _, body = self.req("GET", "/")
        self.assertIn("Noch nicht geladen", body)
        self.assertIn('href="/series/Web-Test"', body)          # Seitenleiste + Tabelle
        self.assertIn("S01E01", body)
        self.assertIn("S00E01", body)
        self.assertNotIn("Alles aktuell", body)
        self.assertIn("Web Test: 4 Episode(n)", body)          # Meldung der Aktion

        st, _, body = self.req("POST", "/add", "url=Web-Test&lang=de")
        self.assertEqual(st, 400)
        self.assertIn("bereits beobachtet", body)
        st, _, body = self.req("POST", "/add", "url=..%2Fetc&lang=de")
        self.assertEqual(st, 400)

        st, _, body = self.req("GET", "/series/Web-Test")
        self.assertEqual(st, 200)
        self.assertIn("Staffel 1", body)
        self.assertIn("Specials", body)
        self.assertIn("keine gewünschte Sprache", body)
        self.assertIn("Drei &lt;b&gt;", body)                   # Titel escaped
        self.assertNotIn("Drei <b>", body)

        # erledigt markieren, dann über die Weboberfläche neu laden
        db = bw.db_open()
        e1 = db.execute("SELECT id FROM episodes WHERE season = 1 AND episode = 1").fetchone()["id"]
        db.execute("UPDATE jobs SET status = 'done' WHERE episode_id = ?", (e1,))
        db.commit()
        st, _, body = self.req("GET", "/series/Web-Test")
        self.assertIn("geladen", body)
        st, loc, _ = self.req("POST", f"/episode/{e1}/reset", "",
                              {"Referer": f"http://127.0.0.1:{self.port}/series/Web-Test"})
        self.assertEqual((st, loc), (303, "/series/Web-Test"))
        self.wait_worker()
        st, loc, _ = self.req("POST", f"/episode/{e1}/reset", "", {"Referer": "http://x//evil.example/"})
        self.assertEqual((st, loc), (303, "/series/Web-Test"))       # keine Umleitung nach außen
        self.wait_worker()
        self.assertEqual(db.execute("SELECT status FROM jobs WHERE episode_id = ?", (e1,)).fetchone()[0], "new")

        # fremde Seite darf nichts auslösen
        st, _, _ = self.req("POST", "/series/Web-Test/remove", "", {"Origin": "http://evil.example"})
        self.assertEqual(st, 403)
        self.assertEqual(db.execute("SELECT COUNT(*) FROM series").fetchone()[0], 1)

        st, loc, _ = self.req("POST", "/series/Web-Test/remove", "")
        self.assertEqual((st, loc), (303, "/"))
        self.wait_worker()
        self.assertEqual(db.execute("SELECT COUNT(*) FROM series").fetchone()[0], 0)
        db.close()
        self.assertEqual(self.req("GET", "/series/Web-Test")[0], 404)
        self.assertEqual(self.req("GET", "/series/../x")[0], 404)

    def test_handle(self):
        st, _, body = self.req("POST", "/add", "url=Web-Test&lang=de&handle=..%2Fx")
        self.assertEqual(st, 400)
        self.assertIn("ungültiges Kürzel", body)
        st, _, _ = self.req("POST", "/add", "url=Web-Test&lang=de&lang=de-sub&handle=WT")
        self.assertEqual(st, 303)
        self.wait_worker()
        db = bw.db_open()
        try:
            self.assertEqual(db.execute("SELECT handle FROM series WHERE slug = 'Web-Test'").fetchone()[0], "WT")
            self.assertIn('name="handle" value="WT"', self.req("GET", "/series/Web-Test")[2])
            self.req("POST", "/series/Web-Test/handle", "handle=WebT")
            self.wait_worker()
            self.assertEqual(db.execute("SELECT handle FROM series WHERE slug = 'Web-Test'").fetchone()[0], "WebT")
            self.req("POST", "/series/Web-Test/handle", "handle=a+b")                 # ungültig → ignoriert
            self.wait_worker()
            self.assertEqual(db.execute("SELECT handle FROM series WHERE slug = 'Web-Test'").fetchone()[0], "WebT")
            # verschobene Datei und Fehler beim Verschieben werden angezeigt
            db.execute("UPDATE jobs SET status = 'done', media_file = '/media/Web Test/Season 01/WebT-S01E01-Eins.GerDub.mp4' "
                       "WHERE episode_id = (SELECT id FROM episodes WHERE season = 1 AND episode = 1)")
            db.execute("UPDATE jobs SET status = 'done', move_error = 'Verschieben fehlgeschlagen: kaputt' "
                       "WHERE episode_id = (SELECT id FROM episodes WHERE season = 1 AND episode = 2)")
            db.commit()
            body = self.req("GET", "/series/Web-Test")[2]
            self.assertIn("WebT-S01E01-Eins.GerDub.mp4", body)
            self.assertIn("Verschieben fehlgeschlagen: kaputt", body)
            self.assertIn("Verschieben in den Medienordner fehlgeschlagen", self.req("GET", "/")[2])
            # fertig, aber noch nicht verschoben (Jellyfin liest ein)
            bw.CFG["media_dir"] = "/media"
            try:
                db.execute("UPDATE jobs SET move_error = NULL, file = '/output/x.mp4' "
                           "WHERE episode_id = (SELECT id FROM episodes WHERE season = 1 AND episode = 2)")
                db.commit()
                bw.meta_set(db, "media_wait", "Bibliotheksscan läuft (42 %)")
                self.assertIn("1 fertige Folge(n) warten auf den Medienordner: Bibliotheksscan läuft (42 %)",
                              self.req("GET", "/")[2])
                self.assertIn("wartet auf den Medienordner", self.req("GET", "/series/Web-Test")[2])
            finally:
                bw.CFG["media_dir"] = None
        finally:
            db.close()
        self.req("POST", "/series/Web-Test/remove", "")
        self.wait_worker()

    def test_embeddable(self):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            c.request("GET", "/")
            r = c.getresponse()
            r.read()
            self.assertEqual(r.status, 200)
            self.assertIsNone(r.getheader("X-Frame-Options"))     # als iframe einbettbar (z. B. Organizr)
            self.assertNotIn("frame-ancestors", r.getheader("Content-Security-Policy") or "")
        finally:
            c.close()

    def events(self, path):
        """offener /events-Strom; liefert (Verbindung, nächstes Ereignis als Funktion)"""
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.request("GET", "/events?path=" + path)
        r = c.getresponse()
        self.assertEqual((r.status, r.getheader("Content-Type")), (200, "text/event-stream; charset=utf-8"))

        deadline = time.time() + 15

        def next_event():
            while time.time() < deadline:
                line = r.fp.readline().decode()
                if line.startswith("data: "):
                    r.fp.readline()
                    return json.loads(line[6:])
                if not line:
                    raise EOFError
            self.fail("kein Ereignis innerhalb von 15 s")
        return c, next_event

    def test_live(self):
        saved, web.LIVE_INTERVAL = web.LIVE_INTERVAL, 0.1
        try:
            body = self.req("GET", "/")[2]
            self.assertIn('new EventSource("/events?path="', body)
            self.assertIn('<noscript><meta http-equiv="refresh"', body)
            self.assertNotIn("EventSource", self.req("GET", "/add")[2])
            self.assertEqual(self.req("GET", "/events?path=/add")[0], 404)

            c, next_event = self.events("/")
            try:
                first = next_event()
                self.assertIn("Alles aktuell", first["main"])
                self.assertIn("+ Serie hinzufügen", first["nav"])
                self.req("POST", "/add", "url=Web-Test&lang=de")          # Änderung → neues Ereignis
                self.wait_worker()
                for _ in range(50):
                    ev = next_event()
                    if "Web-Test" in ev["nav"]:
                        break
                else:
                    self.fail("Änderung nicht gesendet")
            finally:
                c.close()

            c, next_event = self.events("/series/Web-Test")
            try:
                self.assertIn("Staffel 1", next_event()["main"])
                self.req("POST", "/series/Web-Test/remove", "")
                self.wait_worker()
                for _ in range(50):
                    if next_event().get("gone"):
                        break
                else:
                    self.fail("entfernte Serie nicht gemeldet")
            finally:
                c.close()
        finally:
            web.LIVE_INTERVAL = saved

    def test_basic_auth(self):
        os.environ.update(BS_WEB_USER="u", BS_WEB_PASSWORD="p")
        try:
            self.assertEqual(self.req("GET", "/")[0], 401)
            bad = base64.b64encode(b"u:x").decode()
            self.assertEqual(self.req("GET", "/", headers={"Authorization": f"Basic {bad}"})[0], 401)
            good = base64.b64encode(b"u:p").decode()
            self.assertEqual(self.req("GET", "/", headers={"Authorization": f"Basic {good}"})[0], 200)
        finally:
            del os.environ["BS_WEB_USER"], os.environ["BS_WEB_PASSWORD"]



class _Backend(web.BaseHTTPRequestHandler):
    """Ersatz für die JDownloader-Oberfläche: gibt Pfad und Kopfzeilen zurück, WebSocket = Echo."""
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.headers.get("Upgrade") == "websocket":
            self.send_response(101)
            self.send_header("Upgrade", "websocket")
            self.send_header("Connection", "Upgrade")
            self.end_headers()
            self.wfile.write(b"RFB 003.008\n")
            while True:
                d = self.rfile.read1(1024)
                if not d:
                    break
                self.wfile.write(d.upper())
            self.close_connection = True
            return
        body = json.dumps({"path": self.path, "headers": dict(self.headers)}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = json.dumps({"body": self.rfile.read(n).decode()}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class ProxyTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.backend = web.ThreadingHTTPServer(("127.0.0.1", 0), _Backend)
        threading.Thread(target=cls.backend.serve_forever, daemon=True).start()
        cls._jd, web.JD_WEB = web.JD_WEB, f"http://127.0.0.1:{cls.backend.server_address[1]}"
        cls.srv = web.ThreadingHTTPServer(("127.0.0.1", 0), web.Handler)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.port = cls.srv.server_address[1]

    @classmethod
    def tearDownClass(cls):
        for s in (cls.srv, cls.backend):
            s.shutdown()
            s.server_close()
        web.JD_WEB = cls._jd

    req = WebTest.req

    def test_http(self):
        st, loc, _ = self.req("GET", "/jd")
        self.assertEqual((st, loc), (303, "/jd/"))
        st, _, body = self.req("GET", "/jd/app/ui.js?v=1", headers={"Authorization": "Basic eDp5"})
        self.assertEqual(st, 200)
        d = json.loads(body)
        self.assertEqual(d["path"], "/app/ui.js?v=1")
        self.assertEqual(d["headers"]["Host"], web.JD_WEB.split("//")[1])
        self.assertNotIn("Authorization", d["headers"])         # Zugangsdaten nicht weiterreichen
        st, _, body = self.req("POST", "/jd/login", "user=a&pw=b")
        self.assertEqual((st, json.loads(body)), (200, {"body": "user=a&pw=b"}))
        st, _, _ = self.req("POST", "/jd/login", "x", {"Origin": "http://evil.example"})
        self.assertEqual(st, 403)
        self.assertEqual(self.req("GET", "/jdx")[0], 404)          # nur /jd und /jd/…
        self.assertIn("JDownloader-Oberfläche", self.req("GET", "/")[2])   # Link in der Seitenleiste

    def test_websocket(self):
        import socket
        s = socket.create_connection(("127.0.0.1", self.port), timeout=5)
        s.sendall(f"GET /jd/websockify HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\nUpgrade: websocket\r\n"
                  f"Connection: Upgrade\r\nOrigin: http://127.0.0.1:{self.port}\r\n\r\n".encode())
        buf = b""
        while b"RFB 003.008\n" not in buf:
            buf += s.recv(1024)
        self.assertTrue(buf.startswith(b"HTTP/1.1 101"), buf)
        s.sendall(b"hallo")
        got = b""
        while len(got) < 5:
            got += s.recv(1024)
        self.assertEqual(got, b"HALLO")                            # beide Richtungen
        s.close()

        s = socket.create_connection(("127.0.0.1", self.port), timeout=5)
        s.sendall(f"GET /jd/websockify HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\nUpgrade: websocket\r\n"
                  f"Connection: Upgrade\r\nOrigin: http://evil.example\r\n\r\n".encode())
        self.assertIn(b" 403 ", s.recv(100))                       # fremde Seite
        s.close()

    def test_backend_down_and_auth(self):
        jd, web.JD_WEB = web.JD_WEB, "http://127.0.0.1:9"
        try:
            st, _, body = self.req("GET", "/jd/")
            self.assertEqual(st, 502)
            self.assertIn("nicht erreichbar", body)
        finally:
            web.JD_WEB = jd
        os.environ.update(BS_WEB_USER="u", BS_WEB_PASSWORD="p")
        try:
            self.assertEqual(self.req("GET", "/jd/")[0], 401)
        finally:
            del os.environ["BS_WEB_USER"], os.environ["BS_WEB_PASSWORD"]


if __name__ == "__main__":
    unittest.main()
