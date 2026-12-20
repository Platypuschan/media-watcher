"""Offline-Tests für aw-watch (Parser, Job-Planung). Aufruf: python3 -m unittest discover -s tests"""
import importlib.util
import os
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
TMP = tempfile.mkdtemp()
os.environ["AW_WATCH_CONFIG"] = os.path.join(TMP, "none.json")
spec = importlib.util.spec_from_file_location("aw", os.path.join(HERE, "..", "aw-watch.py"))
aw = importlib.util.module_from_spec(spec)
spec.loader.exec_module(aw)
aw.CFG["db"] = os.path.join(TMP, "t.db")

sys.path.insert(0, HERE)
import aniworld_pages as pages  # noqa: E402

SEASON = pages.series_page("test-serie", "Test &amp; Serie", [0, 1, 2], [
    pages.row("test-serie", 2, 1, "Der Anfang", "The Start", ["de", "de-sub"]),
    pages.row("test-serie", 2, 2, "", "Only English Title", ["en-sub"]),
    pages.row("andere", 1, 1, "Fremd", "", ["de"])])
NEW = pages.new_episodes([("test-serie", 2, 2, "de-sub"), ("test-serie", 0, 3, "de")])
EPISODE = pages.episode_page([("de", "VOE", "/r?t=AAA"), ("de-sub", "Doodstream", "/r?t=BBB&amp;x=1"),
                              ("de", "Vidmoly", "/r?t=CCC")])


def fixture(name):
    with open(os.path.join(HERE, "fixtures", name), encoding="utf-8") as f:
        return f.read()


class ParserTest(unittest.TestCase):
    def test_real_pages(self):
        """Ausschnitte der echten Seiten (Dezember 2026) → https://aniworld.to/anime/the-eminence-in-shadow"""
        p = aw.parse_series_page(fixture("series_staffel1.html"), "the-eminence-in-shadow")
        self.assertEqual((p["title"], p["seasons"]), ("The Eminence in Shadow", ["staffel-1", "staffel-2"]))
        self.assertEqual(len(p["episodes"]), 3)
        e = p["episodes"][0]
        self.assertEqual((e["url"], e["season"], e["episode"], e["title"], e["langs"]),
                         ("/anime/the-eminence-in-shadow/staffel-1/episode-1", 1, 1, "Der verhasste Klassenkamerad",
                          ["de", "de-sub", "en-sub"]))
        n = aw.parse_new_episodes(fixture("neue_episoden.html"))
        self.assertEqual(len(n), 4)
        self.assertEqual({(x["lang"]) for x in n}, {"de", "de-sub", "en-sub"})
        self.assertTrue(all(x["url"].startswith("/anime/") and "/stream/" not in x["url"] for x in n))
        links = aw.parse_episode_page(fixture("episode_page.html"))
        self.assertEqual([(l["lang"], l["hoster"]) for l in links],
                         [(lang, h) for lang in ("de", "de-sub", "en-sub") for h in ("VOE", "Doodstream", "Filemoon", "Vidmoly")])
        self.assertTrue(all(l["redirect"].startswith("/r?t=TOKEN") for l in links))

    def test_parser(self):
        assert aw.parse_slug("https://aniworld.to/anime/one-piece/staffel-1/episode-3") == "one-piece"
        assert aw.parse_slug("https://aniworld.to/anime/the-eminence-in-shadow") == "the-eminence-in-shadow"
        assert aw.parse_slug("https://aniworld.to/anime/stream/one-piece") == "one-piece"   # alte Adressen
        assert aw.parse_slug("one-piece") == "one-piece"
        assert aw.parse_episode_url("/anime/x/staffel-12/episode-7") == ("x", 12, 7, "staffel-12")
        assert aw.parse_episode_url("/anime/x/staffel-0/episode-2") == ("x", 0, 2, "staffel-0")
        assert aw.parse_episode_url("/anime/stream/x/staffel-12/episode-7") == ("x", 12, 7, "staffel-12")
        assert aw.parse_episode_url("/anime/stream/x/filme/film-2") == ("x", 0, 2, "staffel-0")
        assert aw.parse_episode_url("/anime/x/staffel-1") is None

        p = aw.parse_series_page(SEASON, "test-serie")
        assert p["title"] == "Test & Serie", p["title"]
        assert p["seasons"] == ["staffel-0", "staffel-1", "staffel-2"], p["seasons"]
        assert [(e["url"], e["season"], e["episode"], e["title"], e["langs"]) for e in p["episodes"]] == [
            ("/anime/test-serie/staffel-2/episode-1", 2, 1, "Der Anfang", ["de", "de-sub"]),
            ("/anime/test-serie/staffel-2/episode-2", 2, 2, "Only English Title", ["en-sub"])], p["episodes"]
        try:
            aw.parse_series_page("<html>keine Serie</html>", "x")
            raise AssertionError("FetchError erwartet")
        except aw.FetchError:
            pass

        n = aw.parse_new_episodes(NEW)
        assert [(e["slug"], e["season"], e["episode"], e["season_path"], e["lang"]) for e in n] == [
            ("test-serie", 2, 2, "staffel-2", "de-sub"), ("test-serie", 0, 3, "staffel-0", "de")], n

        links = aw.parse_episode_page(EPISODE)
        assert [(l["lang"], l["hoster"], l["redirect"]) for l in links] == [
            ("de", "VOE", "/r?t=AAA"), ("de-sub", "Doodstream", "/r?t=BBB&x=1"), ("de", "Vidmoly", "/r?t=CCC")], links
        aw.CFG["host_order"] = ["vidmoly"]
        assert [l["hoster"] for l in sorted(links, key=aw.host_sort_key)] == ["Vidmoly", "VOE", "Doodstream"]
        aw.CFG["host_order"] = []

        assert aw.parse_start("S02E05") == (2, 5) and aw.parse_start("s3") == (3, 0)
        assert aw._safe('Ranma 1/2: "Neu"') == "Ranma 1 2 Neu"
        assert aw.episode_code(0, 3) == "Film 03" and aw.episode_code(1, 12) == "S01E12"



class PlanTest(unittest.TestCase):
    def test_plan_jobs(self):
        db = aw.db_open()
        sid = db.execute("INSERT INTO series (slug, title, added_at) VALUES ('t', 'T', 0)").lastrowid


        def ep(no, langs, ignored=0):
            eid = db.execute("INSERT INTO episodes (series_id, url, season, episode, ignored, first_seen) "
                             "VALUES (?, ?, 1, ?, ?, 0)", (sid, f"/anime/t/staffel-1/episode-{no}", no, ignored)).lastrowid
            for l in langs:
                db.execute("INSERT INTO episode_langs VALUES (?, ?, 0)", (eid, l))
            return eid


        def jobs():
            return sorted((r["episode"], r["lang"]) for r in db.execute(
                "SELECT e.episode, j.lang FROM jobs j JOIN episodes e ON e.id = j.episode_id"))


        e1 = ep(1, ["de", "de-sub"])
        e2 = ep(2, ["de-sub"])
        e3 = ep(3, ["en-sub"])           # keine gewünschte Sprache
        ep(4, ["de"], ignored=1)         # beim Hinzufügen schon vorhanden
        db.commit()
        assert aw.plan_jobs(db) == 2 and jobs() == [(1, "de"), (2, "de-sub")], jobs()
        assert aw.plan_jobs(db) == 0     # idempotent

        db.execute("INSERT INTO episode_langs VALUES (?, 'de', 0)", (e2,))   # später kommt die Synchronfassung
        db.commit()
        assert aw.plan_jobs(db) == 0, "ohne upgrade_language kein zweiter Download"
        aw.CFG["upgrade_language"] = True
        assert aw.plan_jobs(db) == 1 and (2, "de") in jobs(), jobs()

        db.execute("UPDATE series SET languages = ? WHERE id = ?", ('["en-sub"]', sid))
        db.commit()
        assert aw.plan_jobs(db) == 1 and (3, "en-sub") in jobs(), jobs()
        # Episode 1 hat schon einen DE-Job, en-sub gibt es dort nicht → nichts Neues
        assert aw.plan_jobs(db) == 0
        db.close()


class QueueTest(unittest.TestCase):
    """Standard: immer nur eine Folge in JDownloader, die nächste erst nach Abschluss der vorigen."""

    def test_one_episode_at_a_time(self):
        old_db, old_qj, old_links = aw.CFG["db"], aw.queue_job, aw.jd_links
        aw.CFG["db"] = os.path.join(TMP, "queue.db")
        handed = []
        aw.queue_job = lambda db, j, dry_run=False: (handed.append(j["episode"]), db.execute(
            "UPDATE jobs SET status = 'queued' WHERE id = ?", (j["id"],)), db.commit())
        aw.jd_links = lambda: {}
        try:
            self.assertEqual((aw.CFG["max_queue_per_run"], aw.CFG["max_active"]), (1, 1))
            db = aw.db_open()
            sid = db.execute("INSERT INTO series (slug, title, added_at) VALUES ('q', 'Q', 0)").lastrowid
            for no in (1, 2, 3):
                eid = db.execute("INSERT INTO episodes (series_id, url, season, episode, first_seen) "
                                 "VALUES (?, ?, 1, ?, 0)", (sid, f"/anime/q/staffel-1/episode-{no}", no)).lastrowid
                db.execute("INSERT INTO jobs (episode_id, lang, created_at) VALUES (?, 'de', 0)", (eid,))
            db.commit()
            aw.queue(db)
            self.assertEqual(handed, [1])                    # nur eine Folge
            aw.queue(db)
            self.assertEqual(handed, [1], "solange Folge 1 läuft, keine weitere")
            db.execute("UPDATE jobs SET status = 'done' WHERE status = 'queued'")
            db.commit()
            aw.queue(db)
            self.assertEqual(handed, [1, 2])                 # nach Abschluss sofort die nächste
            db.execute("UPDATE jobs SET status = 'new', next_try = 9999999999 WHERE status = 'queued'")
            db.commit()                                      # fehlgeschlagen, Neuversuch später
            aw.queue(db)
            self.assertEqual(handed, [1, 2, 3])
            db.close()
        finally:
            aw.CFG["db"], aw.queue_job, aw.jd_links = old_db, old_qj, old_links


if __name__ == "__main__":
    unittest.main()


class MigrationTest(unittest.TestCase):
    def test_old_episode_urls_are_rewritten_and_not_duplicated(self):
        """Nach dem Relaunch dürfen bekannte Episoden nicht als neu gelten (sonst würde alles erneut geladen)."""
        old_db, aw.CFG["db"] = aw.CFG["db"], os.path.join(TMP, "migration.db")
        self.addCleanup(aw.CFG.__setitem__, "db", old_db)
        db = aw.db_open()
        sid = db.execute("INSERT INTO series (slug, title, added_at) VALUES ('m', 'M', 0)").lastrowid
        for season, ep, url in ((1, 3, "/anime/stream/m/staffel-1/episode-3"), (0, 2, "/anime/stream/m/filme/film-2")):
            db.execute("INSERT INTO episodes (series_id, url, season, episode, first_seen) VALUES (?, ?, ?, ?, 0)",
                       (sid, url, season, ep))
        db.commit()
        db.close()
        db = aw.db_open()
        self.assertEqual([r["url"] for r in db.execute("SELECT url FROM episodes ORDER BY id")],
                         ["/anime/m/staffel-1/episode-3", "/anime/m/staffel-0/episode-2"])
        page = pages.series_page("m", "M", [0, 1], [pages.row("m", 1, 3, "Drei", "", ["de"])])
        old, aw.fetch = aw.fetch, lambda p: page
        try:
            n_eps, _ = aw.sync_series(db, db.execute("SELECT * FROM series").fetchone(), ["staffel-1"])
        finally:
            aw.fetch = old
        self.assertEqual(n_eps, 0)
        db.close()
