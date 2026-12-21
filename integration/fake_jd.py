#!/usr/bin/env python3
"""Explicit fake JD + source HTTP boundary for offline image acceptance only."""
import argparse
import copy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import threading
import urllib.parse
from typing import Any

LOCK = threading.RLock()
STATE: dict[str, Any] = {'links': {}, 'packages': {}, 'lg_links': {}, 'lg_packages': {}, 'calls': [], 'next': 1001}
PAGES = {}


def package(uid, name, comment=''):
    return dict(uuid=uid, name=name, comment=comment, saveTo='/output', childCount=1, bytesTotal=32,
                bytesLoaded=0, enabled=True, finished=False, running=False, speed=0, eta=0)


for uid, source in ((101, 'AW'), (201, 'BS')):
    STATE['packages'][uid] = package(uid, f'Fixture {source} S01E02')
    STATE['links'][uid] = dict(uuid=uid, packageUUID=uid, name=f'{source}.German.mkv', enabled=True,
                              finished=False, running=False, status='File not found', bytesLoaded=0,
                              bytesTotal=32, host='fixture.invalid', url=f'https://example.invalid/{source}',
                              saveTo='/output', availability='ONLINE')


def selected(kind, query):
    values = list(STATE[kind].values())
    if query and isinstance(query[0], dict) and query[0].get('packageUUIDs'):
        wanted = query[0]['packageUUIDs']
        values = [l for l in values if l.get('packageUUID', l['uuid']) in wanted]
    return copy.deepcopy(values)


def targets(kind, args):
    ids, packages = (args + [[], []])[:2]
    return [uid for uid, link in STATE[kind].items()
            if uid in ids or link.get('packageUUID') in packages]


def api(path, args):
    STATE['calls'].append({'path': path, 'args': args})
    if path == 'jd/version':
        return 1
    if path == 'downloadcontroller/getCurrentState':
        return 'RUNNING'
    if path in ('downloadcontroller/start', 'downloadcontroller/stop', 'downloadcontroller/pause'):
        return True
    if path == 'linkgrabberv2/isCollecting':
        return False
    for prefix, links, packages in [('downloadsV2', 'links', 'packages'), ('linkgrabberv2', 'lg_links', 'lg_packages')]:
        if path == prefix + '/queryLinks':
            return selected(links, args)
        if path == prefix + '/queryPackages':
            return selected(packages, args)
        if path == prefix + '/setEnabled':
            enabled = args[0]
            for uid in targets(links, args[1:]):
                STATE[links][uid]['enabled'] = enabled
                if not enabled:
                    STATE[links][uid]['running'] = False
            return True
        if path == prefix + '/removeLinks':
            for uid in targets(links, args):
                del STATE[links][uid]
            return True
    if path == 'linkgrabberv2/addLinks':
        q = args[0]
        urls = q.get('links', [])
        urls = urls.splitlines() if isinstance(urls, str) else urls
        pid = STATE['next']
        STATE['next'] += 1
        name = q.get('packageName', 'Fixture package')
        STATE['lg_packages'][pid] = package(pid, name, q.get('comment', ''))
        for url in urls:
            uid = STATE['next']
            STATE['next'] += 1
            STATE['lg_links'][uid] = dict(uuid=uid, packageUUID=pid, name=f'Fixture-{uid}.German.mkv',
                                         enabled=True, finished=False, running=False, status='', bytesLoaded=0,
                                         bytesTotal=32, host='fixture.invalid', url=url, saveTo=q.get('destinationFolder') or '/output',
                                         availability='ONLINE', comment=q.get('comment', ''))
        return True
    if path == 'linkgrabberv2/moveToDownloadlist':
        chosen = targets('lg_links', args)
        for uid in chosen:
            link = STATE['lg_links'].pop(uid)
            pid = link['packageUUID']
            STATE['packages'][pid] = STATE['lg_packages'][pid]
            link['running'] = bool(link['enabled'])
            STATE['links'][uid] = link
        for pid in list(STATE['lg_packages']):
            if not any(l['packageUUID'] == pid for l in STATE['lg_links'].values()):
                STATE['lg_packages'].pop(pid)
        return True
    if path == 'linkgrabberv2/renamePackage':
        STATE['lg_packages'][args[0]]['name'] = args[1]
        return True
    if path == 'linkgrabberv2/setDownloadDirectory':
        for pid in args[1]:
            STATE['lg_packages'][pid]['saveTo'] = args[0]
        return True
    if path == 'linkgrabberv2/clearList':
        STATE['lg_packages'].clear()
        STATE['lg_links'].clear()
        return True
    raise KeyError('unknown fixture API endpoint: ' + path)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def send(self, value, status=200, content_type='application/json'):
        data = json.dumps(value).encode() if content_type == 'application/json' else value.encode()
        self.send_response(status)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        split = urllib.parse.urlsplit(self.path)
        path = split.path.strip('/')
        if path == '__state':
            with LOCK:
                self.send(STATE)
            return
        if path == 'r':
            self.send_response(302)
            self.send_header('Location', '/hoster/video.mkv')
            self.send_header('Content-Length', '0')
            self.end_headers()
            return
        if path.startswith('hoster/'):
            self.send('fixture player', content_type='text/html')
            return
        if path.startswith('anime/'):
            self.send(PAGES['aw_episode'] if '/episode-' in path else PAGES['aw_series'], content_type='text/html')
            return
        if path.startswith('serie/'):
            parts = path.split('/')
            is_episode = len(parts) >= 4 and '-' in parts[3]
            self.send(PAGES['bs_episode'] if is_episode else PAGES['bs_series'], content_type='text/html')
            return
        try:
            args = [json.loads(urllib.parse.unquote(v)) for v in split.query.split('&') if v]
            with LOCK:
                self.send({'data': api(path, args)})
        except Exception as error:
            self.send({'type': 'FIXTURE_ERROR', 'src': 'fixture', 'message': str(error)}, 500)

    def do_POST(self):
        try:
            q = json.loads(self.rfile.read(int(self.headers.get('Content-Length', '0'))))
            if urllib.parse.urlsplit(self.path).path == '/__finish':
                with LOCK:
                    for raw_uid in q['uuids']:
                        uid = int(raw_uid)
                        link = STATE['links'][uid]
                        path = Path(link.get('saveTo') or '/output') / link['name']
                        path.parent.mkdir(parents=True, exist_ok=True)
                        path.write_bytes(b'fixture-file-content-' + str(uid).encode())
                        link.update(finished=True, running=False, bytesLoaded=path.stat().st_size, bytesTotal=path.stat().st_size)
                    self.send({'ok': True})
            else:
                with LOCK:
                    self.send({'data': api(self.path.strip('/'), q if isinstance(q, list) else q.get('params', []))})
        except Exception as error:
            self.send({'error': str(error)}, 500)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--pages', required=True)
    parser.add_argument('--state')
    args = parser.parse_args()
    PAGES.update(json.loads(Path(args.pages).read_text()))
    if args.state:
        saved = json.loads(Path(args.state).read_text())
        for key in ('links', 'packages', 'lg_links', 'lg_packages'):
            saved[key] = {int(uid): value for uid, value in saved[key].items()}
        STATE.update(saved)
    ThreadingHTTPServer(('127.0.0.1', 19090), Handler).serve_forever()
