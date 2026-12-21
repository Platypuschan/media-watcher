"""Shared SQLite schema; deliberately no legacy database migration."""
import sqlite3
from contextlib import contextmanager

APPLICATION_ID = 0x4d575432
SCHEMA_VERSION = 1
SCHEMA = '''
CREATE TABLE providers(id TEXT PRIMARY KEY, enabled INTEGER NOT NULL DEFAULT 1);
INSERT INTO providers(id) VALUES ('aw'),('bs');
CREATE TABLE series(id INTEGER PRIMARY KEY, provider_id TEXT NOT NULL REFERENCES providers(id), slug TEXT NOT NULL, title TEXT NOT NULL, languages TEXT, handle TEXT, include_extras INTEGER NOT NULL DEFAULT 0, start_season INTEGER NOT NULL DEFAULT 0, start_episode INTEGER NOT NULL DEFAULT 0, active INTEGER NOT NULL DEFAULT 1, added_at INTEGER NOT NULL, last_full_sync INTEGER, UNIQUE(provider_id,slug));
CREATE TABLE episodes(id INTEGER PRIMARY KEY, series_id INTEGER NOT NULL REFERENCES series(id) ON DELETE CASCADE, source_id TEXT, url TEXT NOT NULL, season INTEGER NOT NULL, episode INTEGER NOT NULL, title TEXT, kind TEXT NOT NULL DEFAULT 'episode', ignored INTEGER NOT NULL DEFAULT 0, first_seen INTEGER NOT NULL, UNIQUE(series_id,season,episode));
CREATE TABLE episode_langs(episode_id INTEGER REFERENCES episodes(id) ON DELETE CASCADE, lang TEXT NOT NULL, path TEXT, first_seen INTEGER NOT NULL, PRIMARY KEY(episode_id,lang));
CREATE TABLE jobs(id INTEGER PRIMARY KEY, episode_id INTEGER REFERENCES episodes(id) ON DELETE CASCADE, lang TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'new', attempts INTEGER NOT NULL DEFAULT 0, rounds INTEGER NOT NULL DEFAULT 0, next_try INTEGER NOT NULL DEFAULT 0, package TEXT, link_uuids TEXT, created_at INTEGER NOT NULL, queued_at INTEGER, stuck_since INTEGER, done_at INTEGER, error TEXT, file TEXT, media_file TEXT, move_error TEXT, submission_token TEXT, UNIQUE(episode_id,lang));
CREATE UNIQUE INDEX submission_tokens ON jobs(submission_token) WHERE submission_token IS NOT NULL;
CREATE INDEX jobs_ready ON jobs(status,next_try);
CREATE TABLE download_groups(id INTEGER PRIMARY KEY, provider_id TEXT NOT NULL REFERENCES providers(id), job_id INTEGER REFERENCES jobs(id) ON DELETE SET NULL, group_key TEXT NOT NULL, package TEXT, active_uuid INTEGER, created INTEGER, since INTEGER, progress TEXT, problem TEXT, tried TEXT NOT NULL DEFAULT '[]', exhausted INTEGER NOT NULL DEFAULT 0, exhausted_by_error INTEGER NOT NULL DEFAULT 0, extra TEXT NOT NULL DEFAULT '{}', UNIQUE(provider_id,group_key));
CREATE TABLE download_links(uuid INTEGER PRIMARY KEY, group_id INTEGER NOT NULL REFERENCES download_groups(id) ON DELETE CASCADE, name TEXT, url TEXT, host TEXT, lang TEXT, priority INTEGER NOT NULL DEFAULT 0, extra TEXT NOT NULL DEFAULT '{}');
CREATE TABLE settings(scope TEXT NOT NULL, key TEXT NOT NULL, value TEXT NOT NULL, PRIMARY KEY(scope,key));
CREATE TABLE meta(key TEXT PRIMARY KEY,value TEXT);
CREATE TABLE jellyfin_pending(path TEXT PRIMARY KEY);
'''

@contextmanager
def transaction(conn):
    conn.execute('BEGIN IMMEDIATE')
    try:
        yield conn
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def initialize(conn):
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}
    version = conn.execute('PRAGMA user_version').fetchone()[0]
    appid = conn.execute('PRAGMA application_id').fetchone()[0]
    if tables:
        if version != SCHEMA_VERSION or appid != APPLICATION_ID:
            raise ValueError('Not a shared media-watcher database; use the separate offline importer')
        required = {'providers','series','episodes','episode_langs','jobs','download_groups','download_links','settings','meta','jellyfin_pending'}
        if not required <= tables:
            raise ValueError('Incomplete media-watcher schema')
        columns = {
            'providers':'id enabled',
            'series':'id provider_id slug title languages handle include_extras start_season start_episode active added_at last_full_sync',
            'episodes':'id series_id source_id url season episode title kind ignored first_seen',
            'episode_langs':'episode_id lang path first_seen',
            'jobs':'id episode_id lang status attempts rounds next_try package link_uuids created_at queued_at stuck_since done_at error file media_file move_error submission_token',
            'download_groups':'id provider_id job_id group_key package active_uuid created since progress problem tried exhausted exhausted_by_error extra',
            'download_links':'uuid group_id name url host lang priority extra',
            'settings':'scope key value', 'meta':'key value', 'jellyfin_pending':'path',
        }
        for table,names in columns.items():
            actual = {r[1] for r in conn.execute('PRAGMA table_info('+table+')')}
            if not set(names.split()) <= actual:
                raise ValueError('Incomplete media-watcher columns: '+table)
        return
    if version or appid:
        raise ValueError('Unsupported database identity')
    with transaction(conn):
        for statement in SCHEMA.split(';'):
            if statement.strip():
                conn.execute(statement)
        conn.execute(f'PRAGMA application_id={APPLICATION_ID}')
        conn.execute(f'PRAGMA user_version={SCHEMA_VERSION}')


def connect(path, initialize=True):
    conn = sqlite3.connect(str(path), isolation_level=None, timeout=3)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA foreign_keys=ON')
    conn.execute('PRAGMA busy_timeout=3000')
    try:
        if initialize:
            globals()['initialize'](conn)
        elif conn.execute('PRAGMA application_id').fetchone()[0] != APPLICATION_ID:
            raise ValueError('Not a shared media-watcher database')
        conn.execute('PRAGMA journal_mode=WAL')
    except BaseException:
        conn.close()
        raise
    return conn
