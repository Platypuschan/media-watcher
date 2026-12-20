"""Als fertige Datei zählt nur ein Video – nie eine Untertitel-/Beiwerkdatei aus demselben Paket."""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(__file__))
from test_regressions import OPTION, PREFIX, WATCHER, load_module  # noqa: E402


class VideoPickTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.dl, self.media = root / "dl" / "Big Show" / "S01E02", root / "media"
        self.dl.mkdir(parents=True)
        self.m = load_module(WATCHER, 'watch_vp', {PREFIX + '_WATCH_CONFIG': os.devnull})
        self.m.CFG.update(db=str(root / 'w.db'), languages=['de'], media_dir=str(self.media),
                          download_dir=str(root / "dl") + "/{series}/{code}")
        self.db = self.m.db_open()
        self.addCleanup(self.db.close)
        self.db.execute(f"INSERT INTO series(id,slug,title,{OPTION},added_at) VALUES(1,'x','Big Show',1,0)")
        eid = self.db.execute("INSERT INTO episodes(series_id,url,season,episode,first_seen) VALUES(1,'/e',1,2,0)").lastrowid
        self.jid = self.db.execute("INSERT INTO jobs(episode_id,lang,status,created_at,package,link_uuids,queued_at) "
                                   "VALUES(?,?,?,0,?,?,0)", (eid, 'de', 'queued', 'Big - S01E02 [DE]', '[1,2]')).lastrowid
        self.db.commit()

    def links(self, srt_state='finished', vid_state='finished'):
        sv = str(self.dl)
        return {1: dict(uuid=1, name='ep.de.srt', state=srt_state, saveTo=sv, bytesTotal=5_000),
                2: dict(uuid=2, name='ep.mp4', state=vid_state, saveTo=sv, bytesTotal=300_000_000)}

    def check(self, links):
        with patch.object(self.m, 'jd_links', return_value=links), patch.object(self.m.subprocess, 'run'), \
             patch.object(self.m, 'log'):
            self.m.check(self.db)
        return self.db.execute('SELECT status, file FROM jobs WHERE id=?', (self.jid,)).fetchone()

    def test_video_chosen_even_if_srt_is_listed_first(self):
        row = self.check(self.links())
        self.assertEqual((row['status'], row['file']), ('done', str(self.dl / 'ep.mp4')))

    def test_srt_finished_but_video_still_running_is_not_done(self):
        row = self.check(self.links(vid_state='running'))
        self.assertEqual(row['status'], 'queued')

    def test_adopt_refuses_subtitle(self):
        from types import SimpleNamespace
        with patch.object(self.m, 'jd_links', return_value=self.links()), patch.object(self.m, 'log'), \
             self.assertRaises(SystemExit):
            self.m.cmd_adopt(self.db, SimpleNamespace(id=self.jid, link=1))

    def test_manual_match_ignores_subtitle(self):
        job = self.m.job_info(self.db, self.jid)
        self.assertFalse(self.m.manual_match(job, dict(name='Big.Show.S01E02.srt', package='x')))
        self.assertTrue(self.m.manual_match(job, dict(name='Big.Show.S01E02.mkv', package='x')))

    def test_postprocess_moves_video_and_subtitle_sidecar(self):
        (self.dl / 'ep.mp4').write_bytes(b'v')
        (self.dl / 'ep.de.srt').write_bytes(b's')
        self.check(self.links())
        with patch.object(self.m, 'log'):
            self.m.postprocess(self.db)
        names = sorted(p.name for p in self.media.rglob('*') if p.is_file())
        self.assertEqual(len(names), 2, names)
        self.assertTrue(any(n.endswith('.mp4') for n in names) and any(n.endswith('.de.srt') for n in names), names)
        self.assertFalse(self.dl.exists())                      # nichts bleibt im Downloadordner zurück

    def test_repair_of_job_recorded_with_subtitle(self):
        """Alt-Zustand: srt wurde als Datei vermerkt und verschoben, das Video liegt noch im Downloadordner."""
        (self.dl / 'ep.mp4').write_bytes(b'v')
        wrong = self.media / 'Big Show' / 'Season 01' / 'Big Show-S01E02.srt'
        wrong.parent.mkdir(parents=True)
        wrong.write_bytes(b's')
        self.db.execute("UPDATE jobs SET status='done', file=?, media_file=? WHERE id=?",
                        (str(self.dl / 'ep.de.srt'), str(wrong), self.jid))
        self.db.commit()
        with patch.object(self.m, 'log'):
            self.m.postprocess(self.db)
        row = self.db.execute('SELECT file, media_file FROM jobs WHERE id=?', (self.jid,)).fetchone()
        self.assertTrue(row['media_file'].endswith('.mp4'), row['media_file'])
        self.assertTrue(os.path.exists(row['media_file']))
        self.assertFalse((self.dl / 'ep.mp4').exists())


if __name__ == '__main__':
    unittest.main()
