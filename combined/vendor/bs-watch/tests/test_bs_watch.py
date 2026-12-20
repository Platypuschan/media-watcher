"""Offline-Tests für bs-watch (Parser, Abgleich, Hoster-Auswahl, Job-Planung).

Aufruf: python3 -m unittest discover -s tests
"""
import importlib.util
import json
import os
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import bs_fixtures as fx  # noqa: E402

TMP = tempfile.mkdtemp()
os.environ["BS_WATCH_CONFIG"] = os.path.join(TMP, "none.json")
spec = importlib.util.spec_from_file_location("bs", os.path.join(HERE, "..", "bs-watch.py"))
bw = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bw)
bw.CFG["db"] = os.path.join(TMP, "t.db")
bw.CFG["request_delay"] = 0

SLUG = "Test-Serie"
SEASONS = [0, 1, 2]
SEASON_2 = fx.season_page(SLUG, "Test & Serie", 2, SEASONS, ["des"], [(1, "The Island", {"des": ["VOE", "Doodstream"]})])
# Staffel 1 auf Deutsch und mit Untertiteln, Staffel 2 nur mit Untertiteln (englische Titel)
PAGES = {
    f"/serie/{SLUG}": fx.season_page(SLUG, "Test & Serie", 1, SEASONS, ["de", "des"], [
        (1, "Der Anfang", {"de": ["VOE", "Vidmoly"]}), (2, "Ohne Stream", {})]),
    f"/serie/{SLUG}/0": fx.season_page(SLUG, "Test & Serie", 0, SEASONS, [], [(1, "Pilot", {})]),
    f"/serie/{SLUG}/1": fx.season_page(SLUG, "Test & Serie", 1, SEASONS, ["de", "des"], [
        (1, "Der Anfang", {"de": ["VOE", "Vidmoly"]}), (2, "Ohne Stream", {})]),
    f"/serie/{SLUG}/1/des": fx.season_page(SLUG, "Test & Serie", 1, SEASONS, ["des", "de"], [
        (1, "The Start", {"des": ["VOE"]}), (2, "No Stream", {"des": ["Filemoon"]}), (3, "Third", {"des": ["VOE"]})]),
    f"/serie/{SLUG}/2": SEASON_2,
}


def fake_fetch(path):
    if path in PAGES:
        return PAGES[path]
    if path.startswith(f"/serie/{SLUG}/2/"):
        # fehlende Sprache: bs.to zeigt dann die vorhandene
        return PAGES[f"/serie/{SLUG}/2"]
    raise bw.FetchError(f"{path}: nicht gefunden")


class ParserTest(unittest.TestCase):
    def test_slug(self):
        self.assertEqual(bw.parse_slug("https://bs.to/serie/Two-and-a-Half-Men/1/de"), "Two-and-a-Half-Men")
        self.assertEqual(bw.parse_slug("https://burningseries.ac/serie/The-Walking-Dead"), "The-Walking-Dead")
        self.assertEqual(bw.parse_slug("The-Walking-Dead"), "The-Walking-Dead")
        for bad in ("", "../x", "a b", "https://bs.to/andere-serien"):
            with self.assertRaises(ValueError):
                bw.parse_slug(bad)

    def test_episode_url(self):
        e = bw.parse_episode_url("serie/X/12/7-Ein-Titel/des/VOE")
        self.assertEqual((e["slug"], e["season"], e["episode"], e["path"], e["lang"], e["hoster"]),
                         ("X", 12, 7, "/serie/X/12/7-Ein-Titel", "de-sub", "VOE"))
        e = bw.parse_episode_url("/serie/X/0/1-Pilot")
        self.assertEqual((e["season"], e["lang"], e["hoster"]), (0, None, None))
        self.assertEqual(bw.parse_episode_url("serie/X/1/2-T/jps/VOE")["lang"], "en-sub")
        self.assertIsNone(bw.parse_episode_url("serie/X/1/jps"))          # Staffel-Link, keine Episode
        self.assertIsNone(bw.parse_episode_url("serie/X/1"))

    def test_season_page(self):
        p = bw.parse_season_page(PAGES[f"/serie/{SLUG}/1/des"], SLUG)
        self.assertEqual(p["title"], "Test & Serie")
        self.assertEqual((p["seasons"], p["season"], p["site_langs"], p["site_lang"]), (SEASONS, 1, ["des", "de"], "des"))
        self.assertEqual([(e["episode"], e["title"], e["langs"]) for e in p["episodes"]], [
            (1, "The Start", {"de-sub": f"/serie/{SLUG}/1/1-The-Start/des"}),
            (2, "No Stream", {"de-sub": f"/serie/{SLUG}/1/2-No-Stream/des"}),
            (3, "Third", {"de-sub": f"/serie/{SLUG}/1/3-Third/des"})])
        p = bw.parse_season_page(PAGES[f"/serie/{SLUG}/0"], SLUG)
        self.assertEqual((p["season"], p["site_langs"], p["site_lang"]), (0, [], None))
        self.assertEqual(p["episodes"][0]["langs"], {}, "Zeile ohne Stream: keine Sprache")
        with self.assertRaises(bw.FetchError):
            bw.parse_season_page(fx.NOT_FOUND, "x")

    def test_new_episodes(self):
        n = bw.parse_new_episodes(fx.home_page([(SLUG, 2, "1-The-Island", "des"), ("Andere", 1, "4-Y", "de")]))
        self.assertEqual(n, [{"slug": SLUG, "season": 2, "episode": 1, "lang": "de-sub"},
                             {"slug": "Andere", "season": 1, "episode": 4, "lang": "de"}])
        with self.assertRaises(bw.FetchError):
            bw.parse_new_episodes("<html></html>")

    def test_episode_page(self):
        links = bw.parse_episode_page(fx.episode_page("X", 1, "1-T", "de", ["VOE", "Vidmoly", "Filemoon"]))
        self.assertEqual([(l["lang"], l["hoster"], l["path"]) for l in links], [
            ("de", "VOE", "/serie/X/1/1-T/de/VOE"), ("de", "Vidmoly", "/serie/X/1/1-T/de/Vidmoly"),
            ("de", "Filemoon", "/serie/X/1/1-T/de/Filemoon")])           # obere und untere Leiste nur einmal
        self.assertEqual(bw.parse_episode_page(fx.episode_page("X", 1, "1-T", "de", [])), [])
        bw.CFG["host_order"] = ["filemoon"]
        try:
            self.assertEqual([l["hoster"] for l in sorted(links, key=bw.host_sort_key)], ["Filemoon", "VOE", "Vidmoly"])
        finally:
            bw.CFG["host_order"] = []

    def test_misc(self):
        self.assertEqual(bw.site_url("/serie/X"), "https://burningseries.ac/serie/X")
        self.assertEqual(bw.parse_start("S02E05"), (2, 5))
        self.assertEqual(bw.parse_code("S00E03"), (0, 3))
        self.assertEqual(bw._safe('Ranma 1/2: "Neu"'), "Ranma 1 2 Neu")
        self.assertEqual((bw.episode_code(0, 3), bw.episode_code(1, 12)), ("S00E03", "S01E12"))


class PickHostersTest(unittest.TestCase):
    def names(self, links, attempt):
        return [l["hoster"] for l in bw.pick_hosters(links, attempt)]

    def test_rotation(self):
        links = [{"hoster": h} for h in ("VOE", "Vidmoly", "Filemoon")]
        old = bw.CFG["hosters_per_try"]
        bw.CFG["hosters_per_try"] = 1
        self.assertEqual([self.names(links, a) for a in range(4)], [["VOE"], ["Vidmoly"], ["Filemoon"], ["VOE"]])
        try:
            bw.CFG["hosters_per_try"] = 2
            self.assertEqual([self.names(links, a) for a in range(3)],
                             [["VOE", "Vidmoly"], ["Filemoon", "VOE"], ["Vidmoly", "Filemoon"]])
            bw.CFG["hosters_per_try"] = 0
            self.assertEqual(self.names(links, 5), ["VOE", "Vidmoly", "Filemoon"])
        finally:
            bw.CFG["hosters_per_try"] = old


class SyncTest(unittest.TestCase):
    def setUp(self):
        self._fetch, bw.fetch = bw.fetch, fake_fetch
        self._db, bw.CFG["db"] = bw.CFG["db"], os.path.join(TMP, f"sync-{self._testMethodName}.db")
        self.db = bw.db_open()

    def tearDown(self):
        self.db.close()
        bw.fetch, bw.CFG["db"] = self._fetch, self._db
        PAGES[f"/serie/{SLUG}/2"] = SEASON_2
        PAGES.pop("/", None)

    def episodes(self):
        return [(r["season"], r["episode"], r["title"], r["langs"] or "", r["ignored"]) for r in self.db.execute(
            "SELECT e.*, (SELECT group_concat(lang) FROM (SELECT lang FROM episode_langs WHERE episode_id = e.id "
            "ORDER BY lang)) AS langs FROM episodes e ORDER BY season, episode")]

    def test_add_with_backlog(self):
        s, n_eps, todo, n_seasons = bw.add_series(self.db, f"https://bs.to/serie/{SLUG}/1/de", ["de", "de-sub"],
                                                  backlog=True)
        self.assertEqual((s["slug"], s["title"], s["handle"], n_eps, todo, n_seasons),
                         (SLUG, "Test & Serie", "TS", 4, 4, 2))
        # deutsche Titel vor englischen, Specials (Staffel 0) standardmäßig nicht
        self.assertEqual(self.episodes(), [(1, 1, "Der Anfang", "de,de-sub", 0), (1, 2, "Ohne Stream", "de-sub", 0),
                                           (1, 3, "Third", "de-sub", 0), (2, 1, "The Island", "de-sub", 0)])
        path = self.db.execute("SELECT path FROM episode_langs l JOIN episodes e ON e.id = l.episode_id "
                               "WHERE e.season = 1 AND e.episode = 1 AND lang = 'de-sub'").fetchone()[0]
        self.assertEqual(path, f"/serie/{SLUG}/1/1-The-Start/des")
        self.assertEqual(bw.plan_jobs(self.db), 4)
        self.assertEqual(sorted((r[0], r[1]) for r in self.db.execute(
            "SELECT e.episode, j.lang FROM jobs j JOIN episodes e ON e.id = j.episode_id WHERE e.season = 1")),
            [(1, "de"), (2, "de-sub"), (3, "de-sub")])

    def test_add_without_backlog_reads_only_wanted_languages(self):
        fetched = []
        bw.fetch = lambda p: (fetched.append(p), fake_fetch(p))[1]
        _, n_eps, todo, _ = bw.add_series(self.db, SLUG, specials=True)
        # Standardsprache je Staffel + gewünschte (de): /1/des wird nicht gelesen
        self.assertNotIn(f"/serie/{SLUG}/1/des", fetched)
        self.assertEqual(self.episodes(), [(0, 1, "Pilot", "", 1), (1, 1, "Der Anfang", "de", 1),
                                           (1, 2, "Ohne Stream", "", 1), (2, 1, "The Island", "de-sub", 1)])
        self.assertEqual((n_eps, todo), (4, 0))
        self.assertEqual(bw.plan_jobs(self.db), 0)

    def test_scan_new_episode(self):
        bw.add_series(self.db, SLUG, langs=["de-sub"])
        PAGES[f"/serie/{SLUG}/2"] = fx.season_page(SLUG, "Test & Serie", 2, SEASONS, ["des"], [
            (1, "The Island", {"des": ["VOE"]}), (2, "New One", {"des": ["VOE"]})])
        PAGES["/"] = fx.home_page([(SLUG, 2, "2-New-One", "des"), ("Andere", 1, "1-X", "de")])
        fetched = []
        bw.fetch = lambda p: (fetched.append(p), fake_fetch(p))[1]
        bw.scan(self.db)
        self.assertEqual(fetched, ["/", f"/serie/{SLUG}/2"], "nur die betroffene Staffel")
        self.assertIn((2, 2, "New One", "de-sub", 0), self.episodes())
        self.assertEqual(bw.plan_jobs(self.db), 1)
        fetched.clear()
        bw.scan(self.db)
        self.assertEqual(fetched, ["/"], "bekannte Folge: nichts neu einlesen")
        # neue Folge nur in einer nicht gewünschten Sprache bzw. als Special (aus): ebenfalls nichts einlesen
        PAGES["/"] = fx.home_page([(SLUG, 2, "3-Dub", "de"), (SLUG, 0, "2-Extra", "des")])
        fetched.clear()
        bw.scan(self.db)
        self.assertEqual(fetched, ["/"])

    def test_add_unknown_series(self):
        with self.assertRaises(bw.FetchError):
            bw.add_series(self.db, "Gibt-es-nicht")
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM series").fetchone()[0], 0)


class QueueJobTest(unittest.TestCase):
    """queue_job gibt je Versuch einen anderen Hoster (bs.to-Hoster-Seite) an jd-add."""

    def setUp(self):
        self.calls = os.path.join(TMP, "jd-add-calls.log")
        self.jd_add = os.path.join(TMP, "jd-add")
        self.write_jd_add('echo \'{"packages": [{"uuid": 1, "name": "p", "links": [{"uuid": 11}]}]}\'')
        self._cfg = dict(bw.CFG)
        bw.CFG.update(db=os.path.join(TMP, f"queuejob-{self._testMethodName}.db"), jd_add=self.jd_add)
        self._fetch = bw.fetch
        bw.fetch = lambda p: fx.episode_page(SLUG, 1, "1-Der-Anfang", "de", ["VOE", "Vidmoly", "Filemoon"])
        self.db = bw.db_open()
        sid = self.db.execute("INSERT INTO series (slug, title, added_at) VALUES (?, 'Test', 0)", (SLUG,)).lastrowid
        eid = self.db.execute("INSERT INTO episodes (series_id, url, season, episode, title, first_seen) "
                              "VALUES (?, ?, 1, 1, 'Der Anfang', 0)", (sid, f"/serie/{SLUG}/1/1-Der-Anfang")).lastrowid
        self.db.execute("INSERT INTO episode_langs VALUES (?, 'de', ?, 0)", (eid, f"/serie/{SLUG}/1/1-Der-Anfang/de"))
        self.jid = self.db.execute("INSERT INTO jobs (episode_id, lang, created_at) VALUES (?, 'de', 0)",
                                   (eid,)).lastrowid
        self.db.commit()

    def tearDown(self):
        self.db.close()
        bw.CFG.clear()
        bw.CFG.update(self._cfg)
        bw.fetch = self._fetch
        if os.path.exists(self.calls):
            os.remove(self.calls)

    def write_jd_add(self, output):
        with open(self.jd_add, "w") as f:
            f.write(f'#!/bin/sh\nprintf "%s\\n" "$*" >> {self.calls}\n{output}\n')
        os.chmod(self.jd_add, 0o755)

    def test_default_hands_over_all_hosters(self):
        self.assertEqual(bw.DEFAULT_CONFIG["hosters_per_try"] if hasattr(bw, "DEFAULT_CONFIG") else 0, 0)

    def test_one_hoster_per_attempt(self):
        old = bw.CFG["hosters_per_try"]
        bw.CFG["hosters_per_try"] = 1
        self.addCleanup(bw.CFG.__setitem__, "hosters_per_try", old)
        bw.queue_job(self.db, bw.job_info(self.db, self.jid))
        j = bw.job_info(self.db, self.jid)
        self.assertEqual((j["status"], j["package"], json.loads(j["link_uuids"])),
                         ("queued", "Test - S01E01 [DE]", [11]))
        # zweiter und dritter Versuch: nächster Hoster
        for attempts in (1, 2):
            self.db.execute("UPDATE jobs SET status = 'new', attempts = ? WHERE id = ?", (attempts, self.jid))
            self.db.commit()
            bw.queue_job(self.db, bw.job_info(self.db, self.jid))
        base = f"https://burningseries.ac/serie/{SLUG}/1/1-Der-Anfang/de/"
        with open(self.calls) as f:
            calls = f.read().splitlines()
        self.assertEqual(calls, [f"--json --single-episode --pkg Test - S01E01 [DE] {base}{h}"
                                 for h in ("VOE", "Vidmoly", "Filemoon")])

    def test_wrong_captcha_placeholder(self):
        """Echte Antwort von JDownloader 48637 ohne Captcha-Löser: ein Platzhalter-Link „Wrong Captcha!VOE“."""
        jdctl = os.path.join(TMP, "jdctl-rm")
        with open(jdctl, "w") as f:
            f.write(f'#!/bin/sh\nprintf "jdctl %s\\n" "$*" >> {self.calls}\n')
        os.chmod(jdctl, 0o755)
        bw.CFG["jdctl"] = jdctl
        self.write_jd_add('echo \'{"packages": [{"uuid": 1, "name": "p", "links": [{"uuid": 44, '
                          '"name": "Wrong Captcha!VOE", "host": "linkcrawlerretry", "enabled": true}]}]}\'')
        bw.queue_job(self.db, bw.job_info(self.db, self.jid))
        j = bw.job_info(self.db, self.jid)
        self.assertEqual((j["status"], j["attempts"], j["link_uuids"]), ("new", 1, None))
        self.assertIn("Captcha-Löser", j["error"])
        with open(self.calls) as f:
            self.assertEqual(f.read().splitlines()[-1], "jdctl dl rm 44")

    def test_no_links_counts_as_failed_attempt(self):
        self.write_jd_add('echo \'{"packages": []}\'')
        bw.queue_job(self.db, bw.job_info(self.db, self.jid))
        j = bw.job_info(self.db, self.jid)
        self.assertEqual((j["status"], j["attempts"]), ("new", 1))
        self.assertIn("Captcha nicht gelöst", j["error"])


class PlanTest(unittest.TestCase):
    def test_plan_jobs(self):
        db = bw.db_open()
        sid = db.execute("INSERT INTO series (slug, title, languages, added_at) VALUES ('t', 'T', ?, 0)",
                         ('["de", "de-sub"]',)).lastrowid

        def ep(no, langs, ignored=0):
            eid = db.execute("INSERT INTO episodes (series_id, url, season, episode, ignored, first_seen) "
                             "VALUES (?, ?, 1, ?, ?, 0)", (sid, f"/serie/t/1/{no}-x", no, ignored)).lastrowid
            for l in langs:
                db.execute("INSERT INTO episode_langs VALUES (?, ?, ?, 0)", (eid, l, f"/serie/t/1/{no}-x/{l}"))
            return eid

        def jobs():
            return sorted((r["episode"], r["lang"]) for r in db.execute(
                "SELECT e.episode, j.lang FROM jobs j JOIN episodes e ON e.id = j.episode_id"))

        ep(1, ["de", "de-sub"])
        e2 = ep(2, ["de-sub"])
        ep(3, ["en-sub"])                # keine gewünschte Sprache
        ep(4, ["de"], ignored=1)         # beim Hinzufügen schon vorhanden
        db.commit()
        self.assertEqual((bw.plan_jobs(db), jobs()), (2, [(1, "de"), (2, "de-sub")]))
        self.assertEqual(bw.plan_jobs(db), 0)     # idempotent

        db.execute("INSERT INTO episode_langs VALUES (?, 'de', '/x', 0)", (e2,))   # später kommt die Synchronfassung
        db.commit()
        self.assertEqual(bw.plan_jobs(db), 0, "ohne upgrade_language kein zweiter Download")
        bw.CFG["upgrade_language"] = True
        try:
            self.assertEqual(bw.plan_jobs(db), 1)
            self.assertIn((2, "de"), jobs())
        finally:
            bw.CFG["upgrade_language"] = False

        db.execute("UPDATE series SET languages = ? WHERE id = ?", ('["en-sub"]', sid))
        db.commit()
        self.assertEqual(bw.plan_jobs(db), 1)
        self.assertIn((3, "en-sub"), jobs())
        db.close()


class QueueTest(unittest.TestCase):
    """Standard: immer nur eine Folge in JDownloader, die nächste erst nach Abschluss der vorigen."""

    def test_one_episode_at_a_time(self):
        old_db, old_qj, old_links = bw.CFG["db"], bw.queue_job, bw.jd_links
        bw.CFG["db"] = os.path.join(TMP, "queue.db")
        handed = []
        bw.queue_job = lambda db, j, dry_run=False: (handed.append(j["episode"]), db.execute(
            "UPDATE jobs SET status = 'queued' WHERE id = ?", (j["id"],)), db.commit())
        bw.jd_links = lambda: {}
        try:
            self.assertEqual((bw.CFG["max_queue_per_run"], bw.CFG["max_active"]), (1, 1))
            db = bw.db_open()
            sid = db.execute("INSERT INTO series (slug, title, added_at) VALUES ('q', 'Q', 0)").lastrowid
            for no in (1, 2, 3):
                eid = db.execute("INSERT INTO episodes (series_id, url, season, episode, first_seen) "
                                 "VALUES (?, ?, 1, ?, 0)", (sid, f"/serie/q/1/{no}-x", no)).lastrowid
                db.execute("INSERT INTO jobs (episode_id, lang, created_at) VALUES (?, 'de', 0)", (eid,))
            db.commit()
            bw.queue(db)
            self.assertEqual(handed, [1])                    # nur eine Folge
            bw.queue(db)
            self.assertEqual(handed, [1], "solange Folge 1 läuft, keine weitere")
            db.execute("UPDATE jobs SET status = 'done' WHERE status = 'queued'")
            db.commit()
            bw.queue(db)
            self.assertEqual(handed, [1, 2])                 # nach Abschluss sofort die nächste
            db.execute("UPDATE jobs SET status = 'new', next_try = 9999999999 WHERE status = 'queued'")
            db.commit()                                      # fehlgeschlagen, Neuversuch später
            bw.queue(db)
            self.assertEqual(handed, [1, 2, 3])
            db.close()
        finally:
            bw.CFG["db"], bw.queue_job, bw.jd_links = old_db, old_qj, old_links


if __name__ == "__main__":
    unittest.main()
