"""Versioned JSON API (/api/v1) used by the Organizr plugin; the HTML UI is only a fallback.

Reads and actions mirror the forms of the HTML UI and go through the same Application methods and the
same validation. Mutations require Basic auth (when configured), an application/json body and, if a
browser sent an Origin, the same origin. No cookie CSRF token is needed: a cross-site page cannot send
application/json without a CORS preflight, and this server never answers one.
"""
import json
import math
import re
import urllib.parse

from .providers.http import FetchError

MAX_BODY = 65536
PER_PAGE_MAX = 200
# Deliberately narrower than Application's administrative settings allowlist.
SAFE_SETTINGS = {
    'global': {'queue_interval': float, 'scan_interval': float, 'media_interval': float},
    'provider': {'languages': list, 'host_order': list,
                 'request_delay': float, 'retry_minutes': float, 'max_attempts': int,
                 'max_rounds': int, 'defer_hours': float, 'max_job_minutes': float,
                 'problem_minutes': float, 'stall_minutes': float, 'max_link_minutes': float,
                 'failed_grace_minutes': float},
}
SERIES_PREFERENCES = {'languages': list, 'handle': str, 'include_extras': bool, 'active': bool,
                      'start_season': int, 'start_episode': int}
SERIES_FIELDS = {'id', 'provider_id', 'slug', 'title', 'languages', 'handle', 'include_extras', 'start_season',
                 'start_episode', 'active', 'last_full_sync', 'completed_episodes', 'total_episodes', 'failed_episodes', 'state'}
JOB_FIELDS = {'id', 'episode_id', 'series_id', 'provider_id', 'season', 'episode', 'lang', 'status', 'attempts',
              'rounds', 'next_try', 'series_title', 'series', 'title', 'ep_title', 'episode_title', 'phase', 'moved'}
VIEWS = ('all', 'queue', 'history', 'errors', 'series')
STATES = ('all', 'hide_complete', 'errors', 'open')
MAX_SEARCH = 200


class ApiError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code, self.message = code, message


def typed_values(values, allowed):
    """Strict JSON typing: no coercion of strings to numbers or booleans."""
    if not isinstance(values, dict):
        raise ValueError('expected an object')
    result = {}
    for key, value in values.items():
        typ = allowed.get(key)
        if typ is None:
            raise ValueError('unsupported setting')
        if typ is list:
            if not isinstance(value, list) or not all(isinstance(v, str) and v.strip() for v in value):
                raise ValueError('expected a string list')
            value = [v.strip() for v in value]
        elif typ is bool:
            if not isinstance(value, bool):
                raise ValueError('expected a boolean')
        elif typ is str:
            if not isinstance(value, str):
                raise ValueError('expected text')
        else:
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
                raise ValueError('expected a finite nonnegative number')
            if typ is int:
                if int(value) != value:
                    raise ValueError('expected an integer')
                value = int(value)
            else:
                value = float(value)
        result[key] = value
    return result


def public_series(row):
    out = {k: v for k, v in row.items() if k in SERIES_FIELDS}
    langs = out.get('languages')
    if isinstance(langs, str):
        try:
            langs = json.loads(langs)
        except ValueError:
            langs = [x for x in langs.split(',') if x]
        out['languages'] = langs
    return out


def series_state(row):
    """An error outranks everything else, so a broken series is never hidden behind 'paused'."""
    if row.get('failed_episodes'):
        return 'error'
    if not row.get('active', True):
        return 'paused'
    done, total = row.get('completed_episodes', 0), row.get('total_episodes', 0)
    if not total:
        return 'empty'
    return 'complete' if done >= total else 'open'


def state_filter(query):
    state = query.get('state', ['all'])[0] or 'all'
    if state not in STATES:
        raise ValueError('invalid state')
    return state


def public_job(row):
    job = {k: v for k, v in row.items() if k in JOB_FIELDS}
    if row.get('error') or row.get('move_error'):
        job['error'] = 'Dependency/action error'
    return job


def paging(query, default=50):
    def number(name, fallback):
        try:
            value = int(query.get(name, [fallback])[0])
        except ValueError:
            raise ValueError('invalid ' + name)
        if value < 1:
            raise ValueError('invalid ' + name)
        return value
    return number('page', 1), min(number('per_page', default), PER_PAGE_MAX)


class ApiMixin:
    """Mixed into web.Handler; relies on its send(), authorized(), server and same_origin helpers."""

    def api_json(self, document, code=200):
        self.send(json.dumps(document), code, content_type='application/json')

    def api_error(self, code, message):
        self.api_json({'error': message}, code)

    def api_get(self, path, query):
        app = self.server.app
        provider = query.get('provider', [None])[0] or None
        if provider not in (None, 'aw', 'bs'):
            raise ValueError('invalid provider')
        if path == '/api/v1/status':
            return self.api_json(self.status(query))
        if path == '/api/v1/series':
            page, per_page = paging(query)
            state = state_filter(query)
            search = query.get('q', [''])[0].strip()
            if len(search) > MAX_SEARCH:
                raise ValueError('search too long')
            rows = [dict(r, state=series_state(r)) for r in app.list_series(provider=provider)]
            if search:
                rows = [r for r in rows if search.casefold() in str(r.get('title', '')).casefold()]
            if state != 'all':
                wanted = {'errors': ('error',), 'open': ('open',), 'hide_complete': ('error', 'open', 'paused', 'empty')}[state]
                rows = [r for r in rows if r['state'] in wanted]
            pages = max(1, (len(rows) + per_page - 1) // per_page)
            page = min(page, pages)
            return self.api_json({'items': [public_series(r) for r in rows[(page - 1) * per_page:page * per_page]],
                                  'total': len(rows), 'page': page, 'pages': pages, 'per_page': per_page})
        match = re.fullmatch(r'/api/v1/series/([1-9][0-9]*)', path)
        if match:
            ident = int(match[1])
            try:
                series = app.get_series(ident)
            except (KeyError, StopIteration):
                raise ApiError(404, 'Not found')
            page, per_page = paging(query)
            state = state_filter(query)
            jobs = app.jobs_page(provider=series.get('provider_id'), view='series', series_id=ident, page=page,
                                 per_page=per_page, **({} if state == 'all' else {'state': state}))
            progress = app.series_progress(ident)
            series = dict(series, **{k: progress[k] for k in ('completed_episodes', 'total_episodes', 'failed_episodes')},
                          state=series_state(progress))
            return self.api_json({'series': public_series(series),
                                  'jobs': {'items': [public_job(r) for r in jobs['items']],
                                           **{k: v for k, v in jobs.items() if k != 'items'}}})
        if path == '/api/v1/jobs':
            view = query.get('view', ['queue'])[0]
            if view not in VIEWS:
                raise ValueError('invalid view')
            series_id = query.get('series_id', [None])[0]
            if series_id is not None:
                series_id = int(series_id)
                if series_id < 1:
                    raise ValueError('invalid series')
            if view == 'series' and series_id is None:
                raise ValueError('missing series')
            page, per_page = paging(query)
            jobs = app.jobs_page(provider=provider, view=view, series_id=series_id, page=page, per_page=per_page)
            return self.api_json({'items': [public_job(r) for r in jobs['items']],
                                  **{k: v for k, v in jobs.items() if k != 'items'}})
        if path == '/api/v1/settings':
            settings = app.get_settings(redact=True)
            out = {'global': {k: settings[k] for k in SAFE_SETTINGS['global'] if k in settings}}
            for name in ('aw', 'bs'):
                source = settings.get('providers', {}).get(name, {})
                out[name] = {k: source[k] for k in SAFE_SETTINGS['provider'] if k in source}
            schema = {'global': {k: t.__name__ for k, t in SAFE_SETTINGS['global'].items()},
                      'provider': {k: t.__name__ for k, t in SAFE_SETTINGS['provider'].items()}}
            return self.api_json({'settings': out, 'schema': schema})
        raise ApiError(404, 'Not found')

    def api_post(self, path):
        app = self.server.app
        origin = self.headers.get('Origin')
        if origin and not self.same_origin():
            raise ApiError(403, 'Cross-origin request rejected')
        if self.headers.get('Content-Type', '').split(';')[0].strip().lower() != 'application/json':
            raise ApiError(415, 'Content-Type must be application/json')
        try:
            n = int(self.headers.get('Content-Length', '-1'))
        except ValueError:
            n = -1
        if self.headers.get('Transfer-Encoding') or n < 0 or n > MAX_BODY:
            self.close_connection = True
            raise ApiError(413, 'Invalid request body size')
        data = self.rfile.read(n)
        if len(data) != n:
            raise ValueError('incomplete body')
        body = json.loads(data.decode('utf-8')) if n else {}
        if not isinstance(body, dict):
            raise ValueError('expected an object')
        if path == '/api/v1/series':
            provider = body.get('provider')
            if provider not in ('aw', 'bs') or not isinstance(body.get('value'), str) or not body['value'].strip():
                raise ValueError('invalid provider or value')
            extra = typed_values({k: v for k, v in body.items() if k not in ('provider', 'value')},
                                 SERIES_PREFERENCES)
            ident = app.add_series(provider, body['value'].strip(), languages=extra.get('languages') or None,
                                   include_extras=extra.get('include_extras', False),
                                   start_season=extra.get('start_season', 0),
                                   start_episode=extra.get('start_episode', 0), handle=extra.get('handle') or None)
            return self.api_json({'id': int(ident)}, 201)
        match = re.fullmatch(r'/api/v1/series/([1-9][0-9]*)/retry_failed', path)
        if match:
            return self.api_json({'ok': True, 'retried': app.retry_failed(int(match[1]))})
        match = re.fullmatch(r'/api/v1/series/([1-9][0-9]*)/(sync|remove|preferences)', path)
        if match:
            ident, action = int(match[1]), match[2]
            if action == 'preferences':
                app.set_series(ident, **typed_values(body, SERIES_PREFERENCES))
            elif action == 'sync':
                app.sync_series(ident)
            else:
                app.remove_series(ident)
            return self.api_json({'ok': True})
        match = re.fullmatch(r'/api/v1/jobs/([1-9][0-9]*)/(retry|skip|resolve)', path)
        if match:
            ident, action = int(match[1]), match[2]
            if action == 'resolve':
                if body.get('action') not in ('skip', 'retry') or not isinstance(body.get('acknowledge_unobserved', False), bool):
                    raise ValueError('invalid resolve request')
                app.resolve_submission(ident, body['action'],
                                       acknowledge_unobserved=body.get('acknowledge_unobserved', False))
            else:
                (app.retry_job if action == 'retry' else app.skip_job)(ident)
            return self.api_json({'ok': True})
        match = re.fullmatch(r'/api/v1/settings/(global|aw|bs)', path)
        if match:
            scope = match[1]
            fields = typed_values(body, SAFE_SETTINGS['global' if scope == 'global' else 'provider'])
            app.update_settings(scope, fields)
            return self.api_json({'ok': True})
        raise ApiError(404, 'Not found')

    def api_dispatch(self, method, path, query=None):
        """Single entry point: maps every failure to a JSON error without leaking internals."""
        try:
            if method == 'GET':
                return self.api_get(path, query or {})
            return self.api_post(path)
        except ApiError as error:
            self.api_error(error.code, error.message)
        except FetchError:
            self.api_error(502, 'Source website request failed (series not found or site unavailable)')
        except (KeyError, StopIteration):
            self.api_error(404, 'Not found')
        except (ValueError, UnicodeError):
            self.api_error(400, 'Invalid request or action unavailable')
        except Exception:
            self.api_error(503, 'Service temporarily unavailable')
