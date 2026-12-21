"""Offline, fail-closed migration from AW/BS SQLite and optional JDCTL state.

Only source bytes are read: SQLite opens private copies in mode=ro so recovery of
WAL read indices can never create or change a source -shm file. A double byte
comparison detects changes while copying; sources must be offline/quiescent.
"""
import argparse
import contextlib
import hashlib
import json
import math
import os
from pathlib import Path
import sqlite3
import sys
import tempfile


class ImportFailure(Exception):
    """A safe diagnostic, containing no legacy values or credentials."""


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)


def parse_json(raw):
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ImportFailure('Duplicate JSON keys are not supported')
            result[key] = value
        return result
    try:
        return json.loads(raw, object_pairs_hook=pairs,
                          parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
    except (ValueError, TypeError, UnicodeError):
        raise ImportFailure('Invalid JSON input') from None


def require(condition, message):
    if not condition:
        raise ImportFailure(message)


def identifier(value):
    require(type(value) is int and 0 < value <= 9223372036854775807, 'Invalid external UUID')
    return value


def json_list(raw, uuids=False):
    if raw is None:
        return []
    values = parse_json(raw)
    require(isinstance(values, list), 'Expected a JSON array')
    if uuids:
        for value in values:
            identifier(value)
        require(len(set(values)) == len(values), 'Repeated UUID in job')
    else:
        require(all(isinstance(v, str) and v for v in values), 'Invalid language list')
    return values


TABLE_COLUMNS = {
    'series': set('id slug title languages handle films specials start_season start_episode active added_at last_full_sync'.split()),
    'episodes': set('id series_id aw_id url season episode title ignored first_seen'.split()),
    'episode_langs': set('episode_id lang path first_seen'.split()),
    'jobs': set('id episode_id lang status attempts rounds next_try package link_uuids created_at queued_at stuck_since done_at error file media_file move_error'.split()),
    'jellyfin_pending': {'path'}, 'meta': {'key', 'value'},
}
REQUIRED = {
    'series': set('id slug title languages start_season start_episode active added_at last_full_sync'.split()),
    'episodes': set('id series_id url season episode title ignored first_seen'.split()),
    'episode_langs': {'episode_id', 'lang', 'first_seen'},
    'jobs': set('id episode_id lang status attempts next_try package link_uuids created_at queued_at stuck_since done_at error'.split()),
    'jellyfin_pending': {'path'}, 'meta': {'key', 'value'},
}
PREFERENCES = set('hosters_per_try jd_add_timeout base_url languages upgrade_language full_sync_hours request_delay user_agent resolve_redirects host_order max_queue_per_run max_active download_dir package_name failed_grace_minutes max_attempts retry_minutes remove_failed_links max_job_minutes defer_hours max_rounds media_dir video_extensions media_path media_name jellyfin_url jellyfin_api_key jellyfin_media_dir jellyfin_settle_seconds jellyfin_max_wait_minutes problem_minutes stall_minutes max_link_minutes cleanup_fallbacks autostart autopush fail_pattern problem_pattern'.split())
# Runtime-effective provider preferences; tests pin this to media_watcher.config.PROVIDER_KEYS.
# The importer image has no media_watcher.config, so validation is deliberately local.
UNSUPPORTED_PREFERENCES = set('full_sync_hours jd_add_timeout max_queue_per_run max_active package_name remove_failed_links cleanup_fallbacks autostart autopush fail_pattern problem_pattern'.split())
EFFECTIVE_PREFERENCES = PREFERENCES - UNSUPPORTED_PREFERENCES
ADMIN_KEYS = set('db jd_add jdctl jd_api jd_web api web_user web_password web_host web_port host port runtime_dir'.split())


def file_bytes(path):
    try:
        require(path.is_file(), 'Input is not a readable regular file')
        return path.read_bytes()
    except OSError:
        raise ImportFailure('Cannot read input file') from None


def read_database(path, provider, scratch):
    """Materialize one stable offline DB+WAL image without touching SQLite sources."""
    wal = Path(str(path) + '-wal')
    journal = Path(str(path) + '-journal')
    require(not journal.exists() or not file_bytes(journal),
            'Unrecovered rollback journal; recover a separate source copy with the legacy application first')
    originals = [path] + ([wal] if wal.exists() else [])
    before = {p: file_bytes(p) for p in originals}
    target = scratch / (provider + '.db')
    target.write_bytes(before[path])
    if wal in before:
        Path(str(target) + '-wal').write_bytes(before[wal])
    require(before == {p: file_bytes(p) for p in originals} and wal.exists() == (wal in before),
            'Source changed during snapshot; stop legacy writers first')
    with contextlib.closing(sqlite3.connect(target.as_uri() + '?mode=ro', uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute('BEGIN')
        require(conn.execute('PRAGMA integrity_check').fetchone()[0] == 'ok', 'Source integrity check failed')
        require(not conn.execute('PRAGMA foreign_key_check').fetchall(), 'Source foreign key check failed')
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}
        require(tables == set(TABLE_COLUMNS), 'Unknown or incomplete legacy schema')
        data = {}
        for table in sorted(tables):
            columns = {r[1] for r in conn.execute(f'PRAGMA table_info({table})')}
            require(REQUIRED[table] <= columns <= TABLE_COLUMNS[table], 'Unsupported legacy columns')
            if table == 'series':
                require(('films' if provider == 'aw' else 'specials') in columns,
                        'Legacy database does not match provider')
            if table == 'episodes' and provider == 'bs':
                require('aw_id' not in columns, 'Legacy database does not match provider')
            if table == 'episode_langs' and provider == 'bs':
                require('path' in columns, 'Missing BS language path')
            rows = [dict(row) for row in conn.execute(f'SELECT * FROM {table}')]
            integer_columns = set('id series_id episode_id aw_id films specials start_season start_episode active added_at last_full_sync season episode ignored first_seen attempts rounds next_try created_at queued_at stuck_since done_at'.split())
            nullable = {'aw_id', 'last_full_sync', 'queued_at', 'stuck_since', 'done_at',
                        'languages', 'handle', 'title', 'package', 'link_uuids', 'error', 'file',
                        'media_file', 'move_error', 'value'}
            for row in rows:
                for column, value in row.items():
                    if value is None:
                        require(column in nullable, 'Missing required legacy value')
                    elif column in integer_columns:
                        require(type(value) is int, 'Invalid legacy integer value')
                    else:
                        require(isinstance(value, str), 'Invalid legacy text value')
            # Bytes/BLOB data is not silently converted to strings.
            try:
                data[table] = sorted(rows, key=canonical)
            except (TypeError, ValueError):
                raise ImportFailure('Unsupported legacy data type') from None
        return data


def put(conn, table, values):
    names = ','.join(values)
    cursor = conn.execute(f"INSERT INTO {table} ({names}) VALUES ({','.join('?' for _ in values)})", tuple(values.values()))
    return cursor.lastrowid


def metadata(conn, key, value):
    put(conn, 'meta', {'key': key, 'value': value})


def map_rows(conn, provider, data, uuid_jobs):
    mappings = {}
    for table in ('series', 'episodes', 'jobs'):
        mapping = mappings[table] = {}
        for row in sorted(data[table], key=lambda r: r['id']):
            old = row['id']
            require(type(old) is int and old not in mapping, 'Invalid or duplicate legacy ID')
            values = dict(row)
            del values['id']
            if table == 'series':
                json_list(values.get('languages'))
                values['provider_id'] = provider
                values['include_extras'] = values.pop('films' if provider == 'aw' else 'specials')
            elif table == 'episodes':
                require(row['series_id'] in mappings['series'], 'Orphan legacy episode')
                values['series_id'] = mappings['series'][row['series_id']]
                values['source_id'] = str(values.pop('aw_id')) if values.get('aw_id') is not None else None
                values.pop('aw_id', None)
                values['kind'] = ('movie' if provider == 'aw' else 'special') if row['season'] == 0 else 'episode'
            else:
                require(row['episode_id'] in mappings['episodes'], 'Orphan legacy job')
                values['episode_id'] = mappings['episodes'][row['episode_id']]
            new = put(conn, table, values)
            mapping[old] = new
            put(conn, 'legacy_ids', {'provider': provider, 'entity': table, 'old_id': old, 'new_id': new})
            if table == 'jobs':
                for uuid in json_list(row.get('link_uuids'), uuids=True):
                    require(uuid not in uuid_jobs, 'External UUID belongs to multiple jobs')
                    uuid_jobs[uuid] = (provider, new)
    seen_langs = set()
    for row in data['episode_langs']:
        require(row['episode_id'] in mappings['episodes'], 'Orphan legacy language')
        key = (row['episode_id'], row['lang'])
        require(key not in seen_langs, 'Duplicate episode language')
        seen_langs.add(key)
        put(conn, 'episode_langs', dict(row, episode_id=mappings['episodes'][row['episode_id']]))
    for row in data['meta']:
        require(isinstance(row['key'], str), 'Invalid metadata key')
        metadata(conn, provider + ':' + row['key'], row['value'])
    for row in data['jellyfin_pending']:
        # Same pending path is the same notification, not last-wins state.
        conn.execute('INSERT OR IGNORE INTO jellyfin_pending(path) VALUES(?)', (row['path'],))


def import_state(conn, provider, state, uuid_jobs, uuid_groups):
    require(isinstance(state, dict) and isinstance(state.get('groups', []), list), 'Invalid JDCTL state')
    remaining = {k: v for k, v in state.items() if k != 'groups'}
    if remaining:
        metadata(conn, provider + ':jdctl_state', canonical(remaining))
    for group in state.get('groups', []):
        require(isinstance(group, dict), 'Invalid JDCTL group')
        require(isinstance(group.get('key'), str) and isinstance(group.get('links'), list), 'Invalid JDCTL group identity')
        require(group.get('package') is None or isinstance(group['package'], str), 'Invalid JDCTL package')
        links = group['links']
        require(all(isinstance(link, dict) and 'uuid' in link for link in links), 'Invalid JDCTL link')
        uuids = [identifier(link['uuid']) for link in links]
        require(len(uuids) == len(set(uuids)), 'Repeated UUID in group')
        owners = {uuid_jobs[u] for u in uuids if u in uuid_jobs}
        require(len(owners) <= 1 and all(p == provider for p, _ in owners), 'JDCTL group conflicts with job UUID ownership')
        job_id = next(iter(owners))[1] if owners else None
        active = group.get('active')
        require(active is None or (type(active) is int and active in uuids), 'JDCTL active UUID is outside its group')
        tried = group.get('tried', [])
        require(isinstance(tried, list) and all(type(u) is int and u in uuids for u in tried), 'JDCTL tried UUID is outside its group')
        for flag in ('exhausted', 'exhausted_by_error'):
            require(type(group.get(flag, False)) in (bool, int) and group.get(flag, False) in (0, 1),
                    'Invalid JDCTL boolean')
        for clock in ('created', 'since'):
            require(group.get(clock) is None or type(group[clock]) in (int, float), 'Invalid JDCTL clock')
        for clock in ('progress', 'problem'):
            value = group.get(clock)
            if value is not None:
                require(isinstance(value, list) and len(value) == 3
                        and type(value[0]) is int and value[0] in uuids
                        and type(value[1]) in (int, float) and type(value[2]) in (int, float),
                        'Invalid JDCTL progress/problem state')
        known = set('key package links active created since progress problem tried exhausted exhausted_by_error'.split())
        values = {'provider_id': provider, 'job_id': job_id,
                  # A legacy key may be empty or reused in another package.
                  'group_key': canonical([group.get('package'), group['key']]),
                  'package': group.get('package'), 'active_uuid': active,
                  'created': group.get('created'), 'since': group.get('since'),
                  'progress': canonical(group.get('progress')), 'problem': canonical(group.get('problem')),
                  'tried': canonical(tried), 'exhausted': int(bool(group.get('exhausted', False))),
                  'exhausted_by_error': int(bool(group.get('exhausted_by_error', False))),
                  'extra': canonical({k: v for k, v in group.items() if k not in known})}
        group_id = put(conn, 'download_groups', values)
        for priority, link in enumerate(links):
            uuid = link['uuid']
            require(uuid not in uuid_groups, 'External UUID belongs to multiple groups')
            uuid_groups.add(uuid)
            require(type(link.get('priority', priority)) is int, 'Invalid JDCTL link priority')
            known_link = set('uuid name url host lang priority'.split())
            put(conn, 'download_links', {'uuid': uuid, 'group_id': group_id,
                'name': link.get('name'), 'url': link.get('url'), 'host': link.get('host'),
                'lang': link.get('lang'), 'priority': link.get('priority', priority),
                'extra': canonical({k: v for k, v in link.items() if k not in known_link})})


def validate_effective(key, value):
    """Mirror media_watcher.config.validate(provider=True) for one runtime-effective key."""
    if key in {'languages', 'host_order', 'video_extensions'}:
        require(isinstance(value, list) and all(isinstance(v, str) and v for v in value), 'Invalid list preference')
        require(key != 'languages' or (value and not set(value) - {'de', 'de-sub', 'en', 'en-sub'}), 'Unsupported language preference')
    elif key.endswith(('minutes', 'hours', 'seconds', 'interval')) or key in {'request_delay', 'max_attempts', 'max_rounds', 'hosters_per_try'}:
        require(type(value) in (int, float) and math.isfinite(value) and value >= 0, 'Invalid numeric preference')
        require(key not in {'max_attempts', 'max_rounds', 'hosters_per_try'} or type(value) is int, 'Invalid integer preference')
        require(key not in {'max_attempts', 'max_rounds'} or value > 0, 'Invalid positive preference')
    elif key in {'upgrade_language', 'resolve_redirects'}:
        require(type(value) is bool, 'Invalid boolean preference')
    else:
        require(value is None or isinstance(value, str), 'Invalid text preference')


def validate_unsupported(key, value):
    """Legacy-only shape checks for settings the unified runtime cannot apply."""
    if key in {'full_sync_hours', 'jd_add_timeout', 'max_queue_per_run', 'max_active'}:
        require(type(value) in (int, float) and math.isfinite(value) and value >= 0, 'Invalid numeric preference')
    elif key in {'remove_failed_links', 'cleanup_fallbacks', 'autostart', 'autopush'}:
        require(type(value) is bool, 'Invalid boolean preference')
    else:
        require(value is None or isinstance(value, str), 'Invalid text preference')


def import_config(conn, provider, config, warnings):
    require(isinstance(config, dict), 'Legacy config must be an object')
    require(not (set(config) - PREFERENCES - ADMIN_KEYS), 'Unsupported legacy config key')
    audit, unsupported = [], {}
    for key in sorted(set(config) & PREFERENCES):
        value = config[key]
        if key in EFFECTIVE_PREFERENCES:
            validate_effective(key, value)
            put(conn, 'settings', {'scope': provider, 'key': key, 'value': canonical(value)})
            audit.append((key, 'effective'))
        else:
            validate_unsupported(key, value)
            unsupported[key] = value
            audit.append((key, 'preserved-not-effective'))
    for key in sorted(set(config) & ADMIN_KEYS):
        audit.append((key, 'excluded'))  # may be a credential or executable path: never store the value
    for key, disposition in audit:
        put(conn, 'legacy_config_audit', {'provider': provider, 'key': key, 'disposition': disposition})
    if unsupported:
        metadata(conn, provider + ':legacy_unsupported_preferences', canonical(unsupported))
        warnings.append(provider + ': legacy preferences preserved for audit only; the unified runtime does not apply them: '
                        + ', '.join(sorted(unsupported)))
    if set(config) & ADMIN_KEYS:
        warnings.append(provider + ': executable/database/administrator config keys were intentionally excluded: '
                        + ', '.join(sorted(set(config) & ADMIN_KEYS)))


def digest_database(conn):
    """Logical schema+contents digest, excluding the manifest's self-reference."""
    digest = hashlib.sha256()
    digest.update(canonical([conn.execute('PRAGMA application_id').fetchone()[0],
                             conn.execute('PRAGMA user_version').fetchone()[0]]).encode())
    schema = [list(row) for row in conn.execute("SELECT type,name,tbl_name,sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' ORDER BY type,name")]
    digest.update(canonical(schema).encode())
    tables = conn.execute("SELECT name,sql FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' AND name!='import_runs' ORDER BY name").fetchall()
    for table, sql in tables:
        require('"' not in table, 'Invalid output schema')
        digest.update(canonical([table, sql]).encode())
        rows = [list(row) for row in conn.execute(f'SELECT * FROM "{table}"')]
        digest.update(canonical(sorted(rows, key=canonical)).encode())
    return digest.hexdigest()


def alias(left, right):
    if left.resolve() == right.resolve():
        return True
    return left.exists() and right.exists() and os.path.samefile(left, right)


def validate_paths(args):
    sources = []
    for provider in ('aw', 'bs'):
        db_path = getattr(args, provider + '_db')
        require(db_path is not None or not (getattr(args, provider + '_state') or getattr(args, provider + '_config')),
                'State/config requires its provider database')
        for suffix in ('db', 'state', 'config'):
            path = getattr(args, provider + '_' + suffix)
            if path is not None:
                sources.append(path)
                if suffix == 'db':
                    sidecars = {Path(str(base) + tail).resolve() for base in {path, path.resolve()}
                                for tail in ('-wal', '-shm', '-journal')}
                    sources.extend(sorted(sidecars))
    for i, left in enumerate(sources):
        require(not any(alias(left, right) for right in sources[i + 1:]), 'Input paths alias each other')
    destinations = [args.output] + ([args.report] if args.report else [])
    protected = sources + [Path(str(args.output) + tail) for tail in ('-wal', '-shm', '-journal')]
    for dest in destinations:
        require(not any(alias(dest, source) for source in protected), 'Output/report aliases a protected path')
        require(dest.parent.is_dir(), 'Output/report parent directory does not exist')
        require(not dest.is_symlink(), 'Output/report must not be a symlink')
    if args.report:
        require(not alias(args.output, args.report), 'Output and report alias each other')


def sync_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def write_report(path, report):
    fd, name = tempfile.mkstemp(prefix='.' + path.name + '.', dir=path.parent)
    try:
        with os.fdopen(fd, 'w') as stream:
            stream.write(canonical(report) + '\n')
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
        sync_directory(path.parent)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def run(args):
    validate_paths(args)
    warnings = []
    inputs = {}
    with tempfile.TemporaryDirectory(prefix='legacy-snapshot-') as scratch:
        for provider in ('aw', 'bs'):
            path = getattr(args, provider + '_db')
            if path is None:
                continue
            item = {'db': read_database(path.resolve(), provider, Path(scratch))}
            for kind in ('config', 'state'):
                path = getattr(args, provider + '_' + kind)
                if path is not None:
                    item[kind] = parse_json(file_bytes(path))
            if 'state' not in item:
                warnings.append(provider + ': no JDCTL state supplied; only job UUID references are available')
            inputs[provider] = item
    fingerprint = hashlib.sha256(canonical(inputs).encode()).hexdigest()
    # The only application dependency is the shared schema module.
    from media_watcher import db
    fd, name = tempfile.mkstemp(prefix='.' + args.output.name + '.import-', dir=args.output.parent)
    os.close(fd)
    temp = Path(name)
    try:
        with contextlib.closing(db.connect(temp)) as conn:
            conn.executescript('''
                CREATE TABLE legacy_ids(provider TEXT NOT NULL, entity TEXT NOT NULL,
                    old_id INTEGER NOT NULL, new_id INTEGER NOT NULL, PRIMARY KEY(provider,entity,old_id));
                CREATE TABLE legacy_config_audit(provider TEXT NOT NULL, key TEXT NOT NULL, disposition TEXT NOT NULL, PRIMARY KEY(provider,key));
                CREATE TABLE import_runs(fingerprint TEXT PRIMARY KEY, content_digest TEXT NOT NULL);
            ''')
            conn.execute('BEGIN IMMEDIATE')
            uuid_jobs, uuid_groups = {}, set()
            for provider, item in sorted(inputs.items()):
                map_rows(conn, provider, item['db'], uuid_jobs)
            for provider, item in sorted(inputs.items()):
                if 'state' in item:
                    import_state(conn, provider, item['state'], uuid_jobs, uuid_groups)
                if 'config' in item:
                    import_config(conn, provider, item['config'], warnings)
            require(not conn.execute('PRAGMA foreign_key_check').fetchall(), 'Output foreign key validation failed')
            require(conn.execute('PRAGMA integrity_check').fetchone()[0] == 'ok', 'Output integrity validation failed')
            content_digest = digest_database(conn)
            put(conn, 'import_runs', {'fingerprint': fingerprint, 'content_digest': content_digest})
            counts = {table: conn.execute(f'SELECT count(*) FROM {table}').fetchone()[0]
                      for table in ('series', 'episodes', 'episode_langs', 'jobs', 'download_groups', 'download_links', 'settings', 'meta', 'jellyfin_pending')}
            conn.commit()
            conn.execute('PRAGMA wal_checkpoint(TRUNCATE)')
            conn.execute('PRAGMA journal_mode=DELETE')
        noop = False
        if args.output.exists():
            with contextlib.closing(sqlite3.connect(args.output.resolve().as_uri() + '?mode=ro', uri=True)) as existing:
                manifest = existing.execute('SELECT fingerprint,content_digest FROM import_runs').fetchall()
                require(manifest == [(fingerprint, content_digest)] and digest_database(existing) == content_digest,
                        'Existing output differs from this validated import')
                require(existing.execute('PRAGMA integrity_check').fetchone()[0] == 'ok' and not existing.execute('PRAGMA foreign_key_check').fetchall(), 'Existing output validation failed')
            noop = True
        report = {'status': 'noop' if noop else ('dry-run' if args.dry_run else 'imported'),
                  'dry_run': args.dry_run, 'counts': counts, 'warnings': warnings}
        if args.report:
            write_report(args.report, report)
        if not noop and not args.dry_run:
            with temp.open('rb') as stream:
                os.fsync(stream.fileno())
            # link(2), unlike rename/replace, cannot clobber an output created by a racer.
            os.link(temp, args.output)
            sync_directory(args.output.parent)
        return report
    finally:
        for path in (temp, Path(str(temp) + '-wal'), Path(str(temp) + '-shm'), Path(str(temp) + '-journal')):
            with contextlib.suppress(FileNotFoundError):
                path.unlink()


def main(argv=None):
    parser = argparse.ArgumentParser(description='Offline one-time AW/BS legacy migration. Stop legacy writers first; source files are never modified.')
    for provider in ('aw', 'bs'):
        for kind in ('db', 'state', 'config'):
            parser.add_argument('--' + provider + '-' + kind, type=Path)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--report', type=Path)
    parser.add_argument('--dry-run', action='store_true')
    args = parser.parse_args(argv)
    if not (args.aw_db or args.bs_db):
        parser.error('at least one of --aw-db or --bs-db is required')
    try:
        report = run(args)
    except ImportFailure as exc:
        print('Import refused: ' + str(exc), file=sys.stderr)
        return 1
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, OverflowError):
        # Exception messages may contain source values (including credentials).
        print('Import refused: input/output read, schema, data or publication validation failed', file=sys.stderr)
        return 1
    print(canonical(report))
    return 0


if __name__ == '__main__':
    sys.exit(main())
