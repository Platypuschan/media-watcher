# Offline legacy importer

This is a separate, stdlib-only application. It imports the shared schema from
`media_watcher.db`; it does not contain a second schema and is not part of the
runtime application or its CLI.

```sh
python -m legacy_importer \
  --aw-db /legacy/aw/aw-watch.db \
  --bs-db /legacy/bs/bs-watch.db \
  --aw-state /legacy/aw/jdctl-state.json \
  --bs-state /legacy/bs/jdctl-state.json \
  --aw-config /legacy/aw/aw-watch.json \
  --bs-config /legacy/bs/bs-watch.json \
  --output /out/media-watcher.db \
  --report /out/import-report.json
```

All provider flags are optional, but at least one source DB is required.
`--aw-state`/`--aw-config` require `--aw-db`, and likewise for BS.
`--dry-run` performs the same migration and validations, without publishing an
output DB; it can still write the requested report. Existing output must match
the recorded inputs **and** the newly validated contents, otherwise import is
refused. Repeating an identical import returns `status: "noop"`.

## Source safety and publication

- Stop legacy writers and the new runtime before migration. Mount the source
  directories read-only, including any adjacent `-wal` files. Do not mount just
  a DB filename and omit its WAL: committed rows can exist only in the WAL.
- The importer reads source bytes into private scratch snapshots, checks that
  DB/WAL bytes did not change during copying, then opens those snapshots with
  SQLite `mode=ro` and an explicit read transaction. Source SQLite connections
  are deliberately avoided: even SQLite read-only WAL connections can need a
  writable/rebuilt SHM index. Source DB/WAL/SHM are never written or created.
- This is an offline/quiescent migration, not a cross-provider live backup or
  cross-file atomic snapshot. A detected concurrent source change is blocking.
  A nonempty rollback journal is blocking rather than silently ignored.
- The destination parent directory must already exist and permit temporary
  sibling files and hard links. The new shared database is built transactionally,
  integrity/FK validated and checkpointed. Atomic `link(2)` publication refuses
  to clobber any destination, including a file created by a concurrent process.
  Temporary files are cleaned on validation/publication failure.
- Input/output/report aliases, hard links and symlinks to protected inputs and
  SQLite sidecars are refused. No network, JDownloader or executable calls occur.

## Preserved identities and state

Legacy series/episode/job integer IDs are mapped through
`legacy_ids(provider,entity,old_id,new_id)` (`entity` is the plural table name).
Colliding IDs and slugs from AW and BS stay separate. AW season zero becomes
`movie`; BS season zero becomes `special`. AW source IDs, languages, BS language
paths, statuses (without renaming), counters/rounds, timestamps, media/download
paths, job UUID arrays, pending Jellyfin paths and metadata are retained.

Metadata uses `<provider>:<legacy-key>`. JDCTL root fields other than `groups`
are preserved as JSON under `<provider>:jdctl_state`. Unknown group/link JSON
fields are preserved in their respective `extra` objects. No runtime JDCTL JSON
file is needed. A metadata namespace collision is blocking.

Download group identities are JSON `[legacy_package,legacy_key]` in
`download_groups.group_key`, namespaced by provider; this preserves repeated or
empty episode keys in different packages. Link list order becomes priority when
no explicit priority exists. Groups are associated with jobs only through
unambiguous matching external UUIDs, never title/package guessing. Unassociated
manual groups remain intact with null job ID. External UUID collisions between
jobs, groups or providers are blocking, never last-wins.

Legacy provider configuration is classified, never silently dropped:

- **Runtime-effective** preferences (exactly `media_watcher.config.PROVIDER_KEYS`)
  go to scoped JSON `settings`. They are validated with a local copy of the
  runtime contract (string lists, supported languages, finite non-negative
  numbers, positive integer `max_attempts`/`max_rounds`, booleans, text) because
  the importer image has no `media_watcher.config`; a test pins parity.
- **Preserved, not effective** (`full_sync_hours`, `jd_add_timeout`,
  `max_queue_per_run`, `max_active`, `package_name`, `remove_failed_links`,
  `cleanup_fallbacks`, `autostart`, `autopush`, `fail_pattern`, `problem_pattern`)
  are not in `settings` (the runtime would filter them). Their values are kept
  as JSON in `meta` key `<provider>:legacy_unsupported_preferences` and the
  report carries a warning naming the keys (never values).
- **Excluded** DB/executable/administrator keys (paths, endpoints, logins) are
  not stored; only a key-name warning is emitted.

Table `legacy_config_audit(provider,key,disposition)` records
`effective`/`preserved-not-effective`/`excluded` per key, with no values.

Unknown SQL tables/columns, unknown config keys (fail closed), duplicate JSON keys, invalid
known values, broken FKs and contradictory UUID ownership are blocking. Ordinary
unknown JDCTL JSON metadata is not blocking and is not discarded.

The `import_runs` manifest records a canonical input fingerprint and logical
output schema/content digest. It does not record source filenames or credentials.

## Reports and verification

Success writes one JSON object to stdout and, when requested, the report file:
`status` (`imported`, `dry-run`, `noop`), `dry_run`, table `counts`, and value-free
`warnings`. Legacy values, paths and credentials are not included. Failures
return nonzero with a sanitized diagnostic on stderr and do not publish a new DB.

```sh
python -W error::ResourceWarning -m unittest tests_unified.test_importer -v
```

Tests create isolated real SQLite databases from both checked-in legacy SQL
schemas, with explicitly synthetic records/configs/JDCTL states. They exercise
the actual CLI, WAL-only records, byte hashes of source DB/WAL/SHM, colliding IDs,
all five legacy job statuses, extras, retry/timestamp/path preservation, UUID/FK
and schema conflicts, dry-run/report behavior, no-clobber/no-op and failures.
They are not observations about any production installation. Container builds
and image-level integration are owned by the parent integration task.
