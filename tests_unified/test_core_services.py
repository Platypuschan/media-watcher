import json
import tempfile
from contextlib import closing
import unittest
from pathlib import Path
from media_watcher import config, db


class Provider:
    def __init__(self, name): self.id = name
    def normalize_series(self, value): return value
    def get_series(self, slug, languages):
        return {'slug':slug,'title':'Example Show','seasons':[1], 'episodes':[
            {'url':'http://source/1','season':1,'episode':1,'title':'Pilot','kind':'episode','languages':{'de':'deutsch'}},
            {'url':'http://source/2','season':1,'episode':2,'title':'Next','kind':'episode','languages':{'de':'deutsch'}},
            {'url':'http://source/movie','season':0,'episode':1,'title':'Film','kind':'movie','languages':{'de':'deutsch'}}]}
    def get_links(self, episode, lang):
        return [{'url':'http://host/video','hoster':'Host','lang':lang}]


class JD:
    def __init__(self): self.links=[]; self.adds=0; self.enabled=[]; self.ambiguous=False; self.state='RUNNING'
    def controller_state(self):
        if isinstance(self.state,Exception): raise self.state
        return self.state
    def snapshot(self): return list(self.links)
    def add(self, urls, package, token, download_dir=None):
        self.adds += 1
        self.links=[{'uuid':self.adds,'name':'Example.Show.S01E01.mkv','package':package,'comment':token,'enabled':True,'running':True,'bytesLoaded':0}]
        if self.ambiguous: raise TimeoutError()
        return list(self.links)
    def set_enabled(self, uuids, enabled):
        self.enabled.append((uuids,enabled))
        for l in self.links:
            if l['uuid'] in uuids: l['enabled']=enabled
    def remove(self, uuids): self.links=[l for l in self.links if l['uuid'] not in uuids]
    def start(self): pass


class CoreServicesTest(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.cfg=config.load({'MW_CONFIG':str(Path(self.tmp.name)/'absent'),'MW_DB':str(Path(self.tmp.name)/'shared.db')})
        self.jd=JD(); self.now=1000
    def app(self):
        from media_watcher.services import Application
        return Application(self.cfg, providers={p:Provider(p) for p in ('aw','bs')},jd=self.jd,clock=lambda:self.now)
    def test_bs_captcha_placeholder_is_definitive_failure_not_ambiguous(self):
        app=self.app(); app.add_series('bs','same')
        original=self.jd.add
        def add(*args):
            links=original(*args)
            links[0].update(host='linkcrawlerretry',name='Wrong Captcha!Host',running=False)
            return links
        self.jd.add=add
        app.tick()
        self.assertEqual(app.list_jobs()[0]['status'],'new')
        self.assertEqual(app.list_jobs()[0]['attempts'],1)
        self.assertEqual(self.jd.links,[])

    def test_legacy_terminal_status_releases_slot(self):
        app=self.app(); app.add_series('aw','same'); app.tick()
        self.jd.links[0].update(status='CRC fehlgeschlagen',running=False)
        app.tick()
        self.assertEqual(app.list_jobs()[0]['attempts'],1)

    def test_normal_wait_is_not_a_hoster_problem_and_link_deadline_is_legacy(self):
        app=self.app(); app.add_series('aw','same'); app.tick()
        self.assertEqual(app.get_settings(False)['providers']['aw']['max_link_minutes'],120)
        self.jd.links[0].update(status='Waiting 30s',running=False)
        app.tick(); self.now+=61; app.tick()
        self.assertEqual(app.list_jobs()[0]['status'],'queued')
        with closing(db.connect(app.db_path)) as c:
            self.assertEqual(c.execute('SELECT problem FROM download_groups').fetchone()[0],'null')

    def test_foreign_enabled_waiting_link_blocks_even_when_controller_idle(self):
        app=self.app(); app.add_series('aw','same')
        self.jd.state='IDLE'
        self.jd.links=[dict(uuid=900,name='Other.Show.mkv',enabled=True)]
        self.assertEqual(app.tick()['state'],'jd_busy')
        self.assertEqual(self.jd.adds,0)
        self.assertEqual(app.list_jobs()[0]['status'],'new')

    def test_foreign_running_download_blocks_new_submission(self):
        app=self.app(); app.add_series('aw','same')
        self.jd.links=[dict(uuid=900,name='Other.Show.mkv',enabled=True,running=True)]
        app.tick()
        self.assertEqual(self.jd.adds,0)
        self.assertEqual(app.list_jobs()[0]['status'],'new')

    def test_bs_hoster_rotation_preserves_attempt_strategy(self):
        app=self.app(); app.add_series('bs','same')
        app.update_settings('bs',{'hosters_per_try':1})
        app.providers['bs'].get_links=lambda *args: [dict(url='http://one',hoster='one'),dict(url='http://two',hoster='two')]
        observed=[]; original=self.jd.add
        self.jd.add=lambda urls,*args: (observed.append(urls),original(urls,*args))[1]
        with closing(db.connect(app.db_path)) as c, db.transaction(c): c.execute('UPDATE jobs SET attempts=1 WHERE id=1');c.execute("UPDATE jobs SET status='skipped' WHERE id=2")
        app.tick()
        self.assertEqual(observed,[['http://two']])

    def test_api_rows_include_source_identity(self):
        app=self.app(); sid=app.add_series('aw','same')
        self.assertEqual(app.list_jobs()[0]['source_slug'],'same')
        self.assertEqual(app.list_jobs()[0]['title'],'Example Show')
        self.assertEqual(app.list_series()[0]['source_slug'],'same')
        self.assertEqual(app.get_series(sid)['source_slug'],'same')

    def test_async_disable_waits_for_stop_then_uses_fallback_after_restart(self):
        app=self.app(); app.add_series('aw','same'); app.tick()
        first=self.jd.links[0]; first.update(status='File not found',running=True)
        second=dict(first,uuid=99,enabled=False,running=False,status='')
        self.jd.links.append(second)
        with closing(db.connect(app.db_path)) as c, db.transaction(c):
            c.execute('INSERT INTO download_links(uuid,group_id,name,priority) SELECT 99,id,\'fallback.mkv\',1 FROM download_groups')
            c.execute("UPDATE jobs SET link_uuids='[1,99]' WHERE id=1")
        app.tick()
        self.assertFalse(second['enabled'])
        first['running']=False
        self.app().tick()
        self.assertTrue(second['enabled'])
        self.assertEqual(self.jd.adds,1)

    def test_imported_unassociated_group_is_adopted_not_recreated(self):
        app=self.app(); app.add_series('aw','same')
        with closing(db.connect(app.db_path)) as c, db.transaction(c):
            c.execute("UPDATE jobs SET status='queued',queued_at=1000,link_uuids='[77]' WHERE id=1")
            c.execute("INSERT INTO download_groups(id,provider_id,group_key,active_uuid,created,since,tried) VALUES(20,'aw','legacy',77,900,900,'[66]')")
            c.execute("INSERT INTO download_links(uuid,group_id,name) VALUES(77,20,'video.mkv')")
        self.jd.links=[dict(uuid=77,name='video.mkv',enabled=True,running=True,bytesLoaded=1)]
        app.tick()
        self.assertEqual(self.jd.adds,0)
        with closing(db.connect(app.db_path)) as c:
            self.assertEqual(c.execute('SELECT count(*) FROM download_groups').fetchone()[0],1)
            self.assertEqual(c.execute('SELECT job_id FROM download_groups').fetchone()[0],1)

    def test_manual_disable_does_not_consume_attempt(self):
        app=self.app(); app.add_series('aw','same'); app.tick()
        self.jd.links[0].update(enabled=False,running=False)
        app.tick()
        self.assertEqual(app.list_jobs()[0]['status'],'queued')
        self.assertEqual(app.list_jobs()[0]['attempts'],0)

    def test_source_and_jd_calls_do_not_hold_writer_transaction(self):
        app=self.app()
        def can_write():
            with closing(db.connect(app.db_path)) as c, db.transaction(c):
                c.execute("INSERT OR REPLACE INTO meta VALUES('probe','ok')")
        provider=app.providers['aw']; original=provider.get_series
        provider.get_series=lambda *args: (can_write(),original(*args))[1]
        original_links=provider.get_links
        provider.get_links=lambda *args: (can_write(),original_links(*args))[1]
        app.add_series('aw','same'); app.tick(); app.sync_all()
        self.assertEqual(self.jd.adds,1)

    def test_restart_reconciles_grabber_before_marking_queued(self):
        app=self.app(); app.add_series('aw','same'); self.jd.ambiguous=True; app.tick()
        self.jd.links[0]['_grabber']=True
        activated=[]
        def activate(links):
            activated.extend(links)
            for link in links: link['_grabber']=False
            return links
        self.jd.activate=activate
        self.app().tick()
        self.assertTrue(activated)
        self.assertEqual(self.jd.adds,1)
        self.assertEqual(app.list_jobs()[0]['status'],'queued')

    def test_scoped_add_sync_settings_and_input_allowlists(self):
        app=self.app()
        a=app.add_series('aw','same'); b=app.add_series('bs','same')
        self.assertNotEqual(a,b); self.assertEqual(len(app.list_jobs()),4)
        app.sync_all(); self.assertEqual(len(app.list_jobs()),4)
        app.update_settings('aw',{'jellyfin_api_key':'secret','retry_minutes':7})
        self.assertEqual(app.get_settings()['providers']['aw']['jellyfin_api_key'],'***')
        self.assertEqual(app.get_settings()['providers']['bs']['retry_minutes'],30)
        with self.assertRaises(ValueError): app.update_settings('global',{'db':'evil'})
        with self.assertRaises(ValueError): app.set_series(a,title='x')
        app.set_series(a,languages=['en']); self.assertEqual(len(app.list_jobs('aw')),0)
        app.remove_series(b); self.assertEqual(len(app.list_series()),1)

    def test_ambiguous_submission_is_reconciled_without_double_add(self):
        app=self.app(); app.add_series('aw','same'); app.add_series('bs','same')
        self.jd.ambiguous=True
        app.tick()
        self.assertEqual(app.list_jobs()[0]['status'],'submitting')
        token=app.list_jobs()[0]['submission_token']; self.assertTrue(token)
        app=self.app(); app.tick()
        self.assertEqual(self.jd.adds,1); self.assertEqual(app.list_jobs()[0]['status'],'queued')
        self.jd.links[0].update(finished=True,saveTo=self.tmp.name)
        Path(self.tmp.name,'Example.Show.S01E01.mkv').write_bytes(b'video')
        self.jd.ambiguous=False; app.tick()
        queued=[j for j in app.list_jobs() if j['status']=='queued']
        self.assertEqual(queued[0]['provider_id'],'bs')
        self.assertEqual(self.jd.adds,2)

    def test_exhaustion_releases_slot_and_persists_retry_round(self):
        app=self.app(); app.add_series('aw','same')
        app.update_settings('aw',{'max_attempts':1,'max_rounds':2,'defer_hours':1})
        app.tick(); self.jd.links[0].update(status='File not found',running=False)
        app.tick()
        j=app.list_jobs()[0]
        self.assertEqual((j['status'],j['attempts'],j['rounds']),('new',0,1))
        self.assertEqual(j['next_try'],4600)
        self.assertEqual(self.jd.adds,2)
        with closing(db.connect(app.db_path)) as c:
            self.assertEqual(c.execute('select exhausted from download_groups order by id limit 1').fetchone()[0],1)

    def _waiting_with_fallback(self):
        app=self.app(); app.add_series('aw','same'); app.tick()
        first=self.jd.links[0]; first.update(status='Waiting for free slot',running=False)
        second=dict(first,uuid=99,enabled=False,running=False,status='')
        self.jd.links.append(second)
        with closing(db.connect(app.db_path)) as c, db.transaction(c):
            c.execute('INSERT INTO download_links(uuid,group_id,name,priority) SELECT 99,id,\'fallback.mkv\',1 FROM download_groups')
            c.execute("UPDATE jobs SET link_uuids='[1,99]' WHERE id=1")
        return app,first,second

    def test_enabled_waiting_link_without_byte_progress_stalls_independent_of_running(self):
        app,first,second=self._waiting_with_fallback()
        app.tick(); self.assertTrue(first['enabled']); self.assertFalse(second['enabled'])
        self.now+=181; app.tick()
        self.assertFalse(first['enabled']); self.assertTrue(second['enabled'])
        self.assertEqual(self.jd.adds,1)

    def test_byte_progress_resets_independent_stall_timer(self):
        app,first,second=self._waiting_with_fallback()
        app.tick(); self.now+=120; first['bytesLoaded']=10; app.tick()
        self.now+=120; app.tick()
        self.assertTrue(first['enabled']); self.assertFalse(second['enabled'])

    def test_paused_or_stopped_controller_is_not_a_link_stall_and_restarts_the_timer(self):
        app,first,second=self._waiting_with_fallback()
        for state in ('PAUSE','STOPPED','IDLE',RuntimeError('jd down')):
            self.jd.state=state; app.tick(); self.now+=1500; app.tick()
            self.assertTrue(first['enabled'],state)
        self.jd.state='RUNNING'; app.tick()
        self.assertTrue(first['enabled'])
        self.now+=181; app.tick()
        self.assertFalse(first['enabled']); self.assertTrue(second['enabled'])

    def _plugin_defect_falls_back(self,text):
        # Observed on the NAS: after the only enabled link hit PLUGIN_DEFECT, JD stopped its
        # controller and reported this exact text. Without recognising it, the stall timer was
        # reset on every tick and the job hung until max_job_minutes.
        app,first,second=self._waiting_with_fallback()
        first.update(status=text,running=False); self.jd.state='STOPPED'
        app.tick()
        self.assertFalse(first['enabled']); self.assertTrue(second['enabled'])

    def test_jd_plugin_defect_status_falls_back_even_when_controller_stopped_itself(self):
        self._plugin_defect_falls_back('Try restarting this link (plugin outdated?)')

    def test_jd_plugin_outdated_status_falls_back(self): self._plugin_defect_falls_back('Plugin outdated')

    def test_jd_plugin_defect_text_falls_back(self): self._plugin_defect_falls_back('Plugin defect')

    def test_unrelated_status_text_is_not_treated_as_failure(self):
        app,first,second=self._waiting_with_fallback()
        first.update(status='Restarting in 5 seconds',running=False)
        app.tick()
        self.assertTrue(first['enabled']); self.assertFalse(second['enabled'])

    def _ambiguous_two_providers(self,applied):
        app=self.app(); app.add_series('aw','same'); app.add_series('bs','same')
        if applied: self.jd.ambiguous=True
        else:
            def add(*args): self.jd.adds+=1; raise TimeoutError()
            self.jd.add=add
        app.tick()
        self.assertEqual(app.list_jobs()[0]['status'],'submitting')
        return app

    def test_observed_token_can_be_explicitly_skipped_after_checked_removal_and_unblocks_other_provider(self):
        app=self._ambiguous_two_providers(True)
        self.assertEqual(self.jd.adds,1)
        app.resolve_submission(1,'skip')
        self.assertEqual(app.list_jobs()[0]['status'],'skipped')
        self.assertNotIn('mw-',str(self.jd.links))
        app.tick(); self.assertEqual(self.jd.adds,2)
        self.assertEqual([j['provider_id'] for j in app.list_jobs(status='queued') or app.list_jobs(status='submitting')],['bs'])

    def test_unobserved_token_requires_explicit_acknowledgement_then_late_link_is_purged_not_adopted(self):
        app=self._ambiguous_two_providers(False)
        with self.assertRaises(ValueError): app.resolve_submission(1,'skip')
        self.assertEqual(app.list_jobs()[0]['status'],'submitting')
        app.resolve_submission(1,'skip',acknowledge_unobserved=True)
        self.assertEqual(app.list_jobs()[0]['status'],'skipped')
        token=[j for j in app.list_jobs()][0]['submission_token']
        late=[{'uuid':500,'name':'x.mkv','package':'Example Show [%s]'%token,'comment':token,'enabled':True,'running':True}]
        self.jd.links=late
        app.tick()
        self.assertEqual(self.jd.links,[]); self.assertEqual(app.list_jobs()[0]['status'],'skipped')
        self.assertNotIn(500,[u for j in app.list_jobs() for u in json.loads(j['link_uuids'] or '[]')])

    def test_late_observed_token_is_adopted_without_second_add(self):
        app=self._ambiguous_two_providers(False)
        token=app.list_jobs()[0]['submission_token']
        self.jd.links=[{'uuid':7,'name':'v.mkv','package':'P [%s]'%token,'comment':token,'enabled':True,'running':True}]
        app.tick()
        self.assertEqual(app.list_jobs()[0]['status'],'queued'); self.assertEqual(self.jd.adds,1)

    def test_unobserved_retry_after_acknowledgement_makes_job_new_without_tokens(self):
        app=self._ambiguous_two_providers(False)
        app.resolve_submission(1,'retry',acknowledge_unobserved=True)
        j=app.list_jobs()[0]; self.assertEqual((j['status'],j['submission_token'],j['link_uuids']),('new',None,None))

    def test_resolution_keeps_reservation_when_removal_is_not_confirmed(self):
        app=self._ambiguous_two_providers(True)
        self.jd.remove=lambda ids: None
        with self.assertRaises(RuntimeError): app.resolve_submission(1,'skip')
        self.assertEqual(app.list_jobs()[0]['status'],'submitting')
        self.jd.remove=lambda ids: (_ for _ in ()).throw(TimeoutError())
        with self.assertRaises(RuntimeError): app.resolve_submission(1,'skip')
        self.assertEqual(app.list_jobs()[0]['status'],'submitting')

    def test_resolution_keeps_reservation_when_snapshot_unavailable_or_submit_running_or_job_not_submitting(self):
        app=self._ambiguous_two_providers(False)
        original=self.jd.snapshot; self.jd.snapshot=lambda: (_ for _ in ()).throw(TimeoutError())
        with self.assertRaises(RuntimeError): app.resolve_submission(1,'skip',acknowledge_unobserved=True)
        self.jd.snapshot=original
        app._tick_lock.acquire()
        try:
            with self.assertRaises(RuntimeError): app.resolve_submission(1,'skip',acknowledge_unobserved=True,timeout=0)
        finally: app._tick_lock.release()
        self.assertEqual(app.list_jobs()[0]['status'],'submitting')
        with self.assertRaises(ValueError): app.resolve_submission(2,'skip',acknowledge_unobserved=True)
        with self.assertRaises(ValueError): app.resolve_submission(1,'nonsense',acknowledge_unobserved=True)

    def test_definitive_pre_send_refusal_releases_reservation_without_attempt(self):
        from media_watcher.jd import NotSent
        app=self.app(); app.add_series('aw','same')
        self.jd.add=lambda *a: (_ for _ in ()).throw(NotSent('refused'))
        app.tick()
        j=app.list_jobs()[0]
        self.assertEqual((j['status'],j['attempts'],j['submission_token']),('new',0,None))
        self.assertGreater(j['next_try'],self.now)

    def test_empty_add_result_stays_ambiguous_and_marked(self):
        app=self.app(); app.add_series('aw','same'); self.jd.add=lambda *a: []
        app.tick()
        j=app.list_jobs()[0]; self.assertEqual(j['status'],'submitting'); self.assertIn('ambiguous',j['error'])

    def test_move_finished_video_and_sidecar(self):
        app=self.app(); app.add_series('aw','same'); app.tick()
        root=Path(self.tmp.name); video=root/'Example.Show.S01E01.mkv'; video.write_bytes(b'video')
        video.with_suffix('.de.srt').write_text('subtitle')
        self.jd.links[0].update(finished=True,saveTo=str(root))
        app.tick(); app.update_settings('aw',{'media_dir':str(root/'library')}); app.media_tick()
        j=app.list_jobs()[0]
        self.assertEqual(Path(j['media_file']).read_bytes(),b'video')
        self.assertTrue(Path(j['media_file']).with_suffix('.de.srt').exists())
        self.assertFalse(video.exists())

    def _moved_job(self):
        app=self.app(); app.add_series('aw','same')
        for other in app.list_jobs()[1:]: app.skip_job(other['id'])  # keep the single JD slot for this episode
        app.tick()
        root=Path(self.tmp.name); video=root/'Example.Show.S01E01.mkv'; video.write_bytes(b'broken')
        self.jd.links[0].update(finished=True,saveTo=str(root))
        app.tick(); app.update_settings('aw',{'media_dir':str(root/'library')}); app.media_tick()
        return app,app.list_jobs()[0],video

    def test_retry_after_deleting_a_library_file_downloads_and_moves_it_again(self):
        app,job,video=self._moved_job()
        library=Path(job['media_file']); library.unlink(); self.jd.links=[]
        app.retry_job(job['id'])
        app.tick()
        self.assertEqual(self.jd.adds,2)
        video.write_bytes(b'fresh')
        self.jd.links[0].update(finished=True,saveTo=str(video.parent))
        app.tick(); app.media_tick()
        self.assertEqual(library.read_bytes(),b'fresh')
        self.assertFalse(video.exists())

    def test_retry_of_an_episode_still_in_the_library_does_not_download_it_twice(self):
        app,job,_=self._moved_job(); self.jd.links=[]
        app.retry_job(job['id']); app.tick()
        again=app.list_jobs()[0]
        self.assertEqual((again['status'],again['media_file'],self.jd.adds),('done',job['media_file'],1))

    def test_move_failure_without_its_source_is_retried_in_bulk_and_one_with_source_is_not(self):
        app=self.app(); app.add_series('aw','same')
        series=app.list_jobs()[0]['series_id']
        source=Path(self.tmp.name)/'still-there.mkv'; source.write_bytes(b'video')
        first,second=[j['id'] for j in app.list_jobs()][:2]
        with app.connection() as c, db.transaction(c):
            c.execute("UPDATE jobs SET status='done',move_error='x',file=? WHERE id=?",(str(source),first))
            c.execute("UPDATE jobs SET status='done',move_error='x',file=? WHERE id=?",(str(source.with_name('gone.mkv')),second))
        self.assertEqual(app.retry_failed(series),1)
        jobs={j['id']:j for j in app.list_jobs()}
        self.assertEqual((jobs[first]['status'],jobs[first]['move_error']),('done','x'))
        self.assertEqual((jobs[second]['status'],jobs[second]['move_error'],jobs[second]['file']),('new',None,None))
