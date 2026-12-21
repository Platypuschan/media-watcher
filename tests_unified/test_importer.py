"""Offline CLI regression fixtures use the actual checked-in legacy SQL schemas.

All rows, configs and JDCTL states below are synthetic, not production findings.
"""
import ast
from contextlib import closing
import hashlib
import json
import shutil
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


def legacy_schema(provider):
    path = ROOT / ('aw-watch.py' if provider == 'aw' else 'combined/vendor/bs-watch/bs-watch.py')
    module = ast.parse(path.read_text())
    return next(ast.literal_eval(n.value) for n in module.body
                if isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and t.id == 'SCHEMA' for t in n.targets))


class ImporterTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.output = self.root / 'shared.db'
        self.connections = []
        self.addCleanup(lambda: [c.close() for c in self.connections])

    def source(self, provider, uuid=None):
        path = self.root / (provider + '.db')
        c = sqlite3.connect(path)
        self.connections.append(c)
        c.executescript(legacy_schema(provider))
        c.execute('PRAGMA journal_mode=WAL')
        c.execute('PRAGMA wal_autocheckpoint=0')
        extras = 'films' if provider == 'aw' else 'specials'
        c.execute(f'INSERT INTO series(id,slug,title,languages,handle,{extras},active,added_at,last_full_sync) VALUES(1,?,?,?,?,?,?,?,?)',
                  ('SameSlug', 'Synthetic fixture', '["de","en"]', 'Fixture', 1, 0, 100, 110))
        c.execute('INSERT INTO episodes(id,series_id,url,season,episode,title,ignored,first_seen) VALUES(1,1,?,0,1,?,1,120)',
                  ('/' + provider + '/fixture', 'Extra fixture'))
        if provider == 'aw':
            c.execute('UPDATE episodes SET aw_id=901 WHERE id=1')
            c.execute('INSERT INTO episode_langs VALUES(1,"de",121)')
        else:
            c.execute('INSERT INTO episode_langs VALUES(1,"de","/serie/SameSlug/0/1/de",121)')
        c.execute('INSERT INTO jobs(id,episode_id,lang,status,attempts,rounds,next_try,package,link_uuids,created_at,queued_at,stuck_since,done_at,error,file,media_file,move_error) VALUES(1,1,"de","queued",2,3,200,?,?,?,?,?,?,?,?,?,?)',
                  (provider + '-package', json.dumps([uuid] if uuid else []), 130, 140, 150, 160, 'fixture error', '/download/fixture.mkv', '/media/fixture.mkv', 'fixture move error'))
        c.execute('INSERT INTO meta VALUES("clock","170")')
        c.execute('INSERT INTO jellyfin_pending VALUES(?)', ('/media/' + provider + '.mkv',))
        c.commit()
        return path, c

    def cli(self, *args):
        return subprocess.run([sys.executable, '-m', 'legacy_importer', *map(str, args)],
                              cwd=ROOT, capture_output=True, text=True)

    def hashes(self):
        return {p.name: hashlib.sha256(p.read_bytes()).hexdigest()
                for p in self.root.iterdir() if p.name.startswith(('aw.db', 'bs.db'))}

    def test_import_both_real_legacy_schemas_and_wal(self):
        aw, _ = self.source('aw', 111)
        bs, _ = self.source('bs', 222)
        state = self.root / 'state.json'
        state.write_text(json.dumps({'groups': [{'key': 'fixture-group', 'package': 'aw-package',
            'created': 131, 'since': 141, 'active': 111, 'tried': [111], 'progress': [111, 32, 142],
            'problem': [111, 32, 143], 'exhausted': True, 'exhausted_by_error': True,
            'future_field': {'retain': True}, 'links': [{'uuid': 111, 'name': 'fixture',
            'url': 'https://invalid.example/fixture', 'lang': 'de', 'custom': 7}]}],
            'lg_seen': {'999': 123}, 'future_state': ['retain']}))
        config = self.root / 'config.json'
        config.write_text(json.dumps({'languages': ['en'], 'media_dir': '/media/aw',
            'jellyfin_api_key': 'fixture-secret-not-in-report', 'db': '/ignored/legacy.db', 'jdctl': '/ignored/tool'}))
        before = self.hashes()
        result = self.cli('--aw-db', aw, '--bs-db', bs, '--aw-state', state,
                          '--aw-config', config, '--output', self.output, '--report', self.root / 'report.json')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(before, self.hashes())
        self.assertNotIn('fixture-secret', result.stdout + result.stderr + (self.root / 'report.json').read_text())
        with closing(sqlite3.connect(self.output)) as c:
            self.assertEqual(c.execute('PRAGMA foreign_key_check').fetchall(), [])
            self.assertEqual(c.execute('SELECT provider_id,slug FROM series ORDER BY provider_id').fetchall(), [('aw', 'SameSlug'), ('bs', 'SameSlug')])
            self.assertEqual(c.execute('SELECT kind FROM episodes ORDER BY id').fetchall(), [('movie',), ('special',)])
            self.assertEqual(c.execute('SELECT attempts,rounds,next_try,status,file,media_file FROM jobs ORDER BY id').fetchall(), [(2, 3, 200, 'queued', '/download/fixture.mkv', '/media/fixture.mkv')] * 2)
            self.assertEqual(c.execute('SELECT path FROM episode_langs ORDER BY episode_id').fetchall(), [(None,), ('/serie/SameSlug/0/1/de',)])
            self.assertEqual(c.execute('SELECT count(*) FROM legacy_ids').fetchone()[0], 6)
            group = c.execute('SELECT active_uuid,exhausted,extra,job_id FROM download_groups').fetchone()
            self.assertEqual(group[0:2], (111, 1))
            self.assertEqual(json.loads(group[2]), {'future_field': {'retain': True}})
            self.assertIsNotNone(group[3])
            self.assertEqual(json.loads(c.execute('SELECT extra FROM download_links').fetchone()[0]), {'custom': 7})
            self.assertEqual(c.execute('SELECT count(*) FROM jellyfin_pending').fetchone()[0], 2)
            self.assertEqual(c.execute('SELECT value FROM meta WHERE key="aw:clock"').fetchone()[0], '170')
            self.assertEqual(json.loads(c.execute('SELECT value FROM settings WHERE scope="aw" AND key="languages"').fetchone()[0]), ['en'])
        report = json.loads(result.stdout)
        self.assertEqual(report['counts']['jobs'], 2)
        self.assertTrue(report['warnings'])

    def test_complete_real_bs_default_config_is_supported(self):
        bs, _ = self.source('bs')
        module = ast.parse((ROOT / 'combined/vendor/bs-watch/bs-watch.py').read_text())
        config = next(ast.literal_eval(n.value) for n in module.body if isinstance(n, ast.Assign)
                      and any(isinstance(t, ast.Name) and t.id == 'DEFAULT_CONFIG' for t in n.targets))
        path = self.root / 'config.json'
        path.write_text(json.dumps(config))
        result = self.cli('--bs-db', bs, '--bs-config', path, '--output', self.output)
        self.assertEqual(result.returncode, 0, result.stderr)
        with closing(sqlite3.connect(self.output)) as c:
            self.assertEqual(json.loads(c.execute('SELECT value FROM settings WHERE scope="bs" AND key="hosters_per_try"').fetchone()[0]), 0)

    def test_existing_output_schema_identity_tamper_is_refused(self):
        aw, _ = self.source('aw')
        args = ('--aw-db', aw, '--output', self.output)
        first = self.cli(*args)
        self.assertEqual(first.returncode, 0, first.stderr)
        c = sqlite3.connect(self.output)
        c.execute('PRAGMA user_version=999')
        c.close()
        original = self.output.read_bytes()
        result = self.cli(*args)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.output.read_bytes(), original)

    def test_report_cannot_alias_wal_via_database_symlink(self):
        aw, _ = self.source('aw')
        link = self.root / 'aw-alias'
        link.symlink_to(aw)
        before = self.hashes()
        result = self.cli('--aw-db', link, '--output', self.output,
                          '--report', Path(str(aw) + '-wal'))
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.hashes(), before)
        self.assertFalse(self.output.exists())

    def test_bad_known_state_boolean_is_not_coerced(self):
        aw, _ = self.source('aw')
        state = self.root / 'state.json'
        state.write_text(json.dumps({'groups': [{'key': 'bad', 'links': [], 'exhausted': 'false'}]}))
        result = self.cli('--aw-db', aw, '--aw-state', state, '--output', self.output)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.output.exists())

    def test_repeated_import_is_byte_identical_noop(self):
        aw, _ = self.source('aw', 111)
        args = ('--aw-db', aw, '--output', self.output)
        first = self.cli(*args)
        self.assertEqual(first.returncode, 0, first.stderr)
        original = self.output.read_bytes()
        before = self.hashes()
        second = self.cli(*args)
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(json.loads(second.stdout)['status'], 'noop')
        self.assertEqual(original, self.output.read_bytes())
        self.assertEqual(self.hashes(), before)

    def test_changed_input_refuses_existing_output(self):
        aw, source = self.source('aw')
        args = ('--aw-db', aw, '--output', self.output)
        first = self.cli(*args)
        self.assertEqual(first.returncode, 0, first.stderr)
        original = self.output.read_bytes()
        source.execute('UPDATE jobs SET attempts=4')
        source.commit()
        result = self.cli(*args)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(original, self.output.read_bytes())
        self.assertEqual(list(self.root.glob('.*.import-*')), [])

    def test_modified_output_data_refuses_noop(self):
        aw, _ = self.source('aw')
        args = ('--aw-db', aw, '--output', self.output)
        self.assertEqual(self.cli(*args).returncode, 0)
        c = sqlite3.connect(self.output)
        c.execute('UPDATE jobs SET attempts=88')
        c.commit()
        c.close()
        original = self.output.read_bytes()
        result = self.cli(*args)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(original, self.output.read_bytes())

    def test_dry_run_validates_without_output_and_writes_safe_report(self):
        aw, _ = self.source('aw', 111)
        report = self.root / 'report.json'
        before = self.hashes()
        result = self.cli('--aw-db', aw, '--output', self.output, '--dry-run', '--report', report)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)['status'], 'dry-run')
        self.assertEqual(json.loads(report.read_text()), json.loads(result.stdout))
        self.assertFalse(self.output.exists())
        self.assertEqual(before, self.hashes())
        self.assertEqual(list(self.root.glob('.*.import-*')), [])

    def test_cross_provider_job_uuid_collision_refuses_and_leaves_no_output(self):
        aw, _ = self.source('aw', 111)
        bs, _ = self.source('bs', 111)
        before = self.hashes()
        result = self.cli('--aw-db', aw, '--bs-db', bs, '--output', self.output)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('UUID', result.stderr)
        self.assertFalse(self.output.exists())
        self.assertEqual(before, self.hashes())
        self.assertEqual(list(self.root.glob('.*.import-*')), [])

    def test_cross_provider_group_uuid_collision_refuses(self):
        aw, _ = self.source('aw')
        bs, _ = self.source('bs')
        state = self.root / 'state.json'
        state.write_text(json.dumps({'groups': [{'key': '', 'links': [{'uuid': 333}]}]}))
        # Distinct files, same external UUID: never last-wins.
        other = self.root / 'other-state.json'
        other.write_bytes(state.read_bytes())
        result = self.cli('--aw-db', aw, '--bs-db', bs, '--aw-state', state,
                          '--bs-state', other, '--output', self.output)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.output.exists())

    def test_group_job_cross_provider_uuid_conflict_refuses(self):
        aw, _ = self.source('aw', 111)
        bs, _ = self.source('bs')
        state = self.root / 'state.json'
        state.write_text(json.dumps({'groups': [{'key': '', 'links': [{'uuid': 111}]}]}))
        result = self.cli('--aw-db', aw, '--bs-db', bs, '--bs-state', state, '--output', self.output)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.output.exists())

    def test_orphan_legacy_row_refuses(self):
        aw, c = self.source('aw')
        c.execute('UPDATE jobs SET episode_id=999')
        c.commit()
        before = self.hashes()
        result = self.cli('--aw-db', aw, '--output', self.output)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.output.exists())
        self.assertEqual(before, self.hashes())

    def test_unknown_legacy_column_is_blocking(self):
        aw, c = self.source('aw')
        c.execute('ALTER TABLE jobs ADD COLUMN future_state TEXT')
        c.commit()
        result = self.cli('--aw-db', aw, '--output', self.output)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.output.exists())

    def test_input_output_and_report_aliases_refuse(self):
        aw, _ = self.source('aw')
        hardlink = self.root / 'hardlink.db'
        hardlink.hardlink_to(aw)
        before = self.hashes()
        for destination in (aw, hardlink, Path(str(aw) + '-wal')):
            with self.subTest(destination=destination.name):
                result = self.cli('--aw-db', aw, '--output', destination)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(before, self.hashes())
        result = self.cli('--aw-db', aw, '--output', self.output, '--report', aw)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(before, self.hashes())
        self.assertFalse(self.output.exists())

    def test_input_read_errors_and_corruption_refuse_without_result(self):
        aw, _ = self.source('aw')
        for flags in (('--aw-config', self.root / 'missing'), ('--aw-state', self.root / 'missing')):
            result = self.cli('--aw-db', aw, *flags, '--output', self.output)
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse(self.output.exists())
        corrupt = self.root / 'bad.db'
        corrupt.write_bytes(b'not a sqlite database')
        result = self.cli('--aw-db', corrupt, '--output', self.output)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.output.exists())

    def test_invalid_and_duplicate_config_keys_never_leak_secrets(self):
        aw, _ = self.source('aw')
        path = self.root / 'bad-config.json'
        for text in ('{"languages":["de"],"languages":["en"],"password":"fixture-secret"}',
                     '{"future_config":"fixture-secret"}', '{"languages":"fixture-secret"}'):
            path.write_text(text)
            result = self.cli('--aw-db', aw, '--aw-config', path, '--output', self.output)
            self.assertNotEqual(result.returncode, 0)
            self.assertNotIn('fixture-secret', result.stdout + result.stderr)
            self.assertFalse(self.output.exists())

    def test_output_errors_leave_no_partial_result(self):
        aw, _ = self.source('aw')
        bad_output = self.root / 'missing-parent' / 'output.db'
        result = self.cli('--aw-db', aw, '--output', bad_output)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(bad_output.exists())
        report_directory = self.root / 'not-a-report'
        report_directory.mkdir()
        result = self.cli('--aw-db', aw, '--output', self.output, '--report', report_directory)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.output.exists())
        self.assertEqual(list(self.root.glob('.*.import-*')), [])

    def test_no_database_and_state_without_its_provider_are_refused(self):
        self.assertNotEqual(self.cli('--output', self.output).returncode, 0)
        aw, _ = self.source('aw')
        state = self.root / 'state.json'
        state.write_text('{}')
        result = self.cli('--aw-db', aw, '--bs-state', state, '--output', self.output)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.output.exists())

    def test_full_metadata_state_and_exact_counters_times_paths_are_preserved(self):
        aw, _ = self.source('aw', 111)
        state = self.root / 'state.json'
        state.write_text(json.dumps({'groups': [], 'lg_seen': {'999': 123}, 'future': {'retain': True}}))
        result = self.cli('--aw-db', aw, '--aw-state', state, '--output', self.output)
        self.assertEqual(result.returncode, 0, result.stderr)
        c = sqlite3.connect(self.output)
        self.addCleanup(c.close)
        self.assertEqual(c.execute('SELECT created_at,queued_at,stuck_since,done_at,error,move_error,link_uuids FROM jobs').fetchone(),
                         (130, 140, 150, 160, 'fixture error', 'fixture move error', '[111]'))
        self.assertEqual(c.execute('SELECT include_extras,active,added_at,last_full_sync,languages,handle FROM series').fetchone(),
                         (1, 0, 100, 110, '["de","en"]', 'Fixture'))
        self.assertEqual(c.execute('SELECT source_id,ignored,first_seen FROM episodes').fetchone(), ('901', 1, 120))
        self.assertEqual(json.loads(c.execute('SELECT value FROM meta WHERE key="aw:jdctl_state"').fetchone()[0]),
                         {'lg_seen': {'999': 123}, 'future': {'retain': True}})

    def test_invalid_integer_state_in_legacy_sqlite_is_blocking(self):
        aw, c = self.source('aw')
        c.execute('UPDATE jobs SET attempts="not-a-number"')
        c.commit()
        result = self.cli('--aw-db', aw, '--output', self.output)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.output.exists())

    def test_invalid_config_numeric_preference_is_blocking(self):
        aw, _ = self.source('aw')
        config = self.root / 'config.json'
        config.write_text(json.dumps({'max_attempts': 'not-a-number'}))
        result = self.cli('--aw-db', aw, '--aw-config', config, '--output', self.output)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.output.exists())

    def test_hot_rollback_journal_is_blocking_instead_of_ignored(self):
        aw, _ = self.source('aw')
        journal = Path(str(aw) + '-journal')
        journal.write_bytes(b'nonempty-unrecovered-rollback-journal')
        before = self.hashes()
        result = self.cli('--aw-db', aw, '--output', self.output)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.output.exists())
        self.assertEqual(self.hashes(), before)

    def test_ten_jobs_all_legacy_statuses_and_no_network(self):
        import os
        aw, a = self.source('aw', 111)
        bs, b = self.source('bs', 222)
        statuses = ['queued', 'done', 'new', 'skipped', 'failed']
        for provider, c in (('aw', a), ('bs', b)):
            for i, status in enumerate(statuses[1:], 2):
                c.execute('INSERT INTO episodes(id,series_id,url,season,episode,title,first_seen) VALUES(?,1,?,1,?,?,120)',
                          (i, '/' + provider + '/fixture/' + str(i), i, 'Synthetic fixture'))
                c.execute('INSERT INTO jobs(id,episode_id,lang,status,attempts,rounds,next_try,created_at) VALUES(?,?,"en-sub",?,2,3,200,130)',
                          (i, i, status))
            c.commit()
        guard = self.root / 'guard'
        guard.mkdir()
        # Every network entry point in a fresh CLI process is forbidden.
        (guard / 'sitecustomize.py').write_text('import socket\ndef deny(*a, **k):\n    raise AssertionError("network forbidden in importer")\nclass GuardSocket(socket.socket):\n    __init__ = deny\nsocket.socket = GuardSocket\nsocket.create_connection = deny\nsocket.getaddrinfo = deny\n')
        before = self.hashes()
        env = dict(os.environ, PYTHONPATH=os.pathsep.join((str(guard), str(ROOT))))
        result = subprocess.run([sys.executable, '-m', 'legacy_importer', '--aw-db', str(aw),
                                 '--bs-db', str(bs), '--output', str(self.output)],
                                cwd=ROOT, env=env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)['counts']['jobs'], 10)
        self.assertEqual(before, self.hashes())
        with closing(sqlite3.connect(self.output)) as c:
            self.assertEqual(c.execute('SELECT status,attempts,rounds,next_try,created_at FROM jobs ORDER BY id').fetchall(),
                             [(status, 2, 3, 200, 130) for status in statuses] * 2)
            self.assertEqual(c.execute('SELECT count(DISTINCT id) FROM jobs').fetchone()[0], 10)

    def test_existing_identical_wal_output_and_sidecars_are_unchanged(self):
        aw, _ = self.source('aw')
        args = ('--aw-db', aw, '--output', self.output)
        self.assertEqual(self.cli(*args).returncode, 0)
        c = sqlite3.connect(self.output)
        self.addCleanup(c.close)
        c.execute('PRAGMA journal_mode=WAL')
        c.execute('PRAGMA wal_autocheckpoint=0')
        c.execute('UPDATE providers SET enabled=enabled')
        c.commit()
        paths = (self.output, Path(str(self.output) + '-wal'), Path(str(self.output) + '-shm'))
        before = {p: p.read_bytes() for p in paths}
        result = self.cli(*args)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)['status'], 'noop')
        self.assertEqual({p: p.read_bytes() for p in paths}, before)

    def test_invalid_known_jdctl_timing_progress_priority_are_blocking(self):
        aw, _ = self.source('aw')
        state = self.root / 'state.json'
        groups = [
            {'key': 'bad', 'links': [{'uuid': 333}], 'progress': 'not-progress'},
            {'key': 'bad', 'links': [{'uuid': 333}], 'created': 'not-time'},
            {'key': 'bad', 'links': [{'uuid': 333, 'priority': 'not-a-number'}]},
        ]
        for group in groups:
            with self.subTest(group=group):
                self.output.unlink(missing_ok=True)
                state.write_text(json.dumps({'groups': [group]}))
                result = self.cli('--aw-db', aw, '--aw-state', state, '--output', self.output)
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse(self.output.exists())

    def config_file(self, values):
        path = self.root / 'pref-config.json'
        path.write_text(json.dumps(values))
        return path

    def test_unsupported_preferences_are_audited_with_value_free_warnings(self):
        from media_watcher import config
        aw, _ = self.source('aw')
        values = {'languages': ['en'], 'autopush': True, 'max_active': 7, 'fail_pattern': 'fixture-pattern-xyz',
                  'jellyfin_api_key': 'fixture-secret-key', 'jd_add': '/ignored/jd'}
        report = self.root / 'report.json'
        result = self.cli('--aw-db', aw, '--aw-config', self.config_file(values), '--output', self.output, '--report', report)
        self.assertEqual(result.returncode, 0, result.stderr)
        warning = ' '.join(json.loads(result.stdout)['warnings'])
        for key in ('autopush', 'max_active', 'fail_pattern'):
            self.assertIn(key, warning)
        for text in (result.stdout, result.stderr, report.read_text()):
            for value in ('fixture-pattern-xyz', 'fixture-secret-key', '/ignored/jd'):
                self.assertNotIn(value, text)
        with closing(sqlite3.connect(self.output)) as c:
            self.assertLessEqual({k for (k,) in c.execute('SELECT key FROM settings')}, config.PROVIDER_KEYS)
            audit = {(p, k): d for p, k, d in c.execute('SELECT provider,key,disposition FROM legacy_config_audit')}
            self.assertEqual(audit[('aw', 'autopush')], 'preserved-not-effective')
            self.assertEqual(audit[('aw', 'languages')], 'effective')
            self.assertEqual(audit[('aw', 'jd_add')], 'excluded')
            self.assertEqual(json.loads(c.execute("SELECT value FROM meta WHERE key='aw:legacy_unsupported_preferences'").fetchone()[0]),
                             {'autopush': True, 'fail_pattern': 'fixture-pattern-xyz', 'max_active': 7})
            dump = repr(c.execute('SELECT * FROM legacy_config_audit').fetchall()) + repr(c.execute("SELECT * FROM meta WHERE key LIKE '%legacy%'").fetchall())
            self.assertNotIn('fixture-secret-key', dump)
            self.assertNotIn('/ignored/jd', dump)

    def test_every_legacy_preference_is_effective_or_audited_never_dropped(self):
        from media_watcher import config
        from legacy_importer import __main__ as importer
        self.assertEqual(importer.EFFECTIVE_PREFERENCES, importer.PREFERENCES & config.PROVIDER_KEYS)
        self.assertEqual(importer.EFFECTIVE_PREFERENCES | importer.UNSUPPORTED_PREFERENCES, importer.PREFERENCES)
        self.assertFalse(importer.EFFECTIVE_PREFERENCES & importer.UNSUPPORTED_PREFERENCES)

    def test_effective_validation_matches_runtime_config_contract(self):
        from media_watcher import config
        from legacy_importer import __main__ as importer
        samples = [None, True, False, 0, 1, -1, 1.5, float('inf'), float('nan'), 'x', '', [], [''], ['de'], ['fr'], ['de', 'en-sub'], [1], {}]
        for key in sorted(importer.EFFECTIVE_PREFERENCES):
            for value in samples:
                try:
                    config.validate({key: value}, provider=True)
                    expected = True
                except ValueError:
                    expected = False
                try:
                    importer.validate_effective(key, value)
                    actual = True
                except importer.ImportFailure:
                    actual = False
                self.assertEqual(actual, expected, (key, value))

    def test_invalid_effective_preferences_are_blocking_without_leaks(self):
        cases = [{'max_attempts': 0}, {'max_attempts': 1.5}, {'max_rounds': 0}, {'languages': ['fixture-secret']},
                 {'languages': []}, {'host_order': ['']}, {'retry_minutes': True}, {'request_delay': -1},
                 {'request_delay': 1e999}, {'media_dir': 7}, {'jellyfin_api_key': ['fixture-secret']}]
        aw, _ = self.source('aw')
        for values in cases:
            with self.subTest(values=values):
                path = self.config_file(values)
                path.write_text(json.dumps(values).replace('Infinity', '1e999'))
                result = self.cli('--aw-db', aw, '--aw-config', path, '--output', self.output)
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn('fixture-secret', result.stdout + result.stderr)
                published = self.output.exists()
                self.output.unlink(missing_ok=True)
                self.assertFalse(published)

    def test_standalone_importer_image_layout_needs_no_runtime_config_module(self):
        image = self.root / 'image'
        (image / 'media_watcher').mkdir(parents=True)
        for name in ('__init__.py', 'db.py'):
            (image / 'media_watcher' / name).write_bytes((ROOT / 'media_watcher' / name).read_bytes())
        shutil.copytree(ROOT / 'legacy_importer', image / 'legacy_importer', ignore=shutil.ignore_patterns('__pycache__'))
        aw, _ = self.source('aw')
        out = self.root / 'standalone.db'
        result = subprocess.run([sys.executable, '-m', 'legacy_importer', '--aw-db', str(aw), '--aw-config',
                                 str(self.config_file({'max_attempts': 5, 'autostart': True})), '--output', str(out)],
                                cwd=image, capture_output=True, text=True, env={'PATH': '/usr/bin:/bin'})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('autostart', ' '.join(json.loads(result.stdout)['warnings']))
        self.assertNotIn('media_watcher.config', result.stderr)
        self.assertNotIn('config', {p.stem for p in (image / 'media_watcher').glob('*.py')})


if __name__ == '__main__':
    unittest.main()
