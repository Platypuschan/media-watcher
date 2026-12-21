import sqlite3
import tempfile
import unittest
from pathlib import Path


class DatabaseTest(unittest.TestCase):
    def test_shared_schema_and_legacy_refusal(self):
        from media_watcher import db
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / 'shared.db')
            c = db.connect(path)
            self.assertEqual(c.isolation_level, None)
            self.assertEqual(c.execute('pragma user_version').fetchone()[0], 1)
            self.assertEqual(c.execute('pragma application_id').fetchone()[0], 0x4d575432)
            self.assertEqual(c.execute('pragma journal_mode').fetchone()[0], 'wal')
            self.assertEqual([r[0] for r in c.execute('select id from providers order by id')], ['aw', 'bs'])
            self.assertFalse(c.in_transaction)
            c.close()
            db.connect(path).close()
            legacy = str(Path(tmp) / 'legacy.db')
            c = sqlite3.connect(legacy)
            c.execute('create table series(id integer)')
            c.close()
            before = Path(legacy).read_bytes()
            with self.assertRaises(ValueError):
                db.connect(legacy)
            self.assertEqual(Path(legacy).read_bytes(),before)
            self.assertFalse(Path(legacy+'-wal').exists())

    def test_invalid_versioned_schema_is_rejected(self):
        from media_watcher import db
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp)/'broken.db')
            c = db.connect(path)
            c.execute('ALTER TABLE jobs RENAME COLUMN submission_token TO missing_token')
            c.close()
            with self.assertRaises(ValueError): db.connect(path)

    def test_config_precedence_and_redaction(self):
        from media_watcher import config
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / 'config.json'
            p.write_text('{"port": 9000, "providers":{"aw":{"languages":["en"]}}}')
            cfg = config.load({'MW_CONFIG': str(p), 'MW_WEB_PORT': '9001'})
            self.assertEqual(cfg['port'], 9001)
            self.assertEqual(cfg['providers']['aw']['languages'], ['en'])
            self.assertEqual(cfg['providers']['bs']['base_url'], 'https://burningseries.ac')

    def test_numeric_config_rejects_nonfinite_and_fractional_counters(self):
        from media_watcher import config
        for values in ({'retry_minutes':float('nan')},{'max_attempts':1.5},{'hosters_per_try':1.5}):
            with self.subTest(values=values),self.assertRaises(ValueError):
                config.validate(values,provider=True)

    def test_disabled_intervals_are_valid(self):
        from media_watcher import config
        cfg = config.load({'MW_CONFIG':'/nonexistent', 'MW_QUEUE_INTERVAL':'0','MW_SCAN_INTERVAL':'0','MW_MEDIA_INTERVAL':'0'})
        self.assertEqual(cfg['queue_interval'],0)

    def test_provider_defaults_preserve_bs_retries(self):
        from media_watcher import config
        cfg = config.load({'MW_CONFIG':'/nonexistent'})
        self.assertEqual(cfg['providers']['bs']['max_attempts'],4)
        self.assertEqual(cfg['providers']['bs']['retry_minutes'],30)
