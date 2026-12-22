"""Regression tests for tools/reconcile_legacy_progress.py.

Real temporary SQLite databases (checked-in legacy BS schema + shared target schema) and real
files. All rows are synthetic; nothing here touches the NAS.
"""
import ast
import contextlib
import hashlib
import io
import json
import os
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tools'))
import reconcile_legacy_progress as tool  # noqa: E402
from media_watcher import db  # noqa: E402

NOW = 1_800_000_000
SECRET_URL = 'https://hoster.invalid/secret-token-123'
LEGACY_IDS = '''CREATE TABLE legacy_ids(provider TEXT NOT NULL, entity TEXT NOT NULL,
    old_id INTEGER NOT NULL, new_id INTEGER NOT NULL, PRIMARY KEY(provider,entity,old_id));'''


def bs_schema():
    module = ast.parse((ROOT / 'combined/vendor/bs-watch/bs-watch.py').read_text())
    return next(ast.literal_eval(n.value) for n in module.body if isinstance(n, ast.Assign)
                and any(isinstance(t, ast.Name) and t.id == 'SCHEMA' for t in n.targets))


def digest(path):
    with contextlib.closing(sqlite3.connect(Path(path).as_uri() + '?mode=ro', uri=True)) as c:
        return tool.digest_database(c)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.media = self.root / 'media'
        self.out = self.root / 'output'
        self.media.mkdir(); self.out.mkdir()
        self.legacy = self.root / 'bs-watch.db'
        self.target = self.root / 'media-watcher.db'
        self.backup = self.root / 'backup' / 'pre.db'
        (self.root / 'backup').mkdir()
        self.lc = sqlite3.connect(self.legacy)
        self.lc.executescript(bs_schema())
        self.lc.execute("INSERT INTO series(id,slug,title,added_at) VALUES(1,'ser','Ser',1)")
        self.lc.commit()
        self.tc = db.connect(self.target)
        self.tc.executescript(LEGACY_IDS)
        self.tc.execute("INSERT INTO series(id,provider_id,slug,title,added_at) VALUES(1,'bs','ser','Ser',1)")
        self.tc.execute("INSERT INTO series(id,provider_id,slug,title,added_at) VALUES(2,'aw','ser','Ser',1)")
        self.tc.execute("INSERT INTO legacy_ids VALUES('bs','series',1,1)")
        self.paths = ['--path-map', '/media/Serien=' + str(self.media), '--path-map', '/output=' + str(self.out)]

    def tearDown(self):
        for c in (self.lc, self.tc):
            with contextlib.suppress(Exception): c.close()

    # ---- fixture builders -------------------------------------------------
    def job(self, n, status='done', target_status='new', media=True, target_id=None, **legacy):
        """Legacy job n (done/queued) + a matching episode and target job."""
        tid = target_id or 5000 + n
        file = f'/output/Ser/S01E{n:02d}.mkv'
        media_file = f'/media/Serien/Ser/S01E{n:02d}.mkv'
        done = status == 'done'
        row = dict(status=status, attempts=2, rounds=1, package=f'pkg-{n}',
                   link_uuids=None if done else json.dumps([n * 10 + 1, n * 10 + 2]),
                   queued_at=900 + n, done_at=1000 + n if done else None,
                   file=file if done else None, media_file=media_file if done else None)
        row.update(legacy)
        self.lc.execute('INSERT INTO episodes(id,series_id,url,season,episode,first_seen) VALUES(?,1,?,1,?,1)',
                        (n, f'/serie/ser/1/{n}', n))
        self.lc.execute('INSERT INTO jobs(id,episode_id,lang,status,attempts,rounds,package,link_uuids,created_at,queued_at,done_at,file,media_file) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)',
                        (n, n, 'de', row['status'], row['attempts'], row['rounds'], row['package'],
                         row['link_uuids'], 1, row['queued_at'], row['done_at'], row['file'], row['media_file']))
        self.lc.commit()
        self.tc.execute('INSERT INTO episodes(id,series_id,url,season,episode,first_seen) VALUES(?,1,?,1,?,1)',
                        (100 + n, f'/serie/ser/1/{n}', n))
        self.tc.execute('INSERT INTO jobs(id,episode_id,lang,status,created_at) VALUES(?,?,?,?,1)',
                        (tid, 100 + n, 'de', target_status))
        self.tc.execute("INSERT INTO legacy_ids VALUES('bs','episodes',?,?)", (n, 100 + n))
        self.tc.execute("INSERT INTO legacy_ids VALUES('bs','jobs',?,?)", (n, tid))
        if done and media:
            p = self.media / 'Ser' / f'S01E{n:02d}.mkv'
            p.parent.mkdir(exist_ok=True)
            p.write_bytes(b'video')
        return tid

    def args(self, *extra, apply=False):
        base = ['--legacy-db', self.legacy, '--target-db', self.target, *self.paths]
        if apply:
            base += ['--apply', '--backup', self.backup]
        return [str(a) for a in base + list(extra)]

    def run_tool(self, *extra, apply=False, now=NOW):
        # The fixture connections must be quiescent for real (apply proves no other writer).
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = tool.main(self.args(*extra, apply=apply), now=now)
        return code, out.getvalue(), err.getvalue()

    def rows(self):
        with contextlib.closing(sqlite3.connect(self.target)) as c:
            return {r[0]: r[1:] for r in c.execute(
                'SELECT id,status,attempts,rounds,done_at,file,media_file,package,link_uuids,queued_at,error FROM jobs')}

    def quiesce(self):
        """Close the fixture's own connections so apply sees no other writer."""
        self.tc.close()
        self.lc.close()

    def snapshot(self, uuids, generated=NOW - 5, package='pkg-9', finished=(), name='x.mkv', extra=None):
        links = [{'uuid': u, 'package': package, 'name': name, 'finished': u in finished,
                  'url': SECRET_URL} for u in uuids]
        p = self.root / 'snap.json'
        p.write_text(json.dumps({'generated_at': generated, 'source': 'jd-readonly', 'links': links, **(extra or {})}))
        return p


class DryRunTests(Base):
    def test_dry_run_is_default_and_writes_nothing(self):
        for n in (1, 2, 3):
            self.job(n)
        self.quiesce()
        before = (digest(self.target), hashlib.sha256(self.legacy.read_bytes()).hexdigest(),
                  sorted(os.listdir(self.root)), sorted(os.listdir(self.root / 'backup')))
        code, out, err = self.run_tool()
        self.assertEqual(code, 0, err)
        report = json.loads(out)
        self.assertEqual(report['mode'], 'dry-run')
        self.assertEqual(report['counts']['done_apply'], 3)
        self.assertEqual(before, (digest(self.target), hashlib.sha256(self.legacy.read_bytes()).hexdigest(),
                                  sorted(os.listdir(self.root)), sorted(os.listdir(self.root / 'backup'))))
        for forbidden in (str(self.root), '/output', '/media', 'pkg-', 'S01E'):
            self.assertNotIn(forbidden, out + err)

    def test_dry_run_works_on_live_wal_target_without_sidecar_creation(self):
        self.job(1)
        self.tc.commit()   # fixture connection stays OPEN: a live app is running
        code, out, err = self.run_tool()
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)['counts']['done_apply'], 1)
        self.assertEqual(self.rows()[5001][0], 'new')

    def test_cli_subprocess_dry_run(self):
        self.job(1)
        self.quiesce()
        r = subprocess.run([sys.executable, str(ROOT / 'tools/reconcile_legacy_progress.py'), *self.args()],
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout)['counts']['done_apply'], 1)

    def test_constants_match_shared_schema(self):
        self.assertEqual(tool.APPLICATION_ID, db.APPLICATION_ID)
        self.assertEqual(tool.SCHEMA_VERSION, db.SCHEMA_VERSION)

    def test_expect_done_guard(self):
        self.job(1); self.quiesce()
        code, out, err = self.run_tool('--expect-done', '41')
        self.assertEqual(code, 1)
        self.assertIn('expect', err.lower())


class ApplyDoneTests(Base):
    def assert_foreign_backup_sidecar_preserved(self,suffix):
        self.job(1); self.quiesce()
        pre = digest(self.target)
        side = Path(str(self.backup)+suffix)
        side.write_bytes(b'FOREIGN SIDECAR MUST SURVIVE')
        code,out,err = self.run_tool(apply=True)
        self.assertEqual(code,1)
        self.assertEqual(side.read_bytes(),b'FOREIGN SIDECAR MUST SURVIVE')
        self.assertFalse(self.backup.exists())
        self.assertEqual(digest(self.target),pre)

    def test_existing_backup_sidecar_wal_is_preserved(self):
        self.assert_foreign_backup_sidecar_preserved('-wal')

    def test_existing_backup_sidecar_shm_is_preserved(self):
        self.assert_foreign_backup_sidecar_preserved('-shm')

    def test_existing_backup_sidecar_journal_is_preserved(self):
        self.assert_foreign_backup_sidecar_preserved('-journal')

    def test_duplicate_planned_media_file_blocks_entire_apply(self):
        self.job(1)
        self.job(2,file='/output/Ser/S01E01.mkv',media_file='/media/Serien/Ser/S01E01.mkv')
        self.quiesce()
        pre = digest(self.target)
        code,out,err = self.run_tool(apply=True)
        self.assertEqual(code,1)
        self.assertIn('media_file_owned_elsewhere',out)
        self.assertEqual(digest(self.target),pre)
        self.assertFalse(self.backup.exists())

    def test_apply_bulk_41_copies_state_and_backs_up(self):
        for n in range(1, 42):
            self.job(n)
        self.quiesce()
        pre = digest(self.target)
        code, out, err = self.run_tool('--expect-done', '41', apply=True)
        self.assertEqual(code, 0, err)
        rows = self.rows()
        self.assertEqual(sum(1 for r in rows.values() if r[0] == 'done'), 41)
        self.assertEqual(rows[5007][:6], ('done', 2, 1, 1007, '/output/Ser/S01E07.mkv', '/media/Serien/Ser/S01E07.mkv'))
        with contextlib.closing(sqlite3.connect(self.target)) as c:
            self.assertEqual(c.execute('PRAGMA integrity_check').fetchone()[0], 'ok')
            self.assertEqual(c.execute('PRAGMA foreign_key_check').fetchall(), [])
            self.assertEqual(c.execute('PRAGMA journal_mode').fetchone()[0], 'wal')
        # verified, restorable SQLite backup of the PRE-apply state, private mode
        self.assertEqual(digest(self.backup), pre)
        self.assertEqual(stat.S_IMODE(self.backup.stat().st_mode), 0o600)
        with contextlib.closing(sqlite3.connect(self.backup)) as c:
            self.assertEqual(c.execute('PRAGMA integrity_check').fetchone()[0], 'ok')
            self.assertEqual(c.execute("SELECT count(*) FROM jobs WHERE status='done'").fetchone()[0], 0)
        report = json.loads(out)
        self.assertEqual(report['mode'], 'apply')
        self.assertTrue(report['backup_verified'])
        self.assertNotIn(str(self.root), out + err)

    def test_rerun_is_idempotent(self):
        for n in (1, 2):
            self.job(n)
        self.quiesce()
        self.assertEqual(self.run_tool(apply=True)[0], 0)
        after = digest(self.target)
        self.backup = self.root / 'backup' / 'second.db'     # an existing backup is never reused
        code, out, err = self.run_tool(apply=True)
        self.assertEqual(code, 0, err)
        self.assertFalse(self.backup.exists())               # nothing to change => no backup
        report = json.loads(out)
        self.assertEqual(report['counts']['done_already_applied'], 2)
        self.assertEqual(report['counts']['done_apply'], 0)
        self.assertEqual(after, digest(self.target))

    def test_provider_id_collision_uses_bound_mapping(self):
        tid = self.job(1)
        # same legacy old_id exists for AW and points at an AW target job: must never be touched
        self.tc.execute("INSERT INTO episodes(id,series_id,url,season,episode,first_seen) VALUES(900,2,'/aw',1,1,1)")
        self.tc.execute("INSERT INTO jobs(id,episode_id,lang,status,created_at) VALUES(9001,900,'de','new',1)")
        self.tc.execute("INSERT INTO legacy_ids VALUES('aw','jobs',1,9001)")
        self.quiesce()
        self.assertEqual(self.run_tool(apply=True)[0], 0)
        rows = self.rows()
        self.assertEqual(rows[tid][0], 'done')
        self.assertEqual(rows[9001][0], 'new')

    def test_mapping_to_foreign_provider_job_is_blocked(self):
        self.job(1)
        self.tc.execute("INSERT INTO episodes(id,series_id,url,season,episode,first_seen) VALUES(900,2,'/aw',1,1,1)")
        self.tc.execute("INSERT INTO jobs(id,episode_id,lang,status,created_at) VALUES(9001,900,'de','new',1)")
        self.tc.execute("UPDATE legacy_ids SET new_id=9001 WHERE provider='bs' AND entity='jobs' AND old_id=1")
        self.quiesce()
        pre = digest(self.target)
        code, out, err = self.run_tool(apply=True)
        self.assertEqual(code, 1)
        self.assertEqual(digest(self.target), pre)
        self.assertFalse(self.backup.exists())

    def test_identity_mismatch_blocks(self):
        self.job(1)
        self.tc.execute("UPDATE jobs SET lang='en' WHERE id=5001")
        self.quiesce()
        code, out, _ = self.run_tool()
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(out)['counts']['blocked'], 1)
        self.assertEqual(json.loads(out)['jobs'][0]['reason'], 'identity_mismatch')

    def test_newer_target_progress_is_never_regressed(self):
        self.job(1)
        self.job(2, target_status='done')                     # target finished by the new app (different data)
        self.tc.execute("UPDATE jobs SET done_at=5555,file='/output/new.mkv',media_file='/media/Serien/Ser/new.mkv' WHERE id=5002")
        self.job(3)
        self.tc.execute("UPDATE jobs SET attempts=4,error='newer failure' WHERE id=5003")   # newer progress
        self.quiesce()
        pre = self.rows()
        code, out, err = self.run_tool(apply=True)
        self.assertEqual(code, 1)                              # strict by default
        self.assertEqual(self.rows(), pre)
        self.assertFalse(self.backup.exists())
        code, out, err = self.run_tool('--skip-newer', apply=True)
        self.assertEqual(code, 0, err)
        rows = self.rows()
        self.assertEqual(rows[5001][0], 'done')
        self.assertEqual(rows[5002], pre[5002])
        self.assertEqual(rows[5003], pre[5003])

    def test_missing_or_bad_files_abort_before_any_write(self):
        self.job(1)
        self.job(2, media=False)
        self.quiesce()
        pre = digest(self.target)
        code, out, err = self.run_tool(apply=True)
        self.assertEqual(code, 1)
        self.assertEqual(digest(self.target), pre)
        self.assertFalse(self.backup.exists())
        code, out, _ = self.run_tool()
        reasons = {j['old_id']: j['reason'] for j in json.loads(out)['jobs']}
        self.assertEqual(reasons[2], 'media_file_missing')

    def test_empty_symlink_escape_and_unmapped_files_are_refused(self):
        self.job(1); self.job(2); self.job(3)
        (self.media / 'Ser' / 'S01E01.mkv').write_bytes(b'')
        outside = self.root / 'outside.mkv'
        outside.write_bytes(b'secret')
        (self.media / 'Ser' / 'S01E02.mkv').unlink()
        (self.media / 'Ser' / 'S01E02.mkv').symlink_to(outside)
        self.lc.execute("UPDATE jobs SET media_file='/etc/passwd' WHERE id=3"); self.lc.commit()
        self.quiesce()
        code, out, _ = self.run_tool()
        reasons = {j['old_id']: j['reason'] for j in json.loads(out)['jobs']}
        self.assertEqual(reasons, {1: 'media_file_invalid', 2: 'media_file_invalid', 3: 'media_file_unmapped'})

    def test_midtransaction_failure_rolls_back_everything(self):
        for n in (1, 2, 3):
            self.job(n)
        self.tc.execute("CREATE TRIGGER boom BEFORE UPDATE ON jobs WHEN NEW.id=5003 BEGIN SELECT RAISE(ABORT,'boom'); END")
        self.quiesce()
        pre = digest(self.target)
        code, out, err = self.run_tool(apply=True)
        self.assertEqual(code, 1)
        self.assertEqual(digest(self.target), pre)
        self.assertEqual(digest(self.backup), pre)             # backup kept for the operator
        self.assertNotIn(str(self.root), out + err)

    def test_existing_backup_is_refused_and_never_overwritten(self):
        self.job(1)
        self.quiesce()
        self.backup.write_bytes(b'precious')
        pre = digest(self.target)
        code, out, err = self.run_tool(apply=True)
        self.assertEqual(code, 1)
        self.assertEqual(self.backup.read_bytes(), b'precious')
        self.assertEqual(digest(self.target), pre)

    def test_apply_requires_backup_argument(self):
        self.job(1); self.quiesce()
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = tool.main(['--legacy-db', str(self.legacy), '--target-db', str(self.target), '--apply', *self.paths], now=NOW)
        self.assertEqual(code, 1)
        self.assertEqual(self.rows()[5001][0], 'new')

    def test_running_writer_fails_closed(self):
        self.job(1)
        self.tc.commit()
        # live app connection (even idle with a finished read) => writers not provably stopped
        self.tc.execute('SELECT count(*) FROM jobs').fetchall()
        pre = digest(self.target)
        code, out, err = self.run_tool(apply=True)
        self.assertEqual(code, 1)
        self.assertIn('writers', err.lower())
        self.assertEqual(self.rows()[5001][0], 'new')
        self.assertFalse(self.backup.exists())
        self.assertEqual(digest(self.target), pre)

    def test_writer_holding_write_lock_fails_closed(self):
        self.job(1)
        self.tc.commit()
        self.tc.execute('BEGIN IMMEDIATE')
        code, out, err = self.run_tool(apply=True)
        self.assertEqual(code, 1)
        self.assertFalse(self.backup.exists())
        self.tc.rollback()

    def test_file_mode_and_sidecar_permissions_preserved(self):
        self.job(1)
        self.quiesce()
        os.chmod(self.target, 0o640)
        self.assertEqual(self.run_tool(apply=True)[0], 0)
        self.assertEqual(stat.S_IMODE(self.target.stat().st_mode), 0o640)
        self.assertEqual(self.target.stat().st_uid, os.getuid())
        for suffix in ('-wal', '-shm'):
            side = Path(str(self.target) + suffix)
            if side.exists():
                self.assertEqual(stat.S_IMODE(side.stat().st_mode), 0o640)

    def test_wrong_database_identity_is_refused(self):
        self.job(1); self.quiesce()
        other = self.root / 'other.db'
        with contextlib.closing(sqlite3.connect(other)) as c:
            c.execute('create table jobs(id)')
        out, err = io.StringIO(), io.StringIO()
        argv = self.args(apply=True); argv[argv.index('--target-db') + 1] = str(other)
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            self.assertEqual(tool.main(argv, now=NOW), 1)


class QueuedTests(Base):
    """Old queued job: restore as queued with UUID evidence, or block the whole apply."""

    def setUp(self):
        super().setUp()
        self.job(1)
        self.tid = self.job(9, status='queued', package='pkg-9')   # uuids 91, 92

    def test_unresolved_queued_blocks_apply_but_dry_run_shows_done_plan(self):
        self.quiesce()
        pre = digest(self.target)
        code, out, err = self.run_tool()
        report = json.loads(out)
        self.assertEqual(code, 2)                                   # plan valid, queued blocker
        self.assertEqual(report['counts']['done_apply'], 1)
        self.assertEqual(report['queued'][0]['reason'], 'restore_not_requested')
        self.assertTrue(report['apply_blocked'])
        code, out, err = self.run_tool(apply=True)
        self.assertEqual(code, 1)
        self.assertEqual(digest(self.target), pre)                  # nothing, not even the 41-like done part
        self.assertFalse(self.backup.exists())
        self.assertEqual(self.rows()[self.tid][0], 'new')           # not unconditionally done/queued

    def test_restore_with_fresh_snapshot_preserves_reservation(self):
        snap = self.snapshot([91, 92], finished={92})
        self.quiesce()
        code, out, err = self.run_tool('--restore-queued', '9', '--jd-snapshot', snap, apply=True)
        self.assertEqual(code, 0, err)
        r = self.rows()[self.tid]
        self.assertEqual((r[0], r[6], json.loads(r[7]), r[8]), ('queued', 'pkg-9', [91, 92], 909))
        self.assertEqual(self.rows()[5001][0], 'done')
        with contextlib.closing(sqlite3.connect(self.target)) as c:
            self.assertEqual(c.execute('SELECT count(*) FROM download_links').fetchone()[0], 0)
            self.assertEqual(c.execute('SELECT count(*) FROM download_groups').fetchone()[0], 0)
        report = json.loads(out)
        self.assertEqual(report['queued'][0]['uuid_count'], 2)
        self.assertEqual(report['queued'][0]['finished_count'], 1)
        for forbidden in (SECRET_URL, 'secret-token', 'pkg-9', str(self.root)):
            self.assertNotIn(forbidden, out + err)
        # rerun: nothing more to do, no second backup attempt
        self.backup = self.root / 'backup' / 'second.db'
        code, out, err = self.run_tool('--restore-queued', '9', '--jd-snapshot', snap, apply=True)
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)['queued'][0]['action'], 'noop')

    def test_restore_never_marks_done_even_if_finished(self):
        snap = self.snapshot([91, 92], finished={91, 92})
        self.quiesce()
        self.assertEqual(self.run_tool('--restore-queued', '9', '--jd-snapshot', snap, apply=True)[0], 0)
        self.assertEqual(self.rows()[self.tid][0], 'queued')

    def test_stale_or_future_snapshot_blocks(self):
        self.quiesce()
        for gen in (NOW - 10_000, NOW + 10_000):
            snap = self.snapshot([91, 92], generated=gen)
            code, out, err = self.run_tool('--restore-queued', '9', '--jd-snapshot', snap, apply=True)
            self.assertEqual(code, 1)
            self.assertEqual(self.rows()[self.tid][0], 'new')

    def test_missing_uuid_or_package_mismatch_blocks(self):
        self.quiesce()
        for snap in (self.snapshot([91]), self.snapshot([91, 92], package='other')):
            code, out, _ = self.run_tool('--restore-queued', '9', '--jd-snapshot', snap)
            self.assertEqual(code, 2)
            self.assertIn(json.loads(out)['queued'][0]['reason'], {'jd_link_missing', 'jd_package_mismatch'})
            self.assertEqual(self.rows()[self.tid][0], 'new')

    def test_restore_without_snapshot_is_refused(self):
        self.quiesce()
        code, out, err = self.run_tool('--restore-queued', '9')
        self.assertEqual(code, 1)

    def test_duplicate_uuid_owner_blocks_restore(self):
        other = self.job(7)
        self.tc.execute('UPDATE jobs SET link_uuids=? WHERE id=?', (json.dumps([92]), other))
        self.quiesce()
        code, out, _ = self.run_tool('--restore-queued', '9', '--jd-snapshot', self.snapshot([91, 92]))
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(out)['queued'][0]['reason'], 'uuid_owned_elsewhere')

    def test_existing_download_link_blocks_restore(self):
        self.tc.execute("INSERT INTO download_groups(id,provider_id,group_key) VALUES(1,'bs','k')")
        self.tc.execute("INSERT INTO download_links(uuid,group_id) VALUES(91,1)")
        self.quiesce()
        code, out, _ = self.run_tool('--restore-queued', '9', '--jd-snapshot', self.snapshot([91, 92]))
        self.assertEqual(json.loads(out)['queued'][0]['reason'], 'uuid_owned_elsewhere')

    def test_target_already_queued_by_new_app_is_not_duplicated(self):
        self.tc.execute("UPDATE jobs SET status='queued',link_uuids='[777]',package='newpkg',queued_at=5 WHERE id=?", (self.tid,))
        self.quiesce()
        code, out, _ = self.run_tool('--restore-queued', '9', '--jd-snapshot', self.snapshot([91, 92]), '--skip-newer')
        self.assertEqual(json.loads(out)['queued'][0]['action'], 'skip')
        self.assertEqual(json.loads(self.rows()[self.tid][7]), [777])

    def test_progressed_target_blocks_restore_by_default(self):
        self.tc.execute("UPDATE jobs SET attempts=1 WHERE id=?", (self.tid,))
        self.quiesce()
        code, out, _ = self.run_tool('--restore-queued', '9', '--jd-snapshot', self.snapshot([91, 92]))
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(out)['queued'][0]['reason'], 'target_has_progress')

    def test_restore_of_unknown_or_non_queued_job_is_refused(self):
        self.quiesce()
        code, out, err = self.run_tool('--restore-queued', '1', '--jd-snapshot', self.snapshot([91, 92]))
        self.assertEqual(code, 1)


if __name__ == '__main__':
    unittest.main()
