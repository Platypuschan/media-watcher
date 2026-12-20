"""Offline-Tests: Kürzel, Dateinamen, Verschieben in den Medienordner, Jellyfin-Meldung, DB-Migration.

Aufruf: python3 -m unittest discover -s tests
"""
import errno
import http.server
import importlib.machinery
import importlib.util
import io
import json
import os
import sys
import tempfile
import threading
import unittest
from contextlib import redirect_stdout

HERE = os.path.dirname(os.path.abspath(__file__))


def load(path, name, env=None):
    saved = dict(os.environ)
    os.environ.update(env or {})
    try:
        loader = importlib.machinery.SourceFileLoader(name, path)
        spec = importlib.util.spec_from_loader(name, loader)
        mod = importlib.util.module_from_spec(spec)
        loader.exec_module(mod)
        return mod
    finally:
        os.environ.clear()
        os.environ.update(saved)


TMP = tempfile.mkdtemp()
bw = load(os.path.join(HERE, "..", "bs-watch.py"), "bs_media", {"BS_WATCH_CONFIG": os.devnull})


def read(path):
    with open(path) as f:
        return f.read()


def job(**kw):
    j = dict(series="The Exiled Heavy Knight knows how to game the System", handle=None, slug="tehk", season=1,
             episode=12, ep_title="Malice the Master Swordsman", lang="de")
    j.update(kw)
    return j


class NamingTest(unittest.TestCase):
    def setUp(self):
        self.cfg = dict(bw.CFG)
        bw.CFG["media_dir"] = "/media"

    def tearDown(self):
        bw.CFG.clear()
        bw.CFG.update(self.cfg)

    def test_default_handle(self):
        self.assertEqual(bw.default_handle("The Exiled Heavy Knight knows how to game the System"), "TEHKkhtgtS")
        self.assertEqual(bw.default_handle("Frieren - Nach dem Ende der Reise"), "FNdEdR")
        self.assertEqual(bw.default_handle("Ōkami: Ä 2"), "OA2")
        self.assertEqual(bw.default_handle("「」"), "Serie")

    def test_parse_handle(self):
        self.assertEqual(bw.parse_handle("TEHK_2.x-y"), "TEHK_2.x-y")
        for bad in ("", "a b", "../x", "-x", "x" * 41, "a/b"):
            with self.assertRaises(ValueError, msg=bad):
                bw.parse_handle(bad)

    def test_media_target(self):
        base = "/media/The Exiled Heavy Knight knows how to game the System"
        self.assertEqual(bw.media_target(job(), ".mp4"),
                         f"{base}/Season 01/TEHKkhtgtS-S01E12-Malice the Master Swordsman.GerDub.mp4")
        self.assertEqual(bw.media_target(job(lang="de-sub", handle="TEHK"), ".mkv"),
                         f"{base}/Season 01/TEHK-S01E12-Malice the Master Swordsman.GerSub.mkv")
        # Special = Staffel 0 (Jellyfin: Specials), unerlaubte Zeichen im Titel
        self.assertEqual(bw.media_target(job(season=0, episode=1, ep_title="Teil 1/2: Ende?"), ".mp4"),
                         f"{base}/Season 00/TEHKkhtgtS-S00E01-Teil 1 2 Ende.GerDub.mp4")
        # ohne Episodentitel kein „-.“
        self.assertEqual(os.path.basename(bw.media_target(job(ep_title=None, lang="en-sub"), ".mp4")),
                         "TEHKkhtgtS-S01E12.EngSub.mp4")
        bw.CFG.update(media_path="{handle}/S{season}", media_name="{code} {title}")
        self.assertEqual(bw.media_target(job(ep_title=""), ".mp4"), "/media/TEHKkhtgtS/S1/S01E12.mp4")

    def test_env_override(self):
        m = load(os.path.join(HERE, "..", "bs-watch.py"), "bs_env",
                 {"BS_WATCH_CONFIG": os.devnull, "BS_MEDIA_DIR": "/m", "BS_JELLYFIN_URL": "http://j:8096"})
        self.assertEqual((m.CFG["media_dir"], m.CFG["jellyfin_url"], m.CFG["jellyfin_api_key"]),
                         ("/m", "http://j:8096", None))


class _Jellyfin(http.server.BaseHTTPRequestHandler):
    seen = []
    task_state = "Idle"
    libraries = [{"Name": "Anime", "ItemId": "lib1", "Locations": ["/data/media/Anime"], "RefreshStatus": "Idle"},
                 {"Name": "Serien", "ItemId": "lib2", "Locations": ["/data/media/Serien"], "RefreshStatus": "Idle"}]
    series = []          # Pfade der Serien, die Jellyfin schon kennt

    def log_message(self, *a):
        pass

    def do_GET(self):
        if self.headers.get("Authorization") != 'MediaBrowser Token="k3y"':
            self.send_response(401)
            self.end_headers()
            return
        data = {"/ScheduledTasks?isHidden=false": [
                    {"Key": "RefreshLibrary", "State": _Jellyfin.task_state, "CurrentProgressPercentage": 42.0},
                    {"Key": "CleanCache", "State": "Running"}],
                "/Library/VirtualFolders": _Jellyfin.libraries,
                "/Items?ParentId=lib1&Recursive=true&IncludeItemTypes=Series&Fields=Path":
                    {"Items": [{"Path": p} for p in _Jellyfin.series]}}.get(self.path)
        body = json.dumps(data).encode()
        self.send_response(200 if data is not None else 404)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        _Jellyfin.seen.append((self.path, self.headers.get("Authorization"), json.loads(body)))
        self.send_response(204)
        self.end_headers()


class MediaTest(unittest.TestCase):
    def setUp(self):
        self.cfg = dict(bw.CFG)
        self.dir = tempfile.mkdtemp(dir=TMP)
        self.out, self.media = os.path.join(self.dir, "output"), os.path.join(self.dir, "media")
        bw.CFG.update(db=os.path.join(self.dir, "bw.db"), media_dir=self.media)
        self.db = bw.db_open()
        sid = self.db.execute("INSERT INTO series (slug, title, handle, added_at) VALUES ('tehk', ?, NULL, 0)",
                              (job()["series"],)).lastrowid
        self.eid = self.db.execute("INSERT INTO episodes (series_id, url, season, episode, title, first_seen) "
                                   "VALUES (?, '/serie/tehk/1/12-Malice', 1, 12, ?, 0)",
                                   (sid, job()["ep_title"])).lastrowid
        self.jid = self.db.execute("INSERT INTO jobs (episode_id, lang, status, link_uuids, created_at) "
                                   "VALUES (?, 'de-sub', 'queued', '[7, 8]', 0)", (self.eid,)).lastrowid
        self.db.commit()
        self._links = bw.jd_links

    def tearDown(self):
        bw.jd_links = self._links
        self.db.close()
        bw.CFG.clear()
        bw.CFG.update(self.cfg)

    def finish(self):
        pkg = os.path.join(self.out, "TEHK - S01E12 [DE-Sub]")
        os.makedirs(pkg)
        with open(os.path.join(pkg, "Malice.the.Master.Swordsman.mp4"), "w") as f:
            f.write("video")
        bw.jd_links = lambda timeout=120: {
            7: {"uuid": 7, "state": "failed", "name": "x.mp4", "saveTo": pkg},
            8: {"uuid": 8, "state": "finished", "name": "Malice.the.Master.Swordsman.mp4", "saveTo": pkg}}
        with redirect_stdout(io.StringIO()):
            bw.check(self.db)
        return pkg

    def row(self):
        return self.db.execute("SELECT * FROM jobs WHERE id = ?", (self.jid,)).fetchone()

    def test_check_records_file_and_postprocess_moves(self):
        pkg = self.finish()
        self.assertEqual(self.row()["status"], "done")
        self.assertEqual(self.row()["file"], os.path.join(pkg, "Malice.the.Master.Swordsman.mp4"))
        with redirect_stdout(io.StringIO()):
            bw.postprocess(self.db)
        dst = os.path.join(self.media, job()["series"], "Season 01",
                           "TEHKkhtgtS-S01E12-Malice the Master Swordsman.GerSub.mp4")
        self.assertEqual(self.row()["media_file"], dst)
        self.assertEqual(read(dst), "video")
        self.assertFalse(os.path.exists(pkg), "leerer Paketordner bleibt nicht liegen")
        self.assertTrue(os.path.isdir(self.out), "ohne download_dir-Muster nur der Paketordner")
        self.assertIsNone(self.row()["move_error"])

    def test_empty_parents_removed_below_download_root(self):
        bw.CFG["download_dir"] = self.out + "/{series}/{season_dir}"
        season = os.path.join(self.out, "TEHK", "Staffel 01")
        other = os.path.join(self.out, "Andere", "Staffel 01")
        os.makedirs(other)
        open(os.path.join(other, "x.mp4"), "w").close()
        pkg = os.path.join(season, "Paket")
        os.makedirs(pkg)
        open(os.path.join(pkg, "a.mp4"), "w").close()
        bw.move_file(os.path.join(pkg, "a.mp4"), os.path.join(self.media, "a.mp4"))
        self.assertFalse(os.path.exists(os.path.join(self.out, "TEHK")))
        self.assertTrue(os.path.isdir(self.out), "Download-Wurzel bleibt")
        self.assertTrue(os.path.exists(os.path.join(other, "x.mp4")))
        bw.remove_empty_dirs(os.path.join(self.out, "Andere"))            # nicht leer → bleibt
        self.assertTrue(os.path.isdir(other))

    def test_missing_file_retries_and_logs_once(self):
        pkg = self.finish()
        os.remove(os.path.join(pkg, "Malice.the.Master.Swordsman.mp4"))
        out = io.StringIO()
        with redirect_stdout(out):
            bw.postprocess(self.db)
            bw.postprocess(self.db)
        self.assertIn("Datei nicht gefunden", self.row()["move_error"])
        self.assertIsNone(self.row()["media_file"])
        self.assertEqual(out.getvalue().count("Verschieben fehlgeschlagen"), 1)
        # Datei taucht wieder auf → nächster Lauf verschiebt
        with open(os.path.join(pkg, "Malice.the.Master.Swordsman.mp4"), "w") as f:
            f.write("v2")
        with redirect_stdout(io.StringIO()):
            bw.postprocess(self.db)
        self.assertIsNotNone(self.row()["media_file"])
        self.assertIsNone(self.row()["move_error"])

    def test_cross_device_move(self):
        pkg = self.finish()
        real = os.replace
        calls = []

        def replace(src, dst):
            calls.append((src, dst))
            if len(calls) == 1:
                raise OSError(errno.EXDEV, "Invalid cross-device link")
            return real(src, dst)
        bw.os.replace = replace
        try:
            with redirect_stdout(io.StringIO()):
                bw.postprocess(self.db)
        finally:
            bw.os.replace = real
        self.assertTrue(calls[1][0].endswith(".bs-part"))            # Kopie unter Hilfsnamen, dann umbenennen
        self.assertEqual(read(self.row()["media_file"]), "video")
        self.assertFalse(os.path.exists(pkg))
        self.assertFalse(any(f.endswith(".bs-part") for _, _, fs in os.walk(self.media) for f in fs))

    def test_bad_template_is_move_error(self):
        self.finish()
        bw.CFG["media_name"] = "{handle}-{nope}"
        with redirect_stdout(io.StringIO()):
            bw.postprocess(self.db)
        self.assertIn("media_path/media_name ungültig", self.row()["move_error"])
        bw.CFG.update(jellyfin_url="kaputt", jellyfin_api_key="x")
        with redirect_stdout(io.StringIO()) as out:
            bw.notify_jellyfin(["/media/a.mp4"])
        self.assertIn("nicht benachrichtigt", out.getvalue())

    def test_off_without_media_dir(self):
        self.finish()
        bw.CFG["media_dir"] = None
        bw.postprocess(self.db)
        self.assertIsNone(self.row()["media_file"])

    def jellyfin(self, **cfg):
        srv = http.server.HTTPServer(("127.0.0.1", 0), _Jellyfin)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(lambda: (srv.shutdown(), srv.server_close()))
        bw.CFG.update(jellyfin_url=f"http://127.0.0.1:{srv.server_address[1]}/", jellyfin_api_key="k3y", **cfg)
        _Jellyfin.seen.clear()
        _Jellyfin.task_state = "Idle"
        _Jellyfin.series = []
        for lib in _Jellyfin.libraries:
            lib["RefreshStatus"] = "Idle"
        _Jellyfin.libraries[0]["Locations"] = ["/data/media/Anime"]

    def run_post(self):
        out = io.StringIO()
        with redirect_stdout(out):
            bw.postprocess(self.db)
        return out.getvalue()

    def test_jellyfin_notify_known_series(self):
        self.jellyfin(jellyfin_media_dir="/data/media/Anime")
        _Jellyfin.series = ["/data/media/Anime/" + job()["series"]]
        self.finish()
        self.assertIn("1 neue Datei(en) gemeldet", self.run_post())
        self.assertEqual(len(_Jellyfin.seen), 1)
        path, auth, body = _Jellyfin.seen[0]
        self.assertEqual(path, "/Library/Media/Updated")
        self.assertEqual(auth, 'MediaBrowser Token="k3y"')
        self.assertEqual(body, {"Updates": [{"Path": "/data/media/Anime/" + os.path.relpath(
            self.row()["media_file"], self.media), "UpdateType": "Created"}]})

    def test_jellyfin_new_series_refreshes_only_its_library(self):
        # Jellyfin findet neue Serienordner über /Library/Media/Updated nicht (mit Jellyfin 12.2 geprüft)
        self.jellyfin(jellyfin_media_dir="/data/media/Anime")
        _Jellyfin.series = ["/data/media/Anime/Andere Serie"]
        self.finish()
        self.assertIn("neue Serie The Exiled Heavy Knight knows how to game the System – Bibliothek „Anime“",
                      self.run_post())
        self.assertEqual([x[0] for x in _Jellyfin.seen],
                         ["/Items/lib1/Refresh?Recursive=true&MetadataRefreshMode=Default&ImageRefreshMode=Default"
                          "&ReplaceAllMetadata=false&ReplaceAllImages=false"])

    def test_jellyfin_without_matching_library(self):
        self.jellyfin()                                   # media_dir liegt in keiner Bibliothek
        self.finish()
        out = self.run_post()
        self.assertIn("keine Bibliothek enthält", out)
        self.assertEqual([x[0] for x in _Jellyfin.seen], ["/Library/Media/Updated"])

    def second_job(self):
        """zweite fertige Folge (S01E13) mit Datei im Download-Ordner"""
        e2 = self.db.execute("INSERT INTO episodes (series_id, url, season, episode, title, first_seen) "
                             "SELECT series_id, '/serie/tehk/1/13-Dreizehn', 1, 13, 'Dreizehn', 0 "
                             "FROM episodes WHERE id = ?", (self.eid,)).lastrowid
        os.makedirs(os.path.join(self.out, "p13"))
        f = os.path.join(self.out, "p13", "e13.mp4")
        open(f, "w").close()
        self.db.execute("INSERT INTO jobs (episode_id, lang, status, file, created_at, done_at) "
                        "VALUES (?, 'de-sub', 'done', ?, 0, 9999999999)", (e2, f))
        self.db.commit()

    def third_job(self):
        """dritte fertige Folge (S01E14)"""
        e3 = self.db.execute("INSERT INTO episodes (series_id, url, season, episode, title, first_seen) "
                             "SELECT series_id, '/anime/stream/tehk/staffel-1/episode-14', 1, 14, 'Vierzehn', 0 "
                             "FROM episodes WHERE id = ?", (self.eid,)).lastrowid
        os.makedirs(os.path.join(self.out, "p14"))
        f = os.path.join(self.out, "p14", "e14.mp4")
        open(f, "w").close()
        self.db.execute("INSERT INTO jobs (episode_id, lang, status, file, created_at, done_at) "
                        "VALUES (?, 'de-sub', 'done', ?, 0, 9999999999)", (e3, f))
        self.db.commit()

    def media_files(self):
        return sorted(f for _, _, fs in os.walk(self.media) for f in fs)

    def test_waits_while_jellyfin_scans(self):
        # gleiche Pfade in beiden Containern: media_dir = Bibliotheksordner
        self.jellyfin()
        bw.CFG["media_dir"] = self.media
        _Jellyfin.libraries[0]["Locations"] = [self.media]
        self.finish()
        self.second_job()

        _Jellyfin.task_state = "Running"
        self.assertIn("Bibliotheksscan läuft (42 %)", self.run_post())
        self.assertEqual(self.media_files(), [])
        self.assertEqual(bw.meta_get(self.db, "media_wait"), "Bibliotheksscan läuft (42 %)")
        self.assertEqual(self.run_post(), "", "gleicher Grund wird nicht erneut protokolliert")

        _Jellyfin.task_state = "Idle"
        _Jellyfin.libraries[0]["RefreshStatus"] = "Active"
        self.assertIn("Bibliothek „Anime“ wird eingelesen", self.run_post())
        _Jellyfin.libraries[0]["RefreshStatus"] = "Idle"
        _Jellyfin.libraries[1]["RefreshStatus"] = "Active"       # andere Bibliothek stört nicht

        out = self.run_post()
        self.assertEqual(len(self.media_files()), 2, "alle fertigen Dateien in einem Durchgang")
        self.assertEqual(len(_Jellyfin.seen), 1, "eine Meldung für alle")
        self.assertIn("(2 Datei(en))", out)
        self.assertIsNone(bw.meta_get(self.db, "media_wait"))

        # während der Pause fertig gewordene Folge bleibt im Download-Ordner
        self.third_job()
        self.assertIn("Pause nach der letzten Meldung an Jellyfin", self.run_post())
        self.assertEqual(self.run_post(), "", "Countdown allein wird nicht erneut protokolliert")
        self.assertEqual(len(self.media_files()), 2)
        bw.meta_set(self.db, "jellyfin_notified", 0)
        _Jellyfin.series = [os.path.join(self.media, job()["series"])]     # Serie inzwischen bekannt
        self.assertIn("1 neue Datei(en) gemeldet", self.run_post())
        self.assertEqual(len(self.media_files()), 3)
        self.assertEqual(_Jellyfin.seen[-1][0], "/Library/Media/Updated")
        self.assertIsNone(bw.meta_get(self.db, "media_wait"))
        self.run_post()
        self.assertIsNone(bw.meta_get(self.db, "media_wait"), "nichts mehr zu tun")

    def test_batch_notifies_each_library_once(self):
        self.jellyfin()
        bw.CFG["media_dir"] = self.media
        _Jellyfin.libraries[0]["Locations"] = [self.media]
        _Jellyfin.series = [os.path.join(self.media, job()["series"])]
        self.finish()
        self.second_job()
        self.assertIn("2 neue Datei(en) gemeldet", self.run_post())
        self.assertEqual(len(_Jellyfin.seen), 1)
        self.assertEqual(len(_Jellyfin.seen[0][2]["Updates"]), 2)

    def test_job_reset_during_move_is_not_marked(self):
        self.finish()
        real = bw.move_file

        def move_and_reset(src, dst):
            real(src, dst)
            self.db.execute("DELETE FROM jobs")       # Weboberfläche setzt die Folge währenddessen zurück
            self.db.commit()
        bw.move_file = move_and_reset
        try:
            self.run_post()
        finally:
            bw.move_file = real
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM jobs").fetchone()[0], 0)

    def test_waits_when_jellyfin_unreachable(self):
        bw.CFG.update(jellyfin_url="http://127.0.0.1:9", jellyfin_api_key="k3y")
        self.finish()
        self.assertIn("Jellyfin nicht erreichbar", self.run_post())
        self.assertIsNone(self.row()["media_file"])
        bw.CFG["jellyfin_url"] = None                               # ohne Jellyfin: sofort verschieben
        self.run_post()
        self.assertIsNotNone(self.row()["media_file"])

    def test_library_in_parent_folder_counts(self):
        self.jellyfin()
        _Jellyfin.libraries[0]["Locations"] = [os.path.dirname(self.media)]
        _Jellyfin.libraries[0]["RefreshStatus"] = "Queued"
        self.finish()
        self.assertIn("wird eingelesen", self.run_post())

    def test_hidden_temp_name(self):
        pkg = self.finish()
        real, seen = os.replace, []

        def replace(src, dst):
            seen.append(src)
            if len(seen) == 1:
                raise OSError(errno.EXDEV, "x")
            return real(src, dst)
        bw.os.replace = replace
        try:
            self.run_post()
        finally:
            bw.os.replace = real
        self.assertTrue(os.path.basename(seen[1]).startswith(".") and seen[1].endswith(".bs-part"), seen)
        self.assertFalse(os.path.exists(pkg))

    def test_reset_clears_move_state(self):
        self.finish()
        with redirect_stdout(io.StringIO()):
            bw.postprocess(self.db)
        bw.jd_links = lambda timeout=120: {}
        bw.CFG["languages"] = ["de-sub"]
        self.db.execute("INSERT INTO episode_langs VALUES (?, 'de-sub', '/serie/tehk/1/12-Malice/des', 0)", (self.eid,))
        self.db.commit()
        j = bw.reset_episode(self.db, self.eid)
        self.assertEqual((j["status"], j["file"], j["media_file"]), ("new", None, None))


class JdctlSaveToTest(unittest.TestCase):
    def test_dl_json_has_package_folder(self):
        j = load(os.path.join(HERE, "..", "jdctl", "jdctl.py"), "jdctl_media", {"JDCTL_CONFIG": os.devnull})
        j.dl_packages = lambda: [{"uuid": 1, "name": "P", "saveTo": "/output/P"}]
        j.dl_links = lambda ids=None: [{"uuid": 5, "packageUUID": 1, "name": "a.mp4", "finished": True}]
        j.load_state = lambda: {"groups": [], "lg_seen": {}}
        a = type("A", (), dict(state="all", pkg=None, name=None, host=None, lang=None, json=True, packages=False))
        out = io.StringIO()
        with redirect_stdout(out):
            j.cmd_dl_list(a)
        self.assertEqual(json.loads(out.getvalue())[0]["saveTo"], "/output/P")


if __name__ == "__main__":
    unittest.main()
