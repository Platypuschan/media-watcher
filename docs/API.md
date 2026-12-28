# JSON-API `/api/v1`

Dient dem Organizr-Plugin (und jedem anderen Client) als Schnittstelle. Die eingebaute HTML-Oberfläche ist nur
Fallback und mit `MW_WEB_UI=0` abschaltbar; die API, `/healthz`, `/api/status` und der
JDownloader-Proxy `/jd` (leeres `MW_JD_WEB` schaltet ihn ab) bleiben dann aktiv.

Authentifizierung: `Authorization: Bearer <MW_API_KEY>`; alternativ die Basic-Auth der Weboberfläche
(`MW_WEB_USER`/`MW_WEB_PASSWORD`), falls gesetzt.
Antworten sind JSON; Fehler sind `{"error": "..."}` ohne interne Details (400 ungültig, 403 fremder Origin,
404 unbekannt, 413 Body zu groß, 415 kein JSON, 503 Dienstfehler).

## Lesen (GET)

- `/api/v1/status` – Dashboard (aktuelle Arbeit, nächste Jobs, Worker) plus erste Seiten wie `/api/status`.
- `/api/v1/series?provider=aw|bs&q=&state=&page=1&per_page=50` – Serien mit Fortschritt `completed_episodes/total_episodes`,
  `failed_episodes` und `state` (`error`, `paused`, `empty`, `complete`, `open`). `q` sucht im Titel (höchstens 200
  Zeichen), `state` filtert `all|hide_complete|errors|open`; beides wirkt vor dem Blättern.
  (`per_page` höchstens 200). Antwort: `items,total,page,pages,per_page`.
- `/api/v1/series/<id>?state=all|hide_complete|errors|open` – `series` und `jobs` (Seite der Jobs dieser Serie).
- `/api/v1/jobs?view=queue|history|errors|all|series&provider=&series_id=&page=&per_page=` – Jobs, bereinigt
  (keine Pfade/URLs/Tokens; Fehler nur als `Dependency/action error`).
- `/api/v1/settings` – `settings` (nur die sicheren Werte je `global`/`aw`/`bs`) und `schema` (Typ je Schlüssel).

## Aktionen (POST, `Content-Type: application/json`)

- `/api/v1/series` `{provider, value, languages?, include_extras?, start_season?, start_episode?, handle?}` → 201 `{id}`
- `/api/v1/series/<id>/retry_failed` → `{retried}`: alle fehlgeschlagenen oder nach einem Fehler wartenden Downloads
  sowie Verschiebefehler, deren Quelldatei fehlt
  (übersprungene und noch vorhandene Downloads bleiben unberührt)
- `/api/v1/series/<id>/sync` · `/remove` · `/preferences` (`languages` Liste, `handle` Text, `include_extras`/`active`
  Boolean, `start_season`/`start_episode` ganze Zahl)
- `/api/v1/jobs/<id>/retry` · `/skip` · `/resolve` `{action: "skip"|"retry", acknowledge_unobserved?: bool}`
- `/api/v1/settings/<global|aw|bs>` – nur Schlüssel aus `schema`; Typen strikt (keine String→Zahl-Umwandlung).

Schutz vor fremden Seiten: Mutationen verlangen `application/json` (ohne CORS-Preflight sendbar nur von
Servern) und, falls ein `Origin` gesendet wird, denselben Ursprung. Ein Cookie-CSRF-Token ist deshalb nicht nötig.
