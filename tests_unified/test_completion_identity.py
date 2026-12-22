import json,tempfile,unittest
from pathlib import Path
from media_watcher import config,db,media
from media_watcher.services import Application
from tests_unified import test_core_services as fixtures

class Provider:
    def normalize_series(self,value): return value
    def get_series(self,slug,languages):
        return {'slug':slug,'title':'The Last O.G.','seasons':[4],'episodes':[
            {'url':f'/serie/{slug}/4/2','season':4,'episode':2,'title':'Test episode','kind':'episode','languages':{'de':'fixture-language'}}]}
    def get_links(self,episode,lang): return [{'url':'https://fixture.invalid/video','hoster':'fixture','lang':lang}]

class CompletionIdentityTest(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup);self.root=Path(self.tmp.name)
        cfg=config.load({'MW_CONFIG':str(self.root/'absent'),'MW_DB':str(self.root/'shared.db')})
        self.jd=fixtures.JD();self.app=Application(cfg,providers={'bs':Provider()},jd=self.jd,clock=lambda:100000)
        self.sid=self.app.add_series('bs','The-Last-O-G');self.app.set_series(self.sid,handle='LastOG')
        self.job=self.app.list_jobs()[0]
        with self.app.connection() as c,db.transaction(c):
            c.execute("UPDATE jobs SET status='queued',package='own-package',link_uuids='[1]',queued_at=99990 WHERE id=?",(self.job['id'],))
        self.jd.links=[dict(uuid=1,name='opaque-current.mp4',package='own-package',enabled=False,running=False)]
    def historical(self,name,package='foreign-package',create=True):
        if create: (self.root/name).write_bytes(b'finished fixture')
        link=dict(uuid=99,name=name,package=package,finished=True,enabled=True,saveTo=str(self.root),bytesTotal=20)
        self.jd.links.append(link);return link
    def test_foreign_last_man_on_earth_existing_file_is_not_adopted(self):
        other=self.root/'The.Last.Man.On.Earth.S04E02.German.Dubbed.720p.AmazonHD.h264-GDR.mp4'
        self.historical(other.name)
        self.app.tick();actual=self.app.list_jobs()[0]
        self.assertNotEqual(actual['status'],'done');self.assertEqual(other.read_bytes(),b'finished fixture')
        self.assertTrue(any(l['uuid']==99 for l in self.jd.links))
    def test_foreign_missing_history_file_is_not_adopted(self):
        self.historical('The.Last.Man.On.Earth.S04E02.German.Dubbed.720p.AmazonHD.h264-GDR.mp4',create=False)
        self.app.tick();self.assertNotEqual(self.app.list_jobs()[0]['status'],'done')
    def test_own_finished_missing_file_is_not_completed_or_removed(self):
        self.jd.links=[dict(uuid=1,name='LastOG.S04E02.mp4',package='own-package',finished=True,enabled=True,saveTo=str(self.root),bytesTotal=20)]
        self.app.tick();actual=self.app.list_jobs()[0]
        self.assertEqual(actual['status'],'queued');self.assertIsNotNone(actual['error']);self.assertEqual(self.jd.adds,0)
        self.assertEqual([l['uuid'] for l in self.jd.links],[1])
    def test_own_finished_zero_length_file_is_not_completed(self):
        (self.root/'LastOG.S04E02.mp4').touch()
        self.jd.links=[dict(uuid=1,name='LastOG.S04E02.mp4',package='own-package',finished=True,enabled=True,saveTo=str(self.root),bytesTotal=20)]
        self.app.tick();self.assertEqual(self.app.list_jobs()[0]['status'],'queued')
    def test_own_finished_real_file_completes(self):
        (self.root/'opaque-owned.mp4').write_bytes(b'own fixture')
        self.jd.links=[dict(uuid=1,name='opaque-owned.mp4',package='own-package',finished=True,enabled=True,saveTo=str(self.root),bytesTotal=20)]
        self.app.tick();actual=self.app.list_jobs()[0]
        self.assertEqual(actual['status'],'done');self.assertEqual(actual['file'],str(self.root/'opaque-owned.mp4'));self.assertEqual(self.jd.adds,0)
    def test_strict_same_series_episode_language_existing_history_can_be_adopted(self):
        file=self.root/'LastOG-S04E02-Test.GerDub.mp4';self.historical(file.name)
        self.app.tick();actual=self.app.list_jobs()[0]
        self.assertEqual(actual['status'],'done');self.assertEqual(actual['file'],str(file))
    def test_other_language_history_is_not_adopted(self):
        self.historical('LastOG-S04E02-Test.GerSub.mp4')
        self.app.tick();self.assertNotEqual(self.app.list_jobs()[0]['status'],'done')
    def test_unknown_language_history_is_not_adopted(self):
        self.historical('LastOG-S04E02-Test.mp4')
        self.app.tick();self.assertNotEqual(self.app.list_jobs()[0]['status'],'done')
    def test_explicit_wrong_episode_in_own_finished_filename_is_not_completed(self):
        file=self.root/'The.Last.O.G.S03E09.GerDub.mp4';file.write_bytes(b'wrong episode fixture')
        self.jd.links=[dict(uuid=1,name=file.name,package='own-package',finished=True,enabled=True,saveTo=str(self.root),bytesTotal=20)]
        self.app.tick();actual=self.app.list_jobs()[0]
        self.assertEqual(actual['status'],'queued');self.assertIsNotNone(actual['error']);self.assertTrue(file.is_file())
    def test_existing_file_claimed_by_another_job_is_not_adopted(self):
        file=self.root/'LastOG-S04E02-Test.GerDub.mp4';self.historical(file.name)
        other=self.app.add_series('bs','Different-Series')
        with self.app.connection() as c,db.transaction(c):
            c.execute("UPDATE jobs SET status='done',file=? WHERE episode_id IN (SELECT id FROM episodes WHERE series_id=?)",(str(file),other))
        self.app.tick();actual=next(j for j in self.app.list_jobs() if j['id']==self.job['id'])
        self.assertEqual(actual['status'],'queued');self.assertIsNotNone(actual['error']);self.assertTrue(file.is_file())
    def test_startup_empty_snapshot_preserves_reservation_until_links_reappear(self):
        self.jd.links=[]
        self.app.tick();actual=self.app.list_jobs()[0]
        self.assertEqual(actual['status'],'queued');self.assertEqual(json.loads(actual['link_uuids']),[1])
        self.assertIsNotNone(actual['error']);self.assertEqual(self.jd.adds,0)
        file=self.root/'opaque-owned.mp4';file.write_bytes(b'owned finished fixture')
        self.jd.links=[dict(uuid=1,name=file.name,package='own-package',finished=True,enabled=True,saveTo=str(self.root),bytesTotal=20)]
        self.app.tick();self.assertEqual(self.app.list_jobs()[0]['status'],'done');self.assertEqual(self.jd.adds,0)
    def test_same_package_missing_unowned_file_is_not_adopted(self):
        self.historical('opaque.mp4',package='own-package',create=False)
        self.app.tick();self.assertEqual(self.app.list_jobs()[0]['status'],'queued')

if __name__=='__main__': unittest.main()
