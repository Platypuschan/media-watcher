"""Bounded stdlib website HTTP; injected callables never cause hidden network I/O."""
import threading
import time
import urllib.error
import urllib.parse
import urllib.request


class FetchError(Exception):
    """Website unavailable, oversized or not recognized."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class HTTPFetcher:
    def __init__(self, settings, clock=None, sleep=None):
        self.base_url = settings['base_url'].rstrip('/') + '/'
        self.delay = max(0.0, float(settings.get('request_delay', 1.5)))
        self.timeout = min(30.0, max(0.1, float(settings.get('request_timeout', 30))))
        self.max_response_bytes = min(4 * 1024 * 1024, max(1, int(settings.get('max_response_bytes', 4 * 1024 * 1024))))
        self.user_agent = settings.get('user_agent', 'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128 Safari/537.36')
        self.clock = clock or time.monotonic
        self.sleep = sleep or time.sleep
        self._last_request = None
        self._lock = threading.Lock()

    def url(self, path):
        return urllib.parse.urljoin(self.base_url, path.lstrip('/') if not urllib.parse.urlsplit(path).scheme else path)

    def _throttle(self):
        with self._lock:
            if self._last_request is not None:
                wait = self._last_request + self.delay - self.clock()
                if wait > 0:
                    self.sleep(wait)
            self._last_request = self.clock()

    def resolve_redirect(self, path):
        """One source hop only; captcha/failed/internal redirects fall back to JD."""
        url = self.url(path)
        self._throttle()
        req = urllib.request.Request(url, headers={'User-Agent': self.user_agent})
        try:
            with urllib.request.build_opener(_NoRedirect).open(req, timeout=self.timeout):
                return None
        except urllib.error.HTTPError as exc:
            location = exc.headers.get('Location') if 300 <= exc.code < 400 else None
            exc.close()
        except (urllib.error.URLError, OSError):
            return None
        if not location:
            return None
        target = urllib.parse.urljoin(url, location)
        parsed = urllib.parse.urlsplit(target)
        if parsed.scheme not in ('http', 'https') or not parsed.hostname:
            return None
        if parsed.hostname == urllib.parse.urlsplit(url).hostname:
            return None
        return target

    def __call__(self, path):
        req = urllib.request.Request(self.url(path), headers={'User-Agent': self.user_agent, 'Accept-Language': 'de'})
        for attempt in range(3):
            self._throttle()
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as response:
                    body = response.read(self.max_response_bytes + 1)
                    if len(body) > self.max_response_bytes:
                        raise FetchError('website response exceeds size limit')
                    length = response.headers.get('Content-Length')
                    if length is not None and (not length.isdecimal() or int(length) != len(body)):
                        raise OSError('incomplete website response')
                    return body.decode('utf-8', errors='replace')
            except urllib.error.HTTPError as exc:
                code = exc.code
                exc.close()
                if 400 <= code < 500:
                    raise FetchError(f'website request failed: HTTP {code}') from None
                error = f'HTTP {code}'
            except (urllib.error.URLError, OSError) as exc:
                error = type(exc).__name__
            if attempt < 2:
                self.sleep(5 * (attempt + 1))
        raise FetchError(f'website request failed after 3 attempts: {error}')
