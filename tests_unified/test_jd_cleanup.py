"""Finished entries of jobs that are in the library are removed from the JD download list."""
import json
import unittest
from pathlib import Path

from media_watcher import db
from tests_unified import test_core_services as core


class CleanupTest(unittest.TestCase):
    setUp = core.CoreServicesTest.setUp
    app = core.CoreServicesTest.app

    def seed(self):
        app = self.app(); app.add_series('aw', 'same')
        job = app.list_jobs()[0]['id']
        for other in app.list_jobs()[1:]:
            app.skip_job(other['id'])
        self.job = job
        self.jd.links = [dict({'uuid': u, 'name': 'f%d' % u, 'finished': True, 'enabled': True}, **extra) for u, extra in
                         ((71, {}), (72, {'finished': False, 'enabled': False}), (99, {}))]  # 99 was added by the user
        return app

    def state(self, app, status='done', media_file='/library/e.mkv', move_error=None):
        with app.connection() as c, db.transaction(c):
            c.execute('UPDATE jobs SET status=?,media_file=?,move_error=?,link_uuids=? WHERE id=?',
                      (status, media_file, move_error, json.dumps([71, 72]), self.job))

    def uuids(self):
        return sorted(l['uuid'] for l in self.jd.links)

    def test_entries_of_a_filed_job_are_removed_and_foreign_ones_stay(self):
        app = self.seed(); self.state(app)
        app.tick()
        self.assertEqual(self.uuids(), [99])

    def test_entries_stay_while_they_may_still_be_needed(self):
        for state in (dict(media_file=None), dict(move_error='move failed'), dict(status='failed', media_file=None)):
            with self.subTest(state):
                self.setUp(); app = self.seed(); self.state(app, **state)
                app.tick()
                self.assertEqual(self.uuids(), [71, 72, 99])

    def test_a_running_link_and_a_link_shared_with_an_unfiled_job_stay(self):
        app = self.seed(); self.state(app)
        self.jd.links[0]['running'] = True
        other = app.list_jobs()[1]['id']
        with app.connection() as c, db.transaction(c):
            c.execute('UPDATE jobs SET link_uuids=? WHERE id=?', ('[72]', other))
        app.tick()
        self.assertEqual(self.uuids(), [71, 72, 99])

    def test_a_link_known_only_through_the_group_is_removed_too(self):
        app = self.seed(); self.state(app)
        self.jd.links.append({'uuid': 73, 'name': 'old mirror', 'enabled': False})
        with app.connection() as c, db.transaction(c):
            c.execute("INSERT INTO download_groups(provider_id,job_id,group_key,package,created,since) VALUES('aw',?,'k','p',0,0)", (self.job,))
            gid = c.execute('SELECT last_insert_rowid()').fetchone()[0]
            c.execute("INSERT INTO download_links(uuid,group_id,name,lang,priority) VALUES(73,?,'old mirror','de',0)", (gid,))
        app.tick()
        self.assertEqual(self.uuids(), [99])


if __name__ == '__main__':
    unittest.main()
