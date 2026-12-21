"""The two deliverables must have different runtime capabilities."""
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]


class PackagingContract(unittest.TestCase):
    def test_application_has_no_legacy_importer_payload(self):
        path = ROOT / 'Dockerfile'
        self.assertTrue(path.exists(), 'unified application Dockerfile missing')
        text = path.read_text()
        self.assertIn(' AS importer', text)
        self.assertIn(' AS runtime', text)
        runtime = text.split(' AS runtime\n', 1)[1]
        self.assertIn('/src/media_watcher', runtime)
        self.assertNotIn('/src/legacy_importer', runtime)
        self.assertNotIn('aw-watch-entrypoint', runtime)
        self.assertIn('media_watcher', runtime)
        self.assertIn('EXPOSE 8080', runtime)
        self.assertNotIn('8081', runtime)

    def test_importer_is_separate_command_and_minimal_shared_schema(self):
        path = ROOT / 'Dockerfile'
        self.assertTrue(path.exists(), 'separate importer target missing')
        importer = path.read_text().split(' AS importer\n', 1)[1].split(' AS runtime\n', 1)[0]
        self.assertIn('/src/legacy_importer', importer)
        self.assertIn('/src/media_watcher/db.py', importer)
        self.assertIn('legacy_importer', importer)
        self.assertNotIn('/src/media_watcher/web.py', importer)


if __name__ == '__main__':
    unittest.main()
