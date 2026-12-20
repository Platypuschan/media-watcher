# 0001: Zustandsänderungen serialisieren und Jellyfin-Meldungen speichern

- Datum: 2026-10-16
- Status: angenommen im Rahmen des beauftragten Bugfixes
- Aufgabe: 20261016-codex-watch-fixes-aw-watch

## Kontext

Der exklusive JDownloader je Watcher verhindert gegenseitige Eingriffe der Projekte. Innerhalb eines Watchers
laufen `jdctl watch` und `jd-add` aber parallel und verändern dieselbe JSON-Zustandsdatei. Außerdem ist ein
Dateiumzug erfolgreich, bevor die zugehörige Jellyfin-Anfrage erfolgreich sein muss.

## Entscheidung

`push` und `watch_once` halten eine gemeinsame Dateisperre über den gesamten Lese-/Änderungs-/Schreibvorgang.
Die Sperre ist innerhalb eines Threads reentrant, damit `watch_once` weiterhin `push` für Autopush aufrufen kann.
Atomarer Dateiaustausch bleibt erhalten; Lesezugriffe benötigen deshalb keine zusätzliche Sperre.

Eine unabhängige SQLite-Tabelle `jellyfin_pending` speichert zu meldende lokale Zielpfade in derselben Transaktion
wie den erfolgreichen Dateiumzug im Job. Bereits existierende Datenbanken erhalten die Tabelle ohne Datenumbau.
Die Tabelle wird nach erfolgreicher Benachrichtigung geleert. Job-Reset oder Serienentfernung löschen die Meldung
nicht. Die bestehende Warte-/Pausenregel gilt auch für Wiederholungen. Nach einem Abbruch ist erneute Zustellung
möglich; genau einmalige Zustellung über SQLite und HTTP wird nicht zugesichert.

## Grenzen

Keine Änderung am exklusiven JDownloader-Betrieb, kein Ersatz für die separate Jellyfin-Max-Wartezeit-Änderung
in aw-watch PR #10. Bereits vor diesem Update verlorene Meldungen lassen sich nicht automatisch rekonstruieren.
