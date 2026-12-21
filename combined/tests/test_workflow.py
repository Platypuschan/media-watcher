"""Small regression guards for the combined workflow's publication boundary."""
from pathlib import Path
import re
import unittest

WORKFLOW = Path(__file__).resolve().parents[2] / '.github/workflows/combined-image.yml'


class WorkflowTest(unittest.TestCase):
    def test_only_main_publication_job_has_registry_write(self):
        text = WORKFLOW.read_text()
        self.assertIn('\n  publish:\n', text)
        build, publish = text.split('\n  publish:\n', 1)
        self.assertNotIn('packages: write', build)
        self.assertIn('packages: write', publish)
        self.assertIn('needs: combined', publish)
        self.assertIn("if: github.ref == 'refs/heads/main' && github.event_name != 'pull_request'", publish)
        self.assertIn('python integration/image_acceptance.py', publish)
        self.assertIn('--target importer', publish)
        self.assertIn('--target runtime', publish)

    def test_publication_requires_explicit_dispatch(self):
        text = WORKFLOW.read_text()
        self.assertIn("github.event_name == 'workflow_dispatch' && inputs.publish", text)
        self.assertIn('default: false', text)

    def test_canonical_project_is_media_watcher(self):
        root = WORKFLOW.parents[2]
        dockerfile = (root / 'Dockerfile').read_text()
        self.assertIn('org.opencontainers.image.title="media-watcher"', dockerfile)
        self.assertIn('https://github.com/Platypuschan/media-watcher', dockerfile)
        self.assertIn('for NAME in media-watcher media-watcher-importer', WORKFLOW.read_text())
        self.assertIn('localhost/media-watcher:local', (root / 'compose.yaml').read_text())
        self.assertTrue((root / 'README.md').read_text().startswith('# media-watcher'))
        self.assertFalse((root / '.github/workflows/image.yml').exists())

    def test_builds_publish_only_runnable_manifests(self):
        # GHCR accepted only the ancillary BuildKit provenance manifest while
        # rejecting the runnable image/index. Keep optional attestations out of
        # this simple docker-build/push path; test the exact runnable artifact.
        builds = [line.strip() for line in WORKFLOW.read_text().splitlines()
                  if line.strip().startswith('docker build ')]
        self.assertEqual(len(builds), 4)
        self.assertTrue(all('--provenance=false' in line for line in builds))

    def test_actions_are_pinned_and_root_tests_trigger_ci(self):
        text = WORKFLOW.read_text()
        for action in re.findall(r'uses: ([^\s]+)', text):
            self.assertRegex(action, r'@[0-9a-f]{40}$')
        self.assertEqual(text.count("- 'tests/**'"), 2)


if __name__ == '__main__':
    unittest.main()
