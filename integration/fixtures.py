"""Synthetic legacy fixtures generated from the actual checked-in legacy schemas."""
import ast
import hashlib
import importlib.util
import json
from pathlib import Path
import sqlite3
import time

ROOT = Path(__file__).resolve().parents[1]


def schema(path):
    tree = ast.parse(path.read_text())
    return next(ast.literal_eval(n.value) for n in tree.body if isinstance(n, ast.Assign)
                and any(isinstance(t, ast.Name) and t.id == 'SCHEMA' for t in n.targets))


def helper(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def create_sources(directory, wal=False):
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    directory.chmod(0o755)
    now = int(time.time())
    connections = []
    for provider, source in [('aw', ROOT / 'aw-watch.py'),
                             ('bs', ROOT / 'combined/vendor/bs-watch/bs-watch.py')]:
        path = directory / (provider + '.db')
        conn = sqlite3.connect(path)
        if wal:
            conn.execute('PRAGMA journal_mode=WAL')
        conn.execute('PRAGMA foreign_keys=ON')
        conn.executescript(schema(source))
        option = 'films' if provider == 'aw' else 'specials'
        conn.execute(f'INSERT INTO series(id,slug,title,{option},languages,handle,added_at) VALUES(1,?,?,?,?,?,?)',
                     ('same-show', 'Fixture ' + provider.upper(), int(provider == 'aw'), '["de"]', provider.upper(), now - 1000))
        states = ['done', 'queued', 'new', 'skipped' if provider == 'aw' else 'failed', 'done']
        uid = 101 if provider == 'aw' else 201
        for number, status in enumerate(states, 1):
            season, ep = (0, 1) if number == 5 else (1, number)
            url = (f'/anime/same-show/staffel-{season}/episode-{ep}' if provider == 'aw'
                   else f'/serie/same-show/{season}/{ep}-Ep-{ep}')
            conn.execute('INSERT INTO episodes(id,series_id,url,season,episode,title,first_seen) VALUES(?,1,?,?,?,?,?)',
                         (number, url, season, ep, f'Ep {ep}', now - 1000))
            if provider == 'aw':
                conn.execute('INSERT INTO episode_langs(episode_id,lang,first_seen) VALUES(?,\'de\',?)', (number, now - 1000))
            else:
                conn.execute('INSERT INTO episode_langs(episode_id,lang,path,first_seen) VALUES(?,\'de\',?,?)',
                             (number, url + '/de', now - 1000))
            conn.execute('INSERT INTO jobs(id,episode_id,lang,status,attempts,rounds,next_try,package,link_uuids,created_at,queued_at,done_at,file,media_file,error) VALUES(?,?,\'de\',?,?,?,?,?,?,?,?,?,?,?,?)',
                         (number, number, status, 2 if status == 'failed' else 0, 1 if status == 'failed' else 0,
                          now + 3600 if status == 'failed' else 0, 'Fixture ' + provider.upper() + ' S01E02',
                          json.dumps([uid]) if status == 'queued' else None, now - 1000,
                          now - 60 if status == 'queued' else None, now - 300 if status == 'done' else None,
                          '/output/old-' + provider + '.mkv' if status == 'done' else None,
                          '/media/' + provider + '/old.mkv' if status == 'done' else None,
                          'fixture earlier error' if status == 'failed' else None))
        conn.execute('INSERT INTO meta(key,value) VALUES(?,?)', ('fixture-key', provider + '-value'))
        conn.execute('INSERT INTO jellyfin_pending(path) VALUES(?)', ('/media/pending-' + provider,))
        conn.commit()
        if wal:
            connections.append(conn)  # Keep a non-writing connection so real WAL/SHM sidecars remain.
        else:
            conn.close()
        state = {'groups': [{'package': 'Fixture ' + provider.upper() + ' S01E02', 'key': 'S01E02',
                             'created': now - 60, 'since': now - 60, 'active': uid, 'tried': [],
                             'links': [{'uuid': uid, 'name': provider + '.German.mkv', 'url': 'https://example.invalid/' + provider,
                                        'lang': 'de', 'fixture_extra': 'retained'}],
                             'fixture_extra': 'retained', 'progress': None}], 'lg_seen': {}, 'fixture_meta': provider}
        (directory / (provider + '-state.json')).write_text(json.dumps(state))
        (directory / (provider + '-config.json')).write_text(json.dumps({'db': '/data/' + provider + '-watch.db',
                                  'languages': ['de'], 'media_dir': '/media/' + provider, 'retry_minutes': 30}))
    for path in directory.iterdir():
        if path.is_file():
            path.chmod(0o644)
    return connections


def hashes(directory):
    return {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in Path(directory).iterdir() if p.is_file()}


def fixture_pages():
    aw = helper(ROOT / 'tests/aniworld_pages.py', 'image_aw_pages')
    bs = helper(ROOT / 'combined/vendor/bs-watch/tests/bs_fixtures.py', 'image_bs_pages')
    return {
        'aw_episode': aw.episode_page([('de', 'VOE', '/r?t=fixture')]),
        'aw_series': aw.series_page('same-show', 'Fixture AW', [1], [aw.row('same-show', 1, n, de=f'Ep {n}', langs=['de']) for n in range(1, 5)]),
        'bs_episode': bs.episode_page('same-show', 1, '3-Ep-3', 'de', ['VOE']),
        'bs_series': bs.season_page('same-show', 'Fixture BS', 1, [1], ['de'], [(n, f'Ep {n}', {'de': ['VOE']}) for n in range(1, 5)]),
    }
