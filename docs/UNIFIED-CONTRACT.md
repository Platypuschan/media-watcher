# Unified application implementation contract

This contract coordinates disjoint implementation work; real tests/builds are acceptance, not this document.
Source root: `media_watcher/`; separate offline tool: `legacy_importer/`. Python stdlib only. Existing source
monoliths and fixtures remain regression inputs, never imported/shipped by either new runtime as an application.

## Ownership

- Core agent: `media_watcher/{__init__,db,config,services,jd,media}.py`, `tests_unified/test_core*.py`.
- Provider agent: `media_watcher/providers/**`, `tests_unified/test_providers*.py`.
- Importer agent: `legacy_importer/**`, `tests_unified/test_importer*.py`.
- Web/runner agent: `media_watcher/{web,runner,__main__}.py`, `tests_unified/test_web*.py`, `tests_unified/test_runner*.py`.
- Parent: Dockerfiles, CI, Compose, main docs, integration tests and cross-contract integration. No worker commits/pushes.

## DB public contract (core owns implementation)

`media_watcher.db.connect(path, initialize=True) -> sqlite3.Connection`; row_factory sqlite3.Row, foreign keys on,
short busy timeout, autocommit (`isolation_level=None`). Existing valid shared DB is accepted; empty DB may be
initialized. Nonempty unversioned legacy databases MUST be rejected, never auto-imported. `initialize(conn)`
creates only this shared schema in a transaction. schema version via `PRAGMA user_version=1` plus application_id
`0x4d575432`. Helpers may be added but these names stay stable. WAL mode for runtime, importer may checkpoint
its brand-new output before atomic publication. SQL writes use explicit transactions, no open transaction over HTTP.

Required tables/columns (extra runtime columns allowed with defaults):

- `providers(id TEXT PRIMARY KEY, enabled INTEGER NOT NULL DEFAULT 1)` seeded `aw`, `bs`.
- `series(id INTEGER PRIMARY KEY, provider_id TEXT NOT NULL REFERENCES providers(id), slug TEXT NOT NULL,
  title TEXT NOT NULL, languages TEXT, handle TEXT, include_extras INTEGER NOT NULL DEFAULT 0,
  start_season INTEGER NOT NULL DEFAULT 0, start_episode INTEGER NOT NULL DEFAULT 0,
  active INTEGER NOT NULL DEFAULT 1, added_at INTEGER NOT NULL, last_full_sync INTEGER,
  UNIQUE(provider_id,slug))`.
- `episodes(id INTEGER PRIMARY KEY, series_id INTEGER NOT NULL REFERENCES series(id) ON DELETE CASCADE,
  source_id TEXT, url TEXT NOT NULL, season INTEGER NOT NULL, episode INTEGER NOT NULL, title TEXT,
  kind TEXT NOT NULL DEFAULT 'episode', ignored INTEGER NOT NULL DEFAULT 0, first_seen INTEGER NOT NULL,
  UNIQUE(series_id,season,episode))`. Kinds `episode`, `movie`, `special`.
- `episode_langs(episode_id INTEGER REFERENCES episodes(id) ON DELETE CASCADE, lang TEXT NOT NULL,
  path TEXT, first_seen INTEGER NOT NULL, PRIMARY KEY(episode_id,lang))`.
- `jobs(id INTEGER PRIMARY KEY, episode_id INTEGER REFERENCES episodes(id) ON DELETE CASCADE,
  lang TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'new', attempts INTEGER NOT NULL DEFAULT 0,
  rounds INTEGER NOT NULL DEFAULT 0, next_try INTEGER NOT NULL DEFAULT 0, package TEXT,
  link_uuids TEXT, created_at INTEGER NOT NULL, queued_at INTEGER, stuck_since INTEGER, done_at INTEGER,
  error TEXT, file TEXT, media_file TEXT, move_error TEXT, submission_token TEXT,
  UNIQUE(episode_id,lang))`. Preserve legacy statuses, plus `submitting` for durable reservations.
  No unique-one-active index: imported legacy data may contain multiple queued jobs and must be preserved.
- `download_groups(id INTEGER PRIMARY KEY, provider_id TEXT NOT NULL REFERENCES providers(id),
  job_id INTEGER REFERENCES jobs(id) ON DELETE SET NULL, group_key TEXT NOT NULL, package TEXT,
  active_uuid INTEGER, created INTEGER, since INTEGER, progress TEXT, problem TEXT,
  tried TEXT NOT NULL DEFAULT '[]', exhausted INTEGER NOT NULL DEFAULT 0,
  exhausted_by_error INTEGER NOT NULL DEFAULT 0, extra TEXT NOT NULL DEFAULT '{}',
  UNIQUE(provider_id,group_key))`.
- `download_links(uuid INTEGER PRIMARY KEY, group_id INTEGER NOT NULL REFERENCES download_groups(id) ON DELETE CASCADE,
  name TEXT, url TEXT, host TEXT, lang TEXT, priority INTEGER NOT NULL DEFAULT 0,
  extra TEXT NOT NULL DEFAULT '{}')`. External JD UUIDs must never be reassigned to another group silently.
- `settings(scope TEXT NOT NULL, key TEXT NOT NULL, value TEXT NOT NULL, PRIMARY KEY(scope,key))`;
  value JSON, scopes `global`, `aw`, `bs`.
- `meta(key TEXT PRIMARY KEY,value TEXT)` (scheduler cursors, source-scoped legacy keys, clocks).
- `jellyfin_pending(path TEXT PRIMARY KEY)`.

Importer may add its own `legacy_ids(provider,entity,old_id,new_id)` and `import_runs` tracking tables.
Runtime has NO legacy import code/CLI. Schema validation must allow these additional audit tables.

## Config public contract

`config.load(env=None) -> dict`. One JSON file `MW_CONFIG` default `/config/media-watcher.json`.
Defaults: db `/data/media-watcher.db`, jd_api `http://jdownloader:3128`, jd_web `http://jdownloader:5800`,
host `0.0.0.0`, port 8080, web_user/password empty (both or neither), queue_interval 15,
scan_interval 21600, media_interval 15, runtime_dir `/run/media-watcher`, providers dict `aw`/`bs`.
Environment overrides: MW_DB, MW_JD_API, MW_JD_WEB, MW_WEB_HOST, MW_WEB_PORT, MW_WEB_USER,
MW_WEB_PASSWORD, MW_API_KEY (Bearer, mind. 32 Zeichen, leer = aus), MW_WEB_UI (0/1, Standard 1: HTML-Oberfläche an/aus; API bleibt), MW_QUEUE_INTERVAL, MW_SCAN_INTERVAL, MW_MEDIA_INTERVAL, MW_RUNTIME_DIR,
MW_AW_MEDIA_DIR, MW_BS_MEDIA_DIR. Provider settings include base_url, languages, host_order,
request_delay, media_dir, retry_minutes, max_attempts, max_rounds, defer_hours, max_job_minutes,
problem_minutes/stall_minutes/max_link_minutes, failed_grace_minutes, video_extensions.
Defaults follow existing provider behavior except already approved problem=1/stall=3. Imported DB
settings per scope override defaults; explicit main config/env remains administrator configuration.
Never expose passwords/API keys to the web readback or logs.

## Provider public contract (pure website responsibility)

`media_watcher.providers.get_provider(name, settings=None) -> adapter` (known names aw/bs).
Adapters may accept `fetcher` injection in constructors for fixtures. Public methods:

- `.id` is `aw` or `bs`.
- `.normalize_series(value) -> slug` (BS case significant, AW existing rules).
- `.get_series(slug, languages) -> dict {slug,title,seasons,episodes}`. Each episode dict:
  `{url,season,episode,title,kind,languages: {internal_language: source_language_path}, source_id?}`.
  Fetch/merge required source-language pages without inventing availability; all known episodes returned,
  including extras, caller filters according to preferences. source_id may be absent/None.
- `.get_links(episode, lang) -> [{url,hoster,lang}]`; episode has url/season/episode/slug/provider_id and may
  include `language_path`. Resolve source redirects with bounded network timeouts and existing fallback
  semantics; BS captcha gates belong to JD, do not bypass site access controls.
- Optional `.latest()` if useful, not required for initial complete scan.

No DB, scheduler or mutable global config in adapters. Existing parse fixtures/golden tests remain valid.

## Application public contract (core/services)

`services.Application(config, providers=None, jd=None, clock=None)`; injected provider registry may be dict
of adapter instances, injected JD client may implement the production client interface. `.db_path` property.
Core methods (web/runner depend on exact names; reasonable optional arguments may be added):

- `.list_series(provider=None) -> list[dict]`, `.get_series(series_id) -> dict`.
- `.add_series(provider,value,languages=None,include_extras=None,start_season=0,start_episode=0,handle=None) -> int`.
  Fetch outside DB transaction, then atomically store series/episodes/langs/jobs. No download during add.
- `.sync_series(series_id)`, `.sync_all()`; one provider error recorded does not prevent the other's scan.
- `.list_jobs(provider=None,status=None) -> list[dict]`, `.retry_job(job_id)`, `.skip_job(job_id)`,
  `.remove_series(series_id)`, `.set_series(series_id, **fields)` (allowlist fields).
- `.tick()` JD reconciliation/failover/check + atomically choose at most one next job across providers.
  `.media_tick()` moves completed media and handles Jellyfin; `.scan_tick()` calls sync_all.
- `.get_settings(redact=True) -> dict`, `.update_settings(scope, values)` allowlists administrative settings,
  excludes DB/executable paths and unknown keys; redacts secrets. Settings web may expose a safe subset.

A global reservation in a short IMMEDIATE transaction chooses fresh work before retries and alternates
providers. Persist unique submission_token before external JD add; external timeouts are ambiguous, reconcile
by token before any resubmission. Never claim transactional exactly-once over JD HTTP. Existing queued
UUIDs/imported groups must be adopted, not recreated. Existing failover, retry/rounds, movie/special handling,
manual completed-download adoption and media/Jellyfin behavior should be reused/tested, not silently dropped.
Native JD client via deprecated local HTTP API, stdlib; no third-party dependency required. Stable token must
be searchable in package name/comment. SQL stores fallbacks, progress and retries, no JDCTL state JSON files.

## Web/runner/CLI contract

One `ThreadingHTTPServer`, one auth context, common overview/queue/settings with provider filter. Stable integer
IDs in routes. Existing server-rendered Python approach acceptable, no iframe/second internal web app.
Actions: add/sync/remove series, retry/skip jobs, update source prefs. CSRF + Basic auth when configured;
bounded request bodies, escaped HTML, SSE, existing JD HTTP/WebSocket proxy reused safely if configured.
DB context must be coherent and writer transactions short; source fetches cannot block all web requests.

`web.serve(app, config, stop_event=None)` and `runner.main(argv=None)`; `python -m media_watcher` invokes runner.
CLI commands `serve` (default), `config`, `health`, `check` (one non-scan tick), optional scan/media commands.
No import command/module/dependency. Runner starts web and bounded background worker loops, creates atomically
updated `/run/media-watcher/status.json`; health fails on dead/stale worker while other workers run. SIGTERM
stops cleanly; one durable service-instance lock prevents concurrent schedulers on same DB. Ordinary
JDownloader unavailability is surfaced as dependency state, not startup crash; web remains usable.

## Separate importer

`python -m legacy_importer --aw-db PATH --bs-db PATH --output PATH [--aw-state PATH --bs-state PATH]
[--aw-config PATH --bs-config PATH] [--report PATH] [--dry-run]`; at least one source DB required.
Read-only source snapshots including SQLite WAL; forbid input/output path aliases, never mutate sources.
Create a new shared DB in a temporary sibling and publish atomically ONLY after validation. Existing output:
identical already-recorded input is a no-op, different inputs/conflicts fail without overwriting. Unknown or
corrupt schemas/FKs/UUID conflicts fail explicitly. Never silently drop unknown legacy state: preserve extra
JSON and source-scoped meta, or report unsupported fields as blocking. No network/JD calls or downloads.
Colliding legacy IDs remapped per provider with preserved job counters/status/times/paths/UUIDs. AW films vs
BS specials and episode language paths retained. Preserve pending Jellyfin notifications and legacy metadata.
Report counts and warnings without credentials. Old configs optional: import meaningful provider preferences,
not executable/db paths or a hidden replacement for the new app's explicit administrator configuration.

Runtime image copies only `media_watcher`, importer image copies `legacy_importer` + shared schema module and
minimal package init. Build/test stages may include legacy test inputs. Both run UID568. Parent owns images,
CI, docs and end-to-end migration->application test.
