"""Mirrors that JDownloader collects only after the submission was adopted (slow hoster pages)."""
import unittest

from tests_unified import test_core_services as core


class TwoMirrors(core.Provider):
    def get_links(self, episode, lang):
        return [{'url': 'http://host/first', 'hoster': 'First', 'lang': lang},
                {'url': 'http://host/second', 'hoster': 'Second', 'lang': lang}]


class SlowJD(core.JD):
    """add() only sees the first mirror; the second one shows up in the linkgrabber later."""

    def __init__(self):
        super().__init__(); self.parked = []

    def add(self, urls, package, token, download_dir=None):
        links = super().add(urls, package, token, download_dir)
        self.package, self.token = package, token
        return links

    def late(self, uuid=50, **extra):
        self.links.append(dict({'uuid': uuid, 'name': 'Example.Show.S01E01.mkv', 'package': self.package, 'comment': self.token,
                                'host': 'second', 'enabled': True, '_grabber': True, 'bytesLoaded': 0}, **extra))

    def park(self, links):
        self.parked += [l['uuid'] for l in links]
        for link in self.links:
            if link['uuid'] in self.parked:
                link.update(_grabber=False, enabled=False)


class LateLinkTest(unittest.TestCase):
    setUp = core.CoreServicesTest.setUp

    def start(self):
        from media_watcher.services import Application
        self.jd = SlowJD()
        app = Application(self.cfg, providers={p: TwoMirrors(p) for p in ('aw', 'bs')}, jd=self.jd, clock=lambda: self.now)
        app.add_series('aw', 'same')
        for other in app.list_jobs()[1:]:
            app.skip_job(other['id'])
        app.tick()
        return app

    def fail_first(self):
        self.jd.links[0].update(status='File not found', running=False)

    def test_a_late_mirror_is_parked_and_tried_when_the_first_one_fails(self):
        app = self.start()
        self.jd.late(); app.tick()
        self.assertEqual(self.jd.parked, [50])
        self.fail_first(); self.now += 5; app.tick()
        job = app.list_jobs()[0]
        self.assertEqual((job['status'], job['attempts']), ('queued', 0))
        self.assertIn((([50]), True), [(list(u), e) for u, e in self.jd.enabled])

    def test_job_waits_for_an_outstanding_mirror_before_it_counts_as_exhausted(self):
        app = self.start()
        self.fail_first(); self.now += 20; app.tick()
        self.assertEqual(app.list_jobs()[0]['status'], 'queued', 'second mirror is still being collected')
        self.now += 60; self.jd.late(); app.tick()
        self.assertEqual(self.jd.parked, [50])
        self.assertEqual(app.list_jobs()[0]['status'], 'queued')
        self.assertIn(([50], True), [(list(u), e) for u, e in self.jd.enabled])

    def test_missing_mirror_still_fails_after_the_grace_period(self):
        app = self.start()
        self.fail_first(); self.now += 20; app.tick()
        self.now += 200; app.tick()
        job = app.list_jobs()[0]
        self.assertEqual((job['status'], job['attempts'], job['error']), ('new', 1, 'All hosters exhausted'))

    def test_own_leftovers_in_the_linkgrabber_are_removed_and_nothing_else(self):
        app = self.start()
        self.fail_first(); self.now += 200; app.tick()           # attempt over, its token is history now
        old = self.jd.token
        self.jd.links = [
            {'uuid': 60, 'name': 'mirror', 'package': 'x [%s]' % old, 'comment': old, '_grabber': True, 'enabled': True},
            {'uuid': 61, 'name': 'manual', 'package': 'my own links', '_grabber': True, 'enabled': True},
            {'uuid': 62, 'name': 'unknown token', 'package': 'x [mw-%s]' % ('0' * 32), '_grabber': True, 'enabled': True},
            {'uuid': 63, 'name': 'download list', 'package': 'x', 'comment': old, '_grabber': False, 'enabled': False}]
        app.tick()
        self.assertEqual(sorted(l['uuid'] for l in self.jd.links if l['uuid'] >= 60), [61, 62, 63])




if __name__ == '__main__':
    unittest.main()
