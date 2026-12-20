"""Pinned combined-image inputs: never silently install a different JD helper."""
import importlib.util
import json
from pathlib import Path
import shutil
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
MODULE = ROOT / 'combined/sources.py'


class SourceLockTest(unittest.TestCase):
    def load(self):
        self.assertTrue(MODULE.exists(), 'combined source verifier is not implemented')
        spec = importlib.util.spec_from_file_location('sources', MODULE)
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    def test_pinned_runtime_and_vendored_files_verify(self):
        self.load().verify(ROOT)

    def test_modified_vendor_is_rejected(self):
        mod = self.load()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            lock = json.loads((ROOT / 'combined/sources.lock.json').read_text())
            (root / 'combined').mkdir()
            (root / 'combined/sources.lock.json').write_text(json.dumps(lock))
            for provider, info in lock['sources'].items():
                prefix = Path('.') if provider == 'aw' else Path('combined/vendor/bs-watch')
                for name in info['files']:
                    dest = root / prefix / name
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(ROOT / prefix / name, dest)
            with (root / 'combined/vendor/bs-watch/bs-watch.py').open('a') as f:
                f.write('\n# changed input\n')
            with self.assertRaisesRegex(ValueError, 'bs-watch.py'):
                mod.verify(root)


if __name__ == '__main__':
    unittest.main()
