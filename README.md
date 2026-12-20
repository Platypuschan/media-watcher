# media-watcher

Aniworld- und Burning-Series-Watcher gemeinsam in einem Container; JDownloader bleibt separat.
Kanonisches Projekt: [Platypuschan/media-watcher](https://github.com/Platypuschan/media-watcher).

## Enthalten

- AW- und BS-Watcher mit eigenen SQLite-Datenbanken, Konfigurationen und Failover-Zuständen.
- Zwei Weboberflächen: AW auf8080, BS auf8081, getrennte HTTP-Basic-Anmeldungen und Live-Aktualisierung.
- Gemeinsame Übergabesicherung am JDownloader; höchstens ein global aktiver Download, keine garantierte Queue-Fairness.
- Supervisor und Healthcheck für beide Dienste, Nonroot-Betrieb unter UID/GID568.
- Hosterfehler-Fixes: ausgeschöpfte Folgen freigeben, bestehende Retry-Regeln erhalten, echte Fortschrittsmessung.

## Bauen

```sh
git clone https://github.com/Platypuschan/media-watcher.git
cd media-watcher
python combined/sources.py
podman build --format docker --build-arg REVISION="$(git rev-parse HEAD)" \
  -f combined/Dockerfile -t localhost/media-watcher:local .
WATCH_IMAGE=localhost/media-watcher:local CONTAINER_ENGINE=podman python combined/tests/image_smoke.py
```

Mit Docker statt Podman `--format docker` weglassen und `CONTAINER_ENGINE=docker` setzen.
Docker-Format bei Podman erhalten, sonst kann die HEALTHCHECK-Metadatenkonfiguration verloren gehen.

## Installation und Migration

[Build, Compose, Konfiguration, Migration und Rollback](combined/README.md) ·
[Compose-Beispiel](combined/compose.yaml) · [Umgebungsbeispiel](combined/.env.example)

Bestehende AW-/BS-Daten getrennt unter `/config/{aw,bs}` und `/data/{aw,bs}` einbinden.
Gespeicherte `db`-Pfade bewusst anpassen, Download-/Medienpfade erhalten und alte Scheduler vorher stoppen.
Nichts wird automatisch migriert oder überschrieben. Die vorhandenen Einzelprojekte bleiben unabhängig erhalten.

## CI und Registry

CI prüft beide Provider-Suiten, Supervisor-/Manifest-/Workflowtests und das tatsächlich gebaute Image.
Registry-Ziel ist `ghcr.io/platypuschan/media-watcher`. **Nicht automatisch veröffentlicht:** Nur ein
expliziter Workflow-Aufruf auf `main` mit `publish=true` veröffentlicht das zuvor erneut getestete Image.
Ein nicht ausgeführter Publish-Job bedeutet, dass der Registry-Tag noch nicht verfügbar sein muss.
Keine Bereitstellung auf einem NAS durch diese CI.

## Herkunft

Übernommen aus dem geprüften gemeinsamen AW-Kandidaten
[`aaa21acef3a89bc22dfefb5edf418ffb995e822b`](https://github.com/Platypuschan/aw-watch/commit/aaa21acef3a89bc22dfefb5edf418ffb995e822b).
Die exakten Provider-Herkünfte und Dateihashes bleiben in [sources.lock.json](combined/sources.lock.json)
erhalten: AW8d6d64e und BS9371ebd. Upstream-Adressen darin sind Provenienz, keine veralteten Projektziele.
Runtime-/Volume-Pfade behalten ihre bisherigen Namen für Kompatibilität; die Anwendung heißt media-watcher.

Die geerbten Einzelprovider-Dateien und Dokumente sind weiterhin vorhanden, aber das kanonische Produktimage
wird ausschließlich mit `combined/Dockerfile` und `.github/workflows/combined-image.yml` gebaut.
