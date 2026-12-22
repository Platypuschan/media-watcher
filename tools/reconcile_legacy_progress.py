#!/usr/bin/env python3
"""Offline, dry-run-first reconciliation of legacy BS job progress into the shared media-watcher DB.

Why: the importer imported legacy BS jobs, but completed legacy jobs may show as 'new' in the
target (source file moved, so they would be re-downloaded). This host-side tool copies the
legacy *done* state onto the matching target job and, only on explicit request with fresh native
JDownloader evidence, restores a legacy *queued* job as a durable queued reservation.

Safety contract (all enforced, all tested):
* Default is a dry run: private byte-copy snapshots opened mode=ro, no backup, no writes.
* Mapping is provider bound (legacy_ids provider='bs'); series provider, slug, season, episode
  and language must match; the target job must still be pristine ('new', no progress).
* Newer target progress is never overwritten (blocks apply; --skip-newer leaves it untouched).
* A legacy queued job whose target is still 'new' blocks the whole apply unless explicitly
  restored (--restore-queued OLD_ID --jd-snapshot FILE) from a fresh, read-only snapshot that
  proves every UUID is present with the same package. Nothing is ever marked done from a
  queued job and no JDownloader data is invented (the app's own poller adopts the links).
* --apply needs --backup (new file, mode 0600, SQLite backup API, verified) and proof that no
  other SQLite connection exists: an EXCLUSIVE WAL lock is taken and held until commit.
* One IMMEDIATE transaction, every UPDATE guarded and row-count checked, rollback on any error.
* Reports contain counts and numeric job IDs only: no paths, packages, UUIDs, URLs or tokens.
* Media files must be regular, non-empty and resolve (symlinks included) inside a mapped root.
"""
import argparse
import contextlib
import hashlib
import json
import os
import sqlite3
import stat
import sys
import tempfile
import time
from pathlib import Path

APPLICATION_ID = 0x4d575432   # pinned to media_watcher.db by the tests
SCHEMA_VERSION = 1
PROVIDER = 'bs'
DEFAULT_MAPS = ('/output=/mnt/cold-storage/downloads/aw-watch',
                '/media/Serien=/mnt/cold-storage/jellyfin-media/Serien')
SKIPPABLE = {'target_not_new', 'target_has_progress'}
MAX_SNAPSHOT_BYTES = 16 * 1024 * 1024
JOB_COLUMNS = 'id episode_id lang status attempts rounds next_try package link_uuids created_at queued_at stuck_since done_at error file media_file move_error submission_token'.split()


class Refuse(Exception):
    """Safe diagnostic; never carries paths or data. `report` optionally holds a sanitized plan."""
    report = None


def require(cond, message):
    if not cond:
        raise Refuse(message)


def is_int(v):
    return type(v) is int


# ---------------------------------------------------------------- snapshots / locking
def read_bytes(path):
    try:
        return path.read_bytes()
    except OSError:
        raise Refuse('Cannot read database file') from None


def snapshot_ro(path, scratch, name):
    """Private, stable byte copy of DB(+WAL) opened mode=ro; the source is only read."""
    path = Path(path)
    require(path.is_file(), 'Database file not found')
    journal = Path(str(path) + '-journal')
    require(not journal.exists() or not read_bytes(journal), 'Unrecovered rollback journal')
    wal = Path(str(path) + '-wal')
    for _ in range(5):
        files = [path] + ([wal] if wal.exists() else [])
        before = {p: read_bytes(p) for p in files}
        copy = Path(scratch) / name
        copy.write_bytes(before[path])
        side = Path(str(copy) + '-wal')
        if wal in before:
            side.write_bytes(before[wal])
        elif side.exists():
            side.unlink()
        if before == {p: read_bytes(p) for p in files} and wal.exists() == (wal in before):
            break
    else:
        raise Refuse('Database kept changing while snapshotting')
    conn = sqlite3.connect(copy.as_uri() + '?mode=ro', uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def digest_database(conn):
    h = hashlib.sha256()
    tables = sorted(r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"))
    for t in tables:
        h.update(t.encode() + b'\0')
        for row in conn.execute(f'SELECT * FROM "{t}" ORDER BY rowid'):
            h.update(json.dumps(list(row), default=repr).encode() + b'\n')
    return h.hexdigest()


def check_target_identity(conn):
    require(conn.execute('PRAGMA application_id').fetchone()[0] == APPLICATION_ID
            and conn.execute('PRAGMA user_version').fetchone()[0] == SCHEMA_VERSION,
            'Target is not a shared media-watcher database')
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    require({'jobs', 'episodes', 'series', 'legacy_ids', 'download_links'} <= tables, 'Target schema incomplete')
    cols = {r[1] for r in conn.execute('PRAGMA table_info(jobs)')}
    require(set(JOB_COLUMNS) <= cols, 'Target jobs columns incomplete')


def lock_target(path):
    """Exclusive WAL lock: only succeeds when no other SQLite connection (reader or writer) exists."""
    path = Path(path)
    require(path.is_file(), 'Database file not found')
    conn = None
    try:
        conn = sqlite3.connect(path.as_uri() + '?mode=rw', uri=True, isolation_level=None, timeout=0)
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA locking_mode=EXCLUSIVE')
        conn.execute('BEGIN IMMEDIATE')
        require(conn.execute('PRAGMA journal_mode').fetchone()[0] == 'wal', 'Target is not in WAL mode')
        # In exclusive locking mode the WAL lock stays held after COMMIT until close(), so no
        # other connection can attach for the rest of the run (checked by the tests). The commit
        # is needed because sqlite3's backup() busy-loops forever from inside a write transaction.
        conn.execute('COMMIT')
        return conn
    except sqlite3.Error:
        if conn is not None:
            conn.close()
        raise Refuse('Target database is in use; watcher writers are not provably stopped') from None
    except Refuse:
        if conn is not None:
            conn.close()
        raise


# ---------------------------------------------------------------- legacy / snapshot input
def read_legacy(path, scratch):
    conn = snapshot_ro(path, scratch, 'legacy.db')
    with contextlib.closing(conn):
        require(conn.execute('PRAGMA integrity_check').fetchone()[0] == 'ok', 'Legacy integrity check failed')
        cols = lambda t: {r[1] for r in conn.execute(f'PRAGMA table_info({t})')}
        require('specials' in cols('series') and 'films' not in cols('series') and 'aw_id' not in cols('episodes')
                and {'rounds', 'file', 'media_file', 'link_uuids'} <= cols('jobs'), 'Not a legacy BS database')
        jobs = {}
        for r in conn.execute('''SELECT j.id,j.episode_id,j.lang,j.status,j.attempts,j.rounds,j.package,j.link_uuids,
                j.queued_at,j.done_at,j.file,j.media_file,e.season,e.episode,s.slug
                FROM jobs j JOIN episodes e ON e.id=j.episode_id JOIN series s ON s.id=e.series_id
                WHERE j.status IN ('done','queued') ORDER BY j.id'''):
            row = dict(r)
            for k in ('id', 'episode_id', 'attempts', 'rounds', 'season', 'episode'):
                require(is_int(row[k]), 'Invalid legacy value')
            for k in ('queued_at', 'done_at'):
                require(row[k] is None or is_int(row[k]), 'Invalid legacy value')
            for k in ('lang', 'slug'):
                require(isinstance(row[k], str) and row[k], 'Invalid legacy value')
            jobs[row['id']] = row
        return jobs


def parse_uuids(raw):
    try:
        values = json.loads(raw) if raw else None
    except (ValueError, TypeError):
        return None
    if (not isinstance(values, list) or not values or len(set(map(repr, values))) != len(values)
            or not all(is_int(v) and 0 < v <= 9223372036854775807 for v in values)):
        return None
    return values


def load_jd_snapshot(path, now, max_age):
    path = Path(path)
    try:
        require(path.is_file() and path.stat().st_size <= MAX_SNAPSHOT_BYTES, 'JD snapshot unreadable')
        data = json.loads(path.read_bytes())
    except (OSError, ValueError):
        raise Refuse('JD snapshot unreadable') from None
    require(isinstance(data, dict) and isinstance(data.get('links'), list), 'JD snapshot malformed')
    gen = data.get('generated_at')
    require(type(gen) in (int, float), 'JD snapshot lacks generated_at')
    require(-60 <= now - gen <= max_age, 'JD snapshot is not fresh')
    links = {}
    for link in data['links']:
        require(isinstance(link, dict) and is_int(link.get('uuid')) and link['uuid'] not in links, 'JD snapshot malformed')
        links[link['uuid']] = link
    return links


# ---------------------------------------------------------------- paths
def parse_maps(specs):
    maps = []
    for spec in specs or DEFAULT_MAPS:
        prefix, sep, root = spec.partition('=')
        require(sep and prefix.startswith('/') and os.path.normpath(prefix) == prefix and prefix != '/', 'Invalid --path-map')
        real = os.path.realpath(root)
        require(os.path.isabs(root) and os.path.isdir(real), 'Path-map root is not a directory')
        maps.append((prefix, real))
    return sorted(maps, key=lambda m: -len(m[0]))


def plain_path(value):
    return isinstance(value, str) and value.startswith('/') and '\0' not in value and os.path.normpath(value) == value


def check_media(value, maps):
    """None when ok, else a reason code. Reads only a stat of a validated path inside a mapped root."""
    if not plain_path(value):
        return 'media_file_invalid'
    for prefix, root in maps:
        if value.startswith(prefix + '/'):
            host = os.path.join(root, value[len(prefix) + 1:])
            break
    else:
        return 'media_file_unmapped'
    real = os.path.realpath(host)
    if not os.path.lexists(host):
        return 'media_file_missing'
    if real != root and not real.startswith(root + '/'):
        return 'media_file_invalid'
    try:
        st = os.stat(real)
    except OSError:
        return 'media_file_missing'
    return None if stat.S_ISREG(st.st_mode) and st.st_size > 0 else 'media_file_invalid'


# ---------------------------------------------------------------- planning
PRISTINE = ("status='new' AND attempts=0 AND rounds=0 AND done_at IS NULL AND file IS NULL AND media_file IS NULL "
            "AND package IS NULL AND link_uuids IS NULL AND queued_at IS NULL AND submission_token IS NULL AND error IS NULL "
            "AND stuck_since IS NULL AND move_error IS NULL")


def item(kind, old, new, action, reason, **extra):
    return dict(kind=kind, old_id=old, new_id=new, action=action, reason=reason, **extra)


def pristine(t):
    return (t['status'] == 'new' and not t['attempts'] and not t['rounds'] and t['done_at'] is None
            and t['file'] is None and t['media_file'] is None and t['package'] is None and t['link_uuids'] is None
            and t['queued_at'] is None and t['submission_token'] is None and t['error'] is None
            and t['stuck_since'] is None and t['move_error'] is None)


def build_plan(legacy, conn, maps, args, jd_links, restore):
    """Pure read of `conn` (snapshot or locked target). Returns plan items sorted by kind/id."""
    try:
        jobs_map = dict(conn.execute("SELECT old_id,new_id FROM legacy_ids WHERE provider=? AND entity='jobs'", (PROVIDER,)).fetchall())
        eps_map = dict(conn.execute("SELECT old_id,new_id FROM legacy_ids WHERE provider=? AND entity='episodes'", (PROVIDER,)).fetchall())
    except sqlite3.Error:
        raise Refuse('Target has no usable legacy_ids mapping') from None
    owners = {}   # uuid -> owning target job id / 'link'
    bad_owner_data = False
    for r in conn.execute('SELECT id,link_uuids FROM jobs WHERE link_uuids IS NOT NULL'):
        vals = parse_uuids(r['link_uuids'])
        if vals is None:
            bad_owner_data = True
        for u in vals or []:
            owners.setdefault(u, set()).add(r['id'])
    for r in conn.execute('SELECT uuid FROM download_links'):
        owners.setdefault(r['uuid'], set()).add('link')
    seen_targets, claimed, claimed_media = set(), set(), set()
    items = []
    for old in sorted(legacy):
        L = legacy[old]
        kind = L['status']
        new = jobs_map.get(old)
        if kind == 'queued' and old not in restore:
            kind_req = False
        else:
            kind_req = True
        if new is None:
            items.append(item(kind, old, None, 'blocked', 'unmapped')); continue
        if new in seen_targets:
            items.append(item(kind, old, new, 'blocked', 'duplicate_target')); continue
        seen_targets.add(new)
        T = conn.execute('''SELECT j.*,e.season AS season,e.episode AS episode,s.slug AS slug,s.provider_id AS provider_id
                FROM jobs j JOIN episodes e ON e.id=j.episode_id JOIN series s ON s.id=e.series_id WHERE j.id=?''', (new,)).fetchone()
        if T is None or T['provider_id'] != PROVIDER:
            items.append(item(kind, old, new, 'blocked', 'provider_mismatch')); continue
        if (T['slug'], T['season'], T['episode'], T['lang']) != (L['slug'], L['season'], L['episode'], L['lang']) \
                or eps_map.get(L['episode_id']) not in (None, T['episode_id']):
            items.append(item(kind, old, new, 'blocked', 'identity_mismatch')); continue
        newer = 'skip' if args.skip_newer else 'blocked'
        if kind == 'done':
            if T['status'] == 'done' and (T['done_at'], T['file'], T['media_file']) == (L['done_at'], L['file'], L['media_file']):
                items.append(item(kind, old, new, 'noop', 'already_applied')); continue
            if T['status'] != 'new':
                items.append(item(kind, old, new, newer, 'target_not_new')); continue
            if not pristine(T):
                items.append(item(kind, old, new, newer, 'target_has_progress')); continue
            if not plain_path(L['file']):
                items.append(item(kind, old, new, 'blocked', 'file_path_invalid')); continue
            if L['done_at'] is None:
                items.append(item(kind, old, new, 'blocked', 'legacy_incomplete')); continue
            bad = check_media(L['media_file'], maps)
            if bad:
                items.append(item(kind, old, new, 'blocked', bad)); continue
            dup = conn.execute('SELECT 1 FROM jobs WHERE media_file=? AND id<>?', (L['media_file'], new)).fetchone()
            if dup or L['media_file'] in claimed_media:
                items.append(item(kind, old, new, 'blocked', 'media_file_owned_elsewhere')); continue
            claimed_media.add(L['media_file'])
            items.append(item(kind, old, new, 'apply', 'ok', values=dict(
                attempts=L['attempts'], rounds=L['rounds'], package=L['package'], queued_at=L['queued_at'],
                done_at=L['done_at'], file=L['file'], media_file=L['media_file'])))
            continue
        # ---- legacy queued
        uuids = parse_uuids(L['link_uuids'])
        meta = dict(uuid_count=len(uuids or []), finished_count=0, finished_video_count=0)
        if not kind_req:
            if T['status'] == 'new':
                items.append(item(kind, old, new, 'blocked', 'restore_not_requested', **meta))
            else:
                items.append(item(kind, old, new, 'skip', 'target_not_new', **meta))
            continue
        if uuids is None or not L['package'] or L['queued_at'] is None:
            items.append(item(kind, old, new, 'blocked', 'legacy_incomplete', **meta)); continue
        if T['status'] == 'queued' and parse_uuids(T['link_uuids']) == uuids and T['package'] == L['package'] \
                and T['queued_at'] == L['queued_at']:
            items.append(item(kind, old, new, 'noop', 'already_applied', **meta)); continue
        if T['status'] != 'new':
            items.append(item(kind, old, new, newer, 'target_not_new', **meta)); continue
        if not pristine(T):
            items.append(item(kind, old, new, newer, 'target_has_progress', **meta)); continue
        if bad_owner_data or any(owners.get(u, set()) - {new} for u in uuids) or claimed & set(uuids):
            items.append(item(kind, old, new, 'blocked', 'uuid_owned_elsewhere', **meta)); continue
        present = [jd_links.get(u) for u in uuids]
        if any(p is None for p in present):
            items.append(item(kind, old, new, 'blocked', 'jd_link_missing', **meta)); continue
        if any(p.get('package') != L['package'] for p in present):
            items.append(item(kind, old, new, 'blocked', 'jd_package_mismatch', **meta)); continue
        fin = [p for p in present if p.get('finished') is True]
        meta['finished_count'] = len(fin)
        meta['finished_video_count'] = sum(1 for p in fin if os.path.splitext(str(p.get('name') or ''))[1].lstrip('.').lower() in args.video_ext)
        claimed |= set(uuids)
        items.append(item(kind, old, new, 'apply', 'ok', values=dict(
            link_uuids=json.dumps(uuids), package=L['package'], queued_at=L['queued_at']), **meta))
    return items


def summarize(items, mode, extra=None):
    def n(kind, action):
        return sum(1 for i in items if i['kind'] == kind and i['action'] == action)
    counts = {
        'done_total': sum(1 for i in items if i['kind'] == 'done'),
        'done_apply': n('done', 'apply'), 'done_already_applied': n('done', 'noop'), 'done_skip': n('done', 'skip'),
        'queued_total': sum(1 for i in items if i['kind'] == 'queued'),
        'queued_restore': n('queued', 'apply'), 'queued_noop': n('queued', 'noop'), 'queued_skip': n('queued', 'skip'),
        'queued_unresolved': sum(1 for i in items if i['reason'] == 'restore_not_requested'),
        'blocked': sum(1 for i in items if i['action'] == 'blocked')}
    public = [{k: v for k, v in i.items() if k != 'values'} for i in items]
    report = {'mode': mode, 'counts': counts, 'apply_blocked': counts['blocked'] > 0,
              'jobs': [i for i in public if i['kind'] == 'done'], 'queued': [i for i in public if i['kind'] == 'queued']}
    report.update(extra or {})
    return report


# ---------------------------------------------------------------- apply
def make_backup(conn, backup):
    require(not any(os.path.lexists(str(backup)+suffix) for suffix in ('-wal','-shm','-journal')),
            'Backup sidecar already exists; refusing to touch unrelated files')
    try:
        fd = os.open(backup, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        raise Refuse('Backup file already exists; refusing to overwrite') from None
    except OSError:
        raise Refuse('Cannot create backup file') from None
    os.close(fd)
    ok = False
    try:
        expected = digest_database(conn)
        with contextlib.closing(sqlite3.connect(backup)) as dst:
            conn.backup(dst)
            dst.execute('PRAGMA journal_mode=DELETE')
            require(dst.execute('PRAGMA integrity_check').fetchone()[0] == 'ok', 'Backup integrity check failed')
            require(digest_database(dst) == expected, 'Backup content verification failed')
        for suffix in ('-wal', '-shm', '-journal'):
            Path(str(backup) + suffix).unlink(missing_ok=True)
        with open(backup, 'rb') as f:
            os.fsync(f.fileno())
        ok = True
    finally:
        if not ok:
            for suffix in ('', '-wal', '-shm', '-journal'):
                Path(str(backup) + suffix).unlink(missing_ok=True)


def apply_plan(conn, items):
    for i in items:
        if i['action'] != 'apply':
            continue
        v = i['values']
        if i['kind'] == 'done':
            cur = conn.execute(f'''UPDATE jobs SET status='done',attempts=?,rounds=?,package=?,queued_at=?,done_at=?,file=?,
                media_file=?,error=NULL,move_error=NULL,stuck_since=NULL WHERE id=? AND {PRISTINE}''',
                (v['attempts'], v['rounds'], v['package'], v['queued_at'], v['done_at'], v['file'], v['media_file'], i['new_id']))
        else:
            cur = conn.execute(f'''UPDATE jobs SET status='queued',link_uuids=?,package=?,queued_at=?,error=NULL,stuck_since=NULL
                WHERE id=? AND {PRISTINE}''', (v['link_uuids'], v['package'], v['queued_at'], i['new_id']))
        require(cur.rowcount == 1, 'Guarded update affected an unexpected row count')


def run(args, now):
    if args.restore_queued:
        require(args.jd_snapshot is not None, '--restore-queued needs --jd-snapshot')
    if args.apply:
        require(args.backup is not None, '--apply needs --backup')
        require(not os.path.lexists(args.backup), 'Backup file already exists; refusing to overwrite')
        require(Path(args.backup).resolve() != Path(args.target_db).resolve(), 'Backup must not be the target')
    maps = parse_maps(args.path_map)
    jd = load_jd_snapshot(args.jd_snapshot, now, args.snapshot_max_age) if args.jd_snapshot else {}
    restore = set(args.restore_queued or [])
    with tempfile.TemporaryDirectory(prefix='reconcile-') as scratch:
        legacy = read_legacy(args.legacy_db, scratch)
        require(restore <= {k for k, v in legacy.items() if v['status'] == 'queued'}, 'Restore id is not a legacy queued job')
        done_n = sum(1 for v in legacy.values() if v['status'] == 'done')
        require(args.expect_done is None or done_n == args.expect_done, 'Legacy done count differs from --expect-done')
        if not args.apply:
            with contextlib.closing(snapshot_ro(args.target_db, scratch, 'target.db')) as conn:
                check_target_identity(conn)
                items = build_plan(legacy, conn, maps, args, jd, restore)
            report = summarize(items, 'dry-run')
            return report, (2 if report['apply_blocked'] else 0)
        conn = lock_target(args.target_db)
        try:
            check_target_identity(conn)
            items = build_plan(legacy, conn, maps, args, jd, restore)
            report = summarize(items, 'apply', {'backup_verified': False})
            if report['apply_blocked']:
                err = Refuse('Plan has blockers (including unresolved legacy queued jobs); nothing was changed')
                err.report = report
                raise err
            if any(i['action'] == 'apply' for i in items):
                make_backup(conn, args.backup)
                report['backup_verified'] = True
                conn.execute('BEGIN IMMEDIATE')
                apply_plan(conn, items)
                require(not conn.execute('PRAGMA foreign_key_check').fetchall()
                        and conn.execute('PRAGMA integrity_check').fetchone()[0] == 'ok', 'Post-apply validation failed')
                conn.commit()
            return report, 0
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise
        finally:
            conn.close()


def main(argv=None, now=None):
    p = argparse.ArgumentParser(description='Dry-run-first reconciliation of legacy BS progress. Dry run unless --apply.')
    p.add_argument('--legacy-db', type=Path, required=True)
    p.add_argument('--target-db', type=Path, required=True)
    p.add_argument('--path-map', action='append', metavar='CONTAINER_PREFIX=HOST_ROOT')
    p.add_argument('--apply', action='store_true', help='write; requires --backup and stopped watcher writers')
    p.add_argument('--backup', type=Path, help='NEW file for the verified pre-apply SQLite backup (mode 0600)')
    p.add_argument('--expect-done', type=int)
    p.add_argument('--skip-newer', action='store_true', help='leave targets with newer progress untouched instead of blocking')
    p.add_argument('--restore-queued', type=int, action='append', metavar='OLD_JOB_ID')
    p.add_argument('--jd-snapshot', type=Path, help='fresh read-only JSON {generated_at, links:[{uuid,package,name,finished}]}')
    p.add_argument('--snapshot-max-age', type=int, default=300)
    p.add_argument('--video-ext', default='mkv,mp4,avi,m4v,mov')
    try:
        args = p.parse_args(argv)
    except SystemExit as exc:
        return 1 if exc.code else 0
    args.video_ext = set(args.video_ext.lower().split(','))
    try:
        report, code = run(args, time.time() if now is None else now)
    except Refuse as exc:
        if exc.report is not None:
            print(json.dumps(exc.report, indent=1, sort_keys=True))
        print('Refused: ' + str(exc), file=sys.stderr)
        return 1
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError) as exc:
        print('Refused: unexpected ' + type(exc).__name__ + '; nothing further was changed', file=sys.stderr)
        return 1
    print(json.dumps(report, indent=1, sort_keys=True))
    return code


if __name__ == '__main__':
    sys.exit(main())
