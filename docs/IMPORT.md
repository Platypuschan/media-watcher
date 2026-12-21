# Einmaliger Offline-Import getrennter AW-/BS-Bestände

Der Importer ist ein **separates Containerimage**, nicht Teil der normalen media-watcher-Anwendung.
Die Anwendung kennt ausschließlich ihr gemeinsames Schema. Nach dem Import wird nur die neue Datenbank
weiterbetrieben; der Importer kann entfernt werden.

## Vorbedingungen

- Beide bisherigen Watcher und gegebenenfalls eine neue media-watcher-Instanz stoppen. Keine Scheduler
  parallel auf alten und neuen Beständen betreiben. JDownloader-Downloads nicht löschen/zurücksetzen.
- Konsistente Backups beider SQLite-Datenbanken anlegen. WAL-Modus kann zusätzlich `-wal`/`-shm`-Dateien
  enthalten: nicht nur die Hauptdatei aus einem aktiv geschriebenen Bestand kopieren. Entweder alle Writer
  sauber stoppen und den vollständigen Bestand kopieren oder SQLite-Backup verwenden.
- Beide bisherigen JDCTL-Zustände (`jdctl-state.json`) und Watcher-Konfigurationen ebenfalls sichern.
- Ein neues, leeres Ausgabeverzeichnis anlegen, für UID/GID568 beschreibbar. Nie einen Quell-Datasetpfad
  als Ziel oder als neues schreibbares App-Dataset wiederverwenden.
- Die Beispiele setzen kopierte Daten voraus, nicht Live-Dateien. Die Quelle wird zusätzlich read-only
  eingebunden; das ersetzt keinen konsistenten, angehaltenen Ausgangsstand.

## Importer bauen und starten

```sh
podman build --format docker --target importer -t localhost/media-watcher-importer:local .
podman run --name media-import-once --network none --read-only \
  --tmpfs /tmp:rw,mode=1777 \
  -v /BACKUP/aw-data:/legacy/aw/data:ro -v /BACKUP/bs-data:/legacy/bs/data:ro \
  -v /BACKUP/aw-config:/legacy/aw/config:ro -v /BACKUP/bs-config:/legacy/bs/config:ro \
  -v /NEW/shared-data:/out \
  localhost/media-watcher-importer:local \
  --aw-db /legacy/aw/data/aw-watch.db --bs-db /legacy/bs/data/bs-watch.db \
  --aw-state /legacy/aw/data/jdctl-state.json --bs-state /legacy/bs/data/jdctl-state.json \
  --aw-config /legacy/aw/config/aw-watch.json --bs-config /legacy/bs/config/bs-watch.json \
  --output /out/media-watcher.db --report /out/import-report.json
```

Alle Großbuchstaben-Pfade ersetzen. Alternativ `.env` mit den Legacy-/Outputpfaden setzen und
`docker compose -f compose.import.yaml run importer` ausführen. Die normale `compose.yaml` enthält
keinen Importdienst. Mit Docker das Podman-spezifische Build-Flag `--format docker` weglassen.

Nur tatsächlich vorhandene optionale `--aw-state`, `--bs-state`, `--aw-config`, `--bs-config` angeben.
Ein nicht vorhandener, ausdrücklich angegebener Pfad ist ein Fehler, kein Auftrag zum stillen Ignorieren.
Wenn JDCTL-Zustände vorhanden sind, mitgeben: Nur so bleiben aktive Alternativen, bereits versuchte
Hoster und unbekannte Zusatzmetadaten erhalten. Ohne sie kann nur aus den in der DB gespeicherten
Job-UUIDs rekonstruiert werden; Warnungen im Importbericht beachten.

## Was übernommen wird

- Serien, Sprachen, Kürzel, Pausen/Startpunkte und Quellenzuordnung.
- Episoden einschließlich Aniworld-Filmen und BS-Specials, Ignorierstatus und Sprachpfaden.
- Jobs mit Status, Fehlversuchen/Runden, nächsten Versuchszeiten, Fehlern, Datei-/Medienpfaden und JD-UUIDs.
- JDCTL-Gruppen/Alternativen und ihre Fortschritts-/Fehlerzustände, wenn Zustandsdateien mitgegeben werden.
- Quellenbezogene Metadaten und ausstehende Jellyfin-Meldungen.
- Geeignete Quellenpräferenzen aus optionalen alten Konfigurationen. Alte DB-/Executablepfade werden
  nicht als versteckte Umleitung in die neue Anwendung übernommen. Die neue globale JD-/Webkonfiguration
  bewusst setzen; bei verschiedenen alten Werten nicht auf ein willkürliches „zuletzt gewinnt“ vertrauen.
- `legacy_config_audit` dokumentiert je Quelle und Schlüssel, ob eine Einstellung wirksam übernommen,
  nur archiviert oder ausgeschlossen wurde. Nicht mehr unterstützte Präferenzen werden in
  `<provider>:legacy_unsupported_preferences` unter `meta` erhalten und im Bericht ausdrücklich als
  **nicht wirksam** genannt. Zum Beispiel werden alte benutzerdefinierte Fehlerregexe nicht angewendet.
  Warnungen und Auditzeilen enthalten keine Werte; globale Zugangsdaten/Executablepfade werden nicht
  archiviert. Übernommene Jellyfin-Schlüssel liegen nur in den geschützten Runtime-Einstellungen.
  Ungültige wirksame Einstellungen (z.B. `max_attempts=0`) lassen den Import ohne Zieldatei fehlschlagen.

Gleiche alte IDs und gleiche Slugs verschiedener Quellen werden über eine explizite Abbildung getrennt.
**Keine automatische Titel-Deduplizierung:** Die gleiche Serie bei AW und BS bleibt zunächst zwei
Quellenabonnements. Verknüpfungen innerhalb jeder Quelle müssen vollständig erhalten bleiben.
Konflikte derselben externen JDownloader-UUID werden nicht still überschrieben.

## Sicherheits- und Wiederholungsregeln

- Der Importer führt keine Netzwerk-, Hoster- oder Downloadoperationen aus.
- Quell-DBs werden nur lesend geöffnet, inklusive vorhandener WAL-Daten. Quelle/Ziel-Aliase sind unzulässig.
- Das neue Ziel wird zunächst als temporäre Datenbank aufgebaut, validiert und erst danach veröffentlicht.
  Ein Fehler darf kein halb importiertes endgültiges Ziel hinterlassen.
- Identischer Wiederholungslauf ist ein No-op; abweichende Quellen dürfen einen existierenden Zielbestand
  nicht überschreiben. Einen bereits von der Anwendung weitergeschriebenen Bestand nicht „nachimportieren“.
- `--dry-run` validiert, ohne eine endgültige Ausgabedatenbank zu veröffentlichen. Bericht auf Warnungen prüfen.
- Alte unbekannte/inkonsistente Schemata oder widersprüchliche Zuordnungen müssen explizit fehlschlagen.
  Nicht mit manuellen SQL-Änderungen an den Originaldaten „reparieren“; auf einer Kopie Ursache klären.

## Neue Anwendung umschalten

1. Importbericht und Zeilenanzahlen je Quelle prüfen, Status und laufende Job-UUIDs stichprobenartig vergleichen.
2. Neues Ausgabeverzeichnis als `APP_DATA_DIR` verwenden. Gemeinsame Datei heißt `media-watcher.db`.
3. Download-/Medienpfade im Container unverändert zu JDownloader/den gespeicherten Pfaden einbinden.
   Import verschiebt keine Videodateien und macht alte absolute Pfade nicht automatisch richtig.
4. Zunächst mit `MW_QUEUE_INTERVAL=0`, `MW_SCAN_INTERVAL=0`, `MW_MEDIA_INTERVAL=0` im neuen Webinterface
   kontrollieren, dass beide Quellen und ihre Zustände vorhanden sind. Danach Hintergrundarbeit aktivieren.
5. Alte Scheduler aus lassen. Erst gemeinsame Anwendungsfunktion prüfen, dann normale Backups/Rollout übernehmen.

Rollback: neue Anwendung stoppen und konsistente Backups mit den bisherigen Einzelimages verwenden.
Die Originaldateien bleiben erhalten; Änderungen während des neuen Betriebs werden nicht automatisch in
alte DBs zurückgeschrieben. Kein paralleler Alt-/Neubetrieb und kein blindes Überschreiben des neuen Bestands.
