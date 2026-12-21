"""Offline provider contracts using the maintained source HTML fixtures."""
import importlib.util
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]

def fixture_module(name, path):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module

aw_pages = fixture_module('provider_aw_pages', 'tests/aniworld_pages.py')
bs_pages = fixture_module('provider_bs_pages', 'combined/vendor/bs-watch/tests/bs_fixtures.py')

class ProviderTests(unittest.TestCase):
    def test_aw_real_html_scan_merges_seasons_and_movie(self):
        from media_watcher.providers.aw import AWProvider
        slug = 'the-eminence-in-shadow'
        root = f'/anime/{slug}'
        real = (ROOT / 'tests/fixtures/series_staffel1.html').read_text()
        pages = {
            root: real.replace('</h1>', '</h1><a href="' + root + '/staffel-0">Filme</a>', 1),
            root + '/staffel-0': aw_pages.series_page(slug, 'Movie', [0, 1, 2], [aw_pages.row(slug, 0, 1, 'Film', '', ['en'])]),
            root + '/staffel-2': aw_pages.series_page(slug, 'Season 2', [0, 1, 2], [aw_pages.row(slug, 2, 1, '', 'English', ['en-sub'])]),
        }
        calls = []
        def fetch(path):
            calls.append(path)
            return pages[path]
        result = AWProvider(fetcher=fetch).get_series(slug, ['de'])
        self.assertEqual(result['slug'], slug)
        self.assertEqual(result['title'], 'The Eminence in Shadow')
        self.assertEqual(result['seasons'], [0, 1, 2])
        self.assertEqual(len(result['episodes']), 5)
        movie, first, *_, last = result['episodes']
        self.assertEqual((movie['kind'], movie['season'], movie['languages']), ('movie', 0, {'en': root + '/staffel-0/episode-1'}))
        self.assertEqual(first['title'], 'Der verhasste Klassenkamerad')
        self.assertEqual(set(first['languages']), {'de', 'de-sub', 'en-sub'})
        self.assertEqual((last['title'], last['kind']), ('English', 'episode'))
        self.assertEqual(calls, [root, root + '/staffel-0', root + '/staffel-2'])

    def test_bs_merges_requested_languages_preserving_actual_paths_and_specials(self):
        from media_watcher.providers.bs import BSProvider
        slug = 'Test-Serie'
        root = '/serie/' + slug
        pages = {
            root: bs_pages.season_page(slug, 'Test & Serie', 1, [0, 1, 2], ['de', 'des', 'en'], [(1, 'Anfang', {'de': ['VOE']}), (2, 'Ohne Stream', {})]),
            root + '/0': bs_pages.season_page(slug, 'Test & Serie', 0, [0, 1, 2], [], [(1, 'Pilot', {})]),
            root + '/1/des': bs_pages.season_page(slug, 'Test & Serie', 1, [0, 1, 2], ['des', 'de'], [(1, 'Start', {'des': ['VOE']}), (2, 'Second', {'des': ['Filemoon']}), (3, 'Third', {'des': ['VOE']})]),
            root + '/2': bs_pages.season_page(slug, 'Test & Serie', 2, [0, 1, 2], ['des'], [(1, 'Island', {'des': ['VOE']})]),
        }
        calls = []
        def fetch(path):
            calls.append(path)
            return pages[path]
        result = BSProvider(fetcher=fetch).get_series(slug, ['de', 'de-sub'])
        self.assertEqual((result['slug'], result['title'], result['seasons']), (slug, 'Test & Serie', [0, 1, 2]))
        self.assertEqual(len(result['episodes']), 5)
        special, first, second, third, island = result['episodes']
        self.assertEqual((special['kind'], special['languages']), ('special', {}))
        self.assertEqual((first['title'], first['url']), ('Anfang', root + '/1/1-Anfang'))
        self.assertEqual(first['languages'], {'de': root + '/1/1-Anfang/de', 'de-sub': root + '/1/1-Start/des'})
        self.assertEqual(second['languages'], {'de-sub': root + '/1/2-Second/des'})
        self.assertEqual(island['languages'], {'de-sub': root + '/2/1-Island/des'})
        self.assertEqual(calls, [root, root + '/0', root + '/1/des', root + '/2'])

    def test_aw_links_use_real_html_resolved_or_original_redirect_fallback(self):
        from media_watcher.providers.aw import AWProvider
        document = (ROOT / 'tests/fixtures/episode_page.html').read_text()
        class Fetcher:
            def __init__(self):
                self.redirects = []
            def __call__(self, path):
                self.path = path
                return document
            def resolve_redirect(self, path):
                self.redirects.append(path)
                return 'https://video.example/watch/1' if len(self.redirects) == 1 else None
        fetcher = Fetcher()
        provider = AWProvider({'host_order': ['vidmoly']}, fetcher=fetcher)
        episode = {'url': '/anime/x/staffel-1/episode-1'}
        links = provider.get_links(episode, 'de-sub')
        self.assertEqual(fetcher.path, episode['url'])
        self.assertEqual([link['hoster'] for link in links], ['Vidmoly', 'VOE', 'Doodstream', 'Filemoon'])
        self.assertEqual(links[0]['url'], 'https://video.example/watch/1')
        self.assertTrue(all(link['lang'] == 'de-sub' for link in links))
        self.assertTrue(all(link['url'].startswith('https://aniworld.to/r?t=TOKEN') for link in links[1:]))
        self.assertEqual(len(fetcher.redirects), 4)
        disabled = AWProvider({'resolve_redirects': False}, fetcher=fetcher)
        self.assertEqual(len(disabled.get_links(episode, 'en')), 0)
        self.assertEqual(len(disabled.get_links(episode, 'de')), 4)
        self.assertEqual(len(fetcher.redirects), 4)

    def test_bs_links_use_language_path_without_entering_captcha_gate(self):
        from media_watcher.providers.bs import BSProvider
        calls = []
        def fetch(path):
            calls.append(path)
            return bs_pages.episode_page('Test-Serie', 1, '1-Start', 'des', ['VOE', 'Filemoon', 'VOE'])
        episode = {'url': '/serie/Test-Serie/1/1-Anfang', 'language_path': '/serie/Test-Serie/1/1-Start/des'}
        provider = BSProvider({'base_url': 'https://mirror.example/', 'host_order': ['filemoon']}, fetcher=fetch)
        self.assertEqual(provider.get_links(episode, 'de-sub'), [
            {'url': 'https://mirror.example/serie/Test-Serie/1/1-Start/des/Filemoon', 'hoster': 'Filemoon', 'lang': 'de-sub'},
            {'url': 'https://mirror.example/serie/Test-Serie/1/1-Start/des/VOE', 'hoster': 'VOE', 'lang': 'de-sub'}])
        self.assertEqual(calls, [episode['language_path']])
        self.assertEqual(provider.get_links(episode, 'de'), [])
        self.assertEqual(BSProvider(fetcher=lambda path: bs_pages.episode_page('X', 1, '1-T', 'de', [])).get_links({'url': '/serie/X/1/1-T'}, 'de'), [])

    def test_default_fetcher_uses_bounded_http_and_instance_throttle(self):
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from media_watcher.providers import get_provider
        requests = []
        page = aw_pages.series_page('x', 'X', [1], [aw_pages.row('x', 1, 1, 'A', '', ['de'])])
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                requests.append(self.path)
                self.send_response(200)
                self.end_headers()
                self.wfile.write(page.encode())
            def log_message(self, *args):
                pass
        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            provider = get_provider('aw', {'base_url': f'http://127.0.0.1:{server.server_port}', 'request_delay': 0})
            self.assertEqual(provider.get_series('x', ['de'])['title'], 'X')
            self.assertEqual(requests, ['/anime/x'])
            from media_watcher.providers.http import HTTPFetcher
            ticks, sleeps = [10.0], []
            def sleep(seconds):
                sleeps.append(seconds)
                ticks[0] += seconds
            fetcher = HTTPFetcher(provider.settings, clock=lambda: ticks[0], sleep=sleep)
            fetcher.delay = 1.5
            fetcher('/one')
            fetcher('/two')
            self.assertEqual(sleeps, [1.5])
            self.assertGreater(fetcher.timeout, 0)
            self.assertLessEqual(fetcher.timeout, 30)
        finally:
            server.shutdown()
            server.server_close()
            worker.join()

    def test_http_redirect_resolution_never_fetches_hoster_or_captcha(self):
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from media_watcher.providers.http import HTTPFetcher
        calls = []
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                calls.append(self.path)
                if self.path == '/captcha':
                    self.send_response(200)
                else:
                    self.send_response(302)
                    self.send_header('Location', {'/external': 'https://video.example/embed/1', '/internal': '/', '/unsafe': 'file:///etc/passwd'}[self.path])
                self.end_headers()
            def log_message(self, format, *args):
                pass
        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            fetcher = HTTPFetcher({'base_url': f'http://127.0.0.1:{server.server_port}', 'request_delay': 0})
            self.assertEqual(fetcher.resolve_redirect('/external'), 'https://video.example/embed/1')
            for path in ['/internal', '/captcha', '/unsafe']:
                self.assertIsNone(fetcher.resolve_redirect(path))
            self.assertEqual(calls, ['/external', '/internal', '/captcha', '/unsafe'])
        finally:
            server.shutdown()
            server.server_close()
            worker.join()

    def test_http_retries_are_finite_access_errors_terminal_and_bodies_capped(self):
        import threading
        from collections import Counter
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from media_watcher.providers.http import HTTPFetcher, FetchError
        calls = Counter()
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                calls[self.path] += 1
                status = {'/missing': 404, '/login': 403, '/retry': 503}.get(self.path, 200)
                self.send_response(status)
                self.end_headers()
                self.wfile.write(b'123456789')
            def log_message(self, format, *args):
                pass
        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        sleeps = []
        try:
            fetcher = HTTPFetcher({'base_url': f'http://127.0.0.1:{server.server_port}', 'request_delay': 0, 'max_response_bytes': 8}, sleep=sleeps.append)
            for path in ['/missing', '/login', '/retry', '/large']:
                with self.assertRaises(FetchError):
                    fetcher(path)
            self.assertEqual(dict(calls), {'/missing': 1, '/login': 1, '/retry': 3, '/large': 1})
            self.assertEqual(sleeps, [5, 10])
        finally:
            server.shutdown()
            server.server_close()
            worker.join()

    def test_partial_http_body_is_not_accepted_as_a_complete_page(self):
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from media_watcher.providers.http import HTTPFetcher, FetchError
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.send_header('Content-Length', '100')
                self.end_headers()
                self.wfile.write(b'<html>partial')
            def log_message(self, format, *args):
                pass
        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            fetcher = HTTPFetcher({'base_url': f'http://127.0.0.1:{server.server_port}', 'request_delay': 0}, sleep=lambda seconds: None)
            with self.assertRaises(FetchError):
                fetcher('/partial')
        finally:
            server.shutdown()
            server.server_close()
            worker.join()

    def test_existing_aw_movie_urls_and_unknown_tracks_are_not_invented(self):
        from media_watcher.providers.aw import AWProvider
        document = aw_pages.series_page('x', 'X', [0], [
            aw_pages.row('x', 0, 3, 'Film', '', ['de-sub']),
            aw_pages.row('other', 0, 9, 'Foreign', '', ['de'])])
        document = document.replace('/anime/x/staffel-0/episode-3', '/anime/stream/x/filme/film-3')
        result = AWProvider(fetcher=lambda path: document).get_series('x', ['de'])
        self.assertEqual(len(result['episodes']), 1)
        episode = result['episodes'][0]
        self.assertEqual((episode['season'], episode['episode'], episode['kind']), (0, 3, 'movie'))
        self.assertEqual(episode['languages'], {'de-sub': '/anime/x/staffel-0/episode-3'})
        links_page = aw_pages.episode_page([('de', 'VOE', '/r?t=ABC&amp;x=1')])
        links = AWProvider(fetcher=lambda path: links_page).get_links(episode, 'de')
        self.assertEqual(links, [{'url': 'https://aniworld.to/r?t=ABC&x=1', 'hoster': 'VOE', 'lang': 'de'}])
        self.assertEqual(AWProvider(fetcher=lambda path: links_page.replace('data-track-key="de"', 'data-track-key="unknown"')).get_links(episode, 'de'), [])

    def test_bs_fallback_page_does_not_claim_requested_language(self):
        from media_watcher.providers.bs import BSProvider
        default = bs_pages.season_page('X', 'X', 1, [1], ['jps', 'de', 'en'], [(1, 'English', {'jps': ['VOE']})])
        german = bs_pages.season_page('X', 'X', 1, [1], ['de', 'jps'], [(1, 'Deutsch', {'de': ['VOE']})])
        def fetch(path):
            return german if path.endswith('/de') else default
        result = BSProvider(fetcher=fetch).get_series('X', ['de', 'en'])
        episode = result['episodes'][0]
        self.assertEqual((episode['title'], episode['url']), ('Deutsch', '/serie/X/1/1-Deutsch'))
        self.assertEqual(episode['languages'], {'de': '/serie/X/1/1-Deutsch/de', 'en-sub': '/serie/X/1/1-English/jps'})
        self.assertNotIn('en', episode['languages'])

    def test_access_or_unknown_series_pages_fail_explicitly(self):
        from media_watcher.providers import get_provider
        from media_watcher.providers.http import FetchError
        for name in ['aw', 'bs']:
            provider = get_provider(name)
            provider.fetcher = lambda path: '<html>Login / Captcha required</html>'
            with self.assertRaises(FetchError):
                provider.get_series('X' if name == 'bs' else 'x', ['de'])

    def test_timeout_is_bounded_even_for_large_administrative_value(self):
        from unittest.mock import patch
        from media_watcher.providers.http import HTTPFetcher, FetchError
        fetcher = HTTPFetcher({'base_url': 'https://example.invalid', 'request_timeout': 5000, 'request_delay': 0}, sleep=lambda seconds: None)
        with patch('urllib.request.urlopen', side_effect=TimeoutError) as opening:
            with self.assertRaises(FetchError):
                fetcher('/x')
            self.assertEqual(opening.call_count, 3)
            self.assertTrue(all(call.kwargs['timeout'] == 30 for call in opening.call_args_list))

    def test_package_only_adapter_execution_does_not_need_legacy_sources(self):
        import os
        import shutil
        import subprocess
        import sys
        import tempfile
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / 'media_watcher'
            target.mkdir()
            shutil.copy(ROOT / 'media_watcher/__init__.py', target)
            shutil.copytree(ROOT / 'media_watcher/providers', target / 'providers', ignore=shutil.ignore_patterns('__pycache__'))
            aw_series = aw_pages.series_page('x', 'X', [1], [aw_pages.row('x', 1, 1, 'A', '', ['de'])])
            bs_series = bs_pages.season_page('X', 'X', 1, [1], ['de'], [(1, 'A', {'de': ['VOE']})])
            script = (
                'from media_watcher.providers import get_provider\n'
                'from media_watcher.providers.aw import AWProvider\n'
                'from media_watcher.providers.bs import BSProvider\n'
                "assert get_provider('aw').normalize_series('x') == 'x'\n"
                "assert get_provider('bs').normalize_series('X') == 'X'\n"
                f'aw = AWProvider(fetcher=lambda path: {aw_series!r})\n'
                f'bs = BSProvider(fetcher=lambda path: {bs_series!r})\n'
                "assert aw.get_series('x', ['de'])['episodes'][0]['languages'] == {'de': '/anime/x/staffel-1/episode-1'}\n"
                "assert bs.get_series('X', ['de'])['episodes'][0]['languages'] == {'de': '/serie/X/1/1-A/de'}\n")
            env = dict(os.environ, PYTHONPATH=directory)
            result = subprocess.run([sys.executable, '-c', script], cwd=directory, env=env, capture_output=True, text=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_normalize_preserves_provider_rules(self):
        from media_watcher.providers import get_provider
        aw, bs = get_provider('aw'), get_provider('bs')
        self.assertEqual(aw.id, 'aw')
        self.assertEqual(bs.id, 'bs')
        self.assertEqual(aw.normalize_series('https://aniworld.to/anime/stream/one-piece/staffel-1'), 'one-piece')
        self.assertEqual(bs.normalize_series('https://bs.to/serie/Test-Serie/1/de'), 'Test-Serie')
        for provider, value in [(aw, 'Test-Serie'), (bs, '../x'), (aw, ''), (bs, '')]:
            with self.assertRaises(ValueError):
                provider.normalize_series(value)
        with self.assertRaises(ValueError):
            get_provider('unknown')
