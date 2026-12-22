import tempfile,unittest
from pathlib import Path
from media_watcher import config,db,media
from media_watcher.services import Application
from tests_unified import test_core_services as fixtures

class Source:
    def __init__(self): self.calls=0;self.episodes:tuple[int,...]=(9,)
    def normalize_series(self,value): return value
    def get_series(self,slug,languages):
        return {'slug':slug,'title':'The Last O.G.','seasons':[3],'episodes':[
            {'url':f'/serie/{slug}/3/{number}','season':3,'episode':number,'title':'Der Schlüssel zum Glück','kind':'episode','languages':{'de':'fixture-language'}} for number in self.episodes]}
    def get_links(self,job,lang):
        self.calls+=1
        return [{'url':'https://fixture.invalid/video','hoster':'fixture','lang':lang}]

class InventorySubmissionTest(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup);self.root=Path(self.tmp.name)
        self.cfg=config.load({'MW_CONFIG':str(self.root/'absent'),'MW_DB':str(self.root/'shared.db')})
        self.source=Source();self.jd=fixtures.JD()
        self.app=Application(self.cfg,providers={'bs':self.source},jd=self.jd,clock=lambda:100000)
        sid=self.app.add_series('bs','The-Last-O-G');self.app.set_series(sid,handle='LastOG')
        self.library=self.root/'library';self.library.mkdir()
        self.app.update_settings('bs',{'media_dir':str(self.library)})
    def job(self): return self.app.list_jobs()[0]
    def put_existing(self):
        path=Path(media.target(self.job(),self.app.get_settings(False)['providers']['bs'],'.mp4'))
        path.parent.mkdir(parents=True,exist_ok=True);path.write_bytes(b'existing library fixture');return path
    def test_existing_library_episode_is_adopted_before_provider_and_jd_add(self):
        path=self.put_existing();before=path.read_bytes()
        self.app.tick();actual=self.job()
        self.assertEqual(self.source.calls,0);self.assertEqual(self.jd.adds,0)
        self.assertEqual(actual['status'],'done');self.assertEqual(actual['media_file'],str(path))
        self.assertIsNone(actual['submission_token']);self.assertIsNone(actual['queued_at']);self.assertEqual(path.read_bytes(),before)

    def test_missing_episode_still_submits(self):
        result=self.app.tick()
        self.assertEqual(result['state'],'submitted');self.assertEqual(self.source.calls,1);self.assertEqual(self.jd.adds,1)
    def test_unknown_language_alternate_blocks_without_requests(self):
        path=self.put_existing();alternate=path.with_name('LastOG-S03E09-unknown.mp4');path.rename(alternate)
        result=self.app.tick()
        self.assertEqual(result['state'],'media_conflict');self.assertEqual(self.job()['status'],'failed')
        self.assertIn('episode_conflict',self.job()['error']);self.assertEqual(self.source.calls,0);self.assertEqual(self.jd.adds,0)
        self.assertTrue(alternate.is_file())
    def test_unavailable_library_blocks_without_requests(self):
        self.library.rmdir();self.app.tick()
        self.assertEqual(self.job()['status'],'failed');self.assertEqual(self.source.calls,0);self.assertEqual(self.jd.adds,0)
    def test_file_owned_by_another_job_is_not_adopted(self):
        path=self.put_existing();sid=self.app.add_series('bs','Other-Series')
        with self.app.connection() as c,db.transaction(c):
            c.execute("UPDATE jobs SET status='done',media_file=? WHERE episode_id IN (SELECT id FROM episodes WHERE series_id=?)",(str(path),sid))
        self.app.tick();actual=self.job()
        self.assertEqual(actual['status'],'failed');self.assertIn('file_owned_elsewhere',actual['error'])
        self.assertEqual(self.source.calls,0);self.assertEqual(self.jd.adds,0);self.assertTrue(path.is_file())
    def test_adopted_library_file_survives_application_restart_without_submission(self):
        path=self.put_existing();self.app.tick()
        self.app=Application(self.cfg,providers={'bs':self.source},jd=self.jd,clock=lambda:100001)
        self.app.tick();self.assertEqual(self.job()['media_file'],str(path));self.assertEqual(self.source.calls,0);self.assertEqual(self.jd.adds,0)
    def test_mixed_cutover_preserves_history_and_only_downloads_missing_episode(self):
        import copy
        existing=self.put_existing();existing_bytes=existing.read_bytes()
        self.source.episodes=(8,9,10);self.app.sync_series(self.job()['series_id'])
        byepisode={j['episode']:j for j in self.app.list_jobs()}
        own=self.root/'opaque-restored.mp4';own.write_bytes(b'old queued completed fixture')
        foreign=self.root/'The.Last.Man.On.Earth.S03E10.German.Dubbed.mp4';foreign.write_bytes(b'foreign fixture untouched')
        with self.app.connection() as c,db.transaction(c):
            c.execute("UPDATE jobs SET status='queued',package='legacy',link_uuids='[10]',queued_at=1 WHERE id=?",(byepisode[8]['id'],))
            for number in range(100,141):
                e=c.execute("INSERT INTO episodes(series_id,url,season,episode,first_seen) VALUES(?, 'fixture',3,?,1)",(self.job()['series_id'],number)).lastrowid
                c.execute("INSERT INTO jobs(episode_id,lang,status,created_at,done_at) VALUES(?,'de','done',1,20)",(e,))
        before=[j for j in self.app.list_jobs() if j['episode']>=100]
        self.jd.links=[dict(uuid=10,name=own.name,package='legacy',saveTo=str(self.root),finished=True,enabled=True,bytesTotal=20),
                       dict(uuid=99,name=foreign.name,package='foreign',saveTo=str(self.root),finished=True,enabled=True,bytesTotal=20)]
        foreign_link=copy.deepcopy(self.jd.links[1])
        self.assertEqual(self.app.tick()['state'],'existing_media')
        self.assertEqual(self.source.calls,0);self.assertEqual(self.jd.adds,0)
        self.assertTrue(all(j['status']=='done' for j in self.app.list_jobs() if j['episode'] in (8,9)))
        original=self.jd.add
        def preserve_history(urls,package,token,download_dir=None):
            previous=list(self.jd.links);created=original(urls,package,token,download_dir);self.jd.links=previous+created;return created
        self.jd.add=preserve_history
        self.app=Application(self.cfg,providers={'bs':self.source},jd=self.jd,clock=lambda:100001)
        result=self.app.tick();self.assertEqual(result['job_id'],byepisode[10]['id'])
        self.assertEqual(self.source.calls,1);self.assertEqual(self.jd.adds,1)
        fresh=self.root/'LastOG-S03E10.GerDub.mp4';fresh.write_bytes(b'new correct video fixture')
        self.jd.links[-1].update(name=fresh.name,saveTo=str(self.root),finished=True,running=False)
        self.app.tick();self.app.media_tick()
        self.assertEqual([j for j in self.app.list_jobs() if j['episode']>=100],before)
        self.assertEqual(existing.read_bytes(),existing_bytes);self.assertEqual(foreign.read_bytes(),b'foreign fixture untouched')
        self.assertEqual(next(l for l in self.jd.links if l['uuid']==99),foreign_link)
        self.assertEqual(self.jd.adds,1)

if __name__=='__main__': unittest.main()
