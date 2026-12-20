# media-watcher: beide Watcher in einem Container

Optionales zusätzliches Image. Die bisherigen Einzelimages bleiben unverändert nutzbar.
Ein gemeinsamer Supervisor startet die bisherigen AW-/BS-EntryPoints in getrennten Prozessgruppen,
mit getrennten Datenbanken und JDCTL-Kontexten. **JDownloader bleibt ein separater Container.**
Keine gemeinsame Oberfläche, keine faire zentrale Queue und keine automatische Datenmigration.

## Bauen und prüfen

Vom Root des media-watcher-Repositories:

```sh
python combined/sources.py
podman build --format docker --build-arg REVISION="$(git rev-parse HEAD)" -f combined/Dockerfile -t localhost/media-watcher:local .
WATCH_IMAGE=localhost/media-watcher:local CONTAINER_ENGINE=podman python combined/tests/image_smoke.py
```

Docker funktioniert mit denselben Build-Argumenten (ohne das Podman-spezifische `--format docker`) und
`CONTAINER_ENGINE=docker`. Der Build prüft die
Quellsnapshots und führt beide vollständigen Provider-Suiten sowie die Supervisor-Tests aus. Der letzte
Schritt prüft danach das **gebaute Image**, nicht nur die Python-Dateien. Die Image-Tests verwenden ausschließlich
isolierte Wegwerfcontainer ohne Netzwerkzugang und ohne produktive Volumes; keine echten Hoster oder Captchas.

Image übertragen, ohne eine Registry-Veröffentlichung vorauszusetzen:

```sh
podman save --format docker-archive -o media-watcher.docker.tar localhost/media-watcher:local
# Auf dem Docker-/TrueNAS-Ziel:
docker load -i media-watcher.docker.tar
# Oder auf einem Podman-Ziel:
podman load -i media-watcher.docker.tar
```

**Healthcheck erhalten:** Podman muss im Docker-Format bauen und exportieren. Das OCI-Format kann die
Docker-spezifische `HEALTHCHECK`-Konfiguration verwerfen; der Image-Test kontrolliert ihre tatsächliche Präsenz.

Das CI baut und prüft Pull Requests und Änderungen auf `main`, veröffentlicht dabei aber **kein** Registry-Image.
Nur ein ausdrücklich gestarteter Workflow auf `main` mit `publish=true` veröffentlicht nach erneuten Tests
`ghcr.io/platypuschan/media-watcher:main` und `:sha-<vollständiger Commit>`.
Die Initialisierung dieses Repositories ist keine Release-/NAS-Freigabe.

## Daten, Konfiguration und Ports

- AW: `AW_WATCH_CONFIG=/config/aw/aw-watch.json`, `AW_DATA_DIR=/data/aw`, Webport8080.
- BS: `BS_WATCH_CONFIG=/config/bs/bs-watch.json`, `BS_DATA_DIR=/data/bs`, Webport8081.
- AW-JDownloader-Kontext: `/config/aw/jdctl.json`, `/data/aw/jdctl-state.json`.
- BS-JDownloader-Kontext: `/config/bs/jdctl.json`, `/data/bs/jdctl-state.json`.
- `JDCTL_SHARED_LOCK=/output/.jdctl.lock` gemeinsam; `JDCTL_SINGLE_ACTIVE=1` verhindert überlappende Übergaben.
- Jede Kindumgebung erhält ihren eigenen `JDCTL_CONFIG`/`JDCTL_STATE`-Wert. Variablen des jeweils anderen
  Providers und `MYJDOWNLOADER_*` werden nicht an die Kinder vererbt. Das minimiert unnötige Credential-Weitergabe,
  ist aber **keine Sicherheitsgrenze**: Beide Dienste laufen unter derselben UID im selben Container.
  Nicht beide Zustandsdateien
  zusammenkopieren und keine globale Environment-Mutation zwischen parallelen Threads.
- `AW_ENABLED=0` oder `BS_ENABLED=0` deaktiviert einen Provider einschließlich seiner Weboberfläche;
  beide auszuschalten ist ein Konfigurationsfehler.
- UID/GID568:568. Gebundene Konfig-, Daten-, Download- und Medienordner müssen dafür beschreibbar sein.
- Authentifizierung bleibt getrennt: `AW_WEB_USER`/`AW_WEB_PASSWORD`, `BS_WEB_USER`/`BS_WEB_PASSWORD`.
  Beide Werte je Provider setzen. HTTP-Basic-Auth ersetzt kein HTTPS; nicht ungeschützt ins Internet stellen.

`compose.yaml` enthält genau den kombinierten Watcher und einen JDownloader. `.env.example` lokal als `.env`
kopieren, Passwörter und Dataset-Pfade eintragen. Das Beispiel bindet Webports absichtlich nur an127.0.0.1;
für LAN-Zugriff `WATCH_BIND_IP` auf die NAS-Adresse setzen oder einen HTTPS-Reverse-Proxy benutzen.
Bestehende Jellyfin-/Medienpfade gegebenenfalls im Beispiel anpassen, nicht blind die Beispielpfade übernehmen.
Für bs.to muss weiterhin ein funktionierender Captcha-Löser eingerichtet sein.

Für manuelle CLI-Aufrufe per `docker exec` dieselben Provider-Kontexte explizit setzen. Die Supervisor-
Kindumgebung wird nicht rückwirkend zur globalen Containerumgebung. Beispiel für die AW-Konfiguration:

```sh
docker exec -e AW_WATCH_CONFIG=/config/aw/aw-watch.json \
  -e JDCTL_CONFIG=/config/aw/jdctl.json -e JDCTL_STATE=/data/aw/jdctl-state.json \
  <watch-container> aw-watch config
```

Für BS entsprechend `BS_WATCH_CONFIG`, `/config/bs` und `/data/bs` verwenden. Direkte `jdctl`-Aufrufe brauchen
ebenfalls den passenden JDCTL-Kontext; nicht auf `/etc/jdctl.json` oder einen gemeinsamen Zustand zurückfallen.

## Laufzeit und Healthcheck

Der Supervisor startet beide Dienste ohne auf JDownloader zu warten. Die bestehenden EntryPoints stellen
Weboberfläche und Medienverarbeitung bereit und warten nur für die JD-abhängigen Schleifen auf die API.
Unerwartetes Beenden eines aktivierten Dienstes beendet den gesamten Container mit Fehler und räumt auch die
übrigen Prozessgruppen auf. Die Container-Restart-Policy kann ihn dann neu starten. SIGTERM wird mit begrenzter
Schonfrist an die Dienstgruppen weitergegeben; verbliebene Gruppen werden danach beendet.
`WATCH_STOP_GRACE` beträgt standardmäßig10s. Bei einem höheren Override muss `stop_grace_period`
in Compose entsprechend größer sein (Beispiel30s); andernfalls kann die Engine die Bereinigung abschneiden.
Pfad-/DB-Kollisionen werden beim Start geprüft. Nach Änderungen vorhandener Konfigurationen den Container
neu starten, damit diese Prüfung erneut greift.

`watch-healthcheck` prüft den Supervisor und **jeden aktivierten** Provider. Ein gesunder AW-Dienst kann einen
kranken BS-Dienst nicht maskieren. Heartbeats sind ein grober Lebendigkeitsnachweis der EntryPoints, keine
Garantie, dass jeder Scan/Download erfolgreich ist. Ein bloßer Docker-Status `unhealthy` löst allein keinen
Neustart durch `restart: unless-stopped` aus; ein unerwarteter Hauptdienst-Ausfall wird deshalb an PID1 gemeldet.

## Migration ohne Verlust bestehender Downloads

1. Beide alten Watcher stoppen. JDownloader muss nicht zurückgesetzt werden. Konsistente Backups beider
   SQLite-Datenbanken samt eventueller WAL/SHM-Dateien, JSON-Konfigurationen und JDCTL-Zustandsdateien anlegen.
2. Alte AW-Verzeichnisse getrennt nach `/config/aw` und `/data/aw` einbinden, BS entsprechend nach`/bs`.
   Nicht die Inhalte beider Config-Verzeichnisse übereinander kopieren.
3. **Vorhandene JSON-Konfiguration prüfen:** Ein gespeichertes `"db": "/data/aw-watch.db"` muss auf
   `/data/aw/aw-watch.db` angepasst werden (BS entsprechend). `AW_DATA_DIR` allein überschreibt das nicht.
   Getrennte Datenbanken behalten. Alte Lockdateien sind keine Zustandsmigration; sie müssen zum neuen DB-Pfad passen.
4. `/output` und alle Medienpfade unter denselben Pfaden wie zuvor/JDownloader erhalten. Sonst zeigen
   gespeicherte `file`, `media_file` oder `saveTo` auf falsche Orte. Compose-Pfade entsprechend ändern.
5. Beide `jdctl-state.json` unverändert ihrem Provider zuordnen. Das Image enthält die Hoster-Fixes aus
   AW8d6d64e/BS9371ebd. Bereits gespeicherte `problem_minutes`/`stall_minutes` bleiben erhalten; kurze neue
   Defaults1/3 gelten nur für fehlende Schlüssel. Bei Free-Hostern können zu kurze Fristen legitime Wartezeiten abbrechen.
6. Erst Status/Bestandsserien und beide Anmeldungen kontrollieren, dann automatische Queue-Übergabe aktivieren.
   Falls zunächst deaktiviert: `AW_QUEUE_INTERVAL=0`, `BS_QUEUE_INTERVAL=0`; das stoppt aber nicht automatisch
   die JDCTL-Failover-Prüfung bestehender Gruppen. Für eine strikt schreibfreie Vorabprüfung separate Kopien nutzen.
7. Alte und neue Watcher **niemals gleichzeitig** mit denselben Daten betreiben.

Rollback: kombinierten Container stoppen, konsistentes Backup und alte Pfadkonfiguration wiederherstellen und
bisherige gepinnte Einzelimages starten. Keine Bestandsdownloads oder JD-Konfiguration löschen.

## Quellstände und Wartung

`sources.lock.json` enthält exakte Herkunfts-Commits und Dateihashes. Der BS-Snapshot unter`vendor/bs-watch`
ist bewusst eingecheckt: Der Build benötigt keine GitHub-Tokens und lädt keine beweglichen Branches nach.
AW-Runtime-Dateien kommen direkt aus diesem Repository. Beide verwenden genau dieselbe JDCTL-/JD-ADD-Version;
Abweichungen und geänderte Snapshot-Dateien stoppen den Build. Basisimage, tini und tzdata sind auf die
geprüften Digest-/Paketversionen gepinnt; für Updates diese Pins bewusst prüfen und Image-Tests wiederholen.
Das ist kein Versprechen bitidentischer Builds über verschiedene Build-Engines hinweg.

Bei Provider-Updates Quellsnapshot und Lockmanifest im selben geprüften PR aktualisieren, anschließend
`python combined/sources.py` und alle Suiten/Image-Tests ausführen. AW-Runtime-Änderungen verlangen ebenfalls
eine bewusste Aktualisierung der AW-Hashes samt Herkunftscommit. Keine Lock-Updates automatisch beim Build
vornehmen: Das würde die Prüfung wirkungslos machen. Kopierte BS-Dateien nicht isoliert ohne Herkunftsupdate ändern.
Die getrennten Provider-Tests müssen in getrennten Python-Prozessen laufen, weil sie gleichnamige Testmodule besitzen.
