# media-watcher

**Eine Anwendung für Aniworld und Burning Series:** eine SQLite-Datenbank, eine Weboberfläche und gemeinsame
Job-, Download- und Mediendienste. JDownloader bleibt separat. Projekt:
[Platypuschan/media-watcher](https://github.com/Platypuschan/media-watcher).

## Zwei klar getrennte Images

- **media-watcher:** normale Anwendung, ein Webport8080, ein Login, gemeinsame Serien-/Jobübersicht mit
  Quellenfilter, zentrale Queue und SQL-gespeicherte Fallovers. Enthält keine Legacy-Importfunktion.
- **media-watcher-importer:** einmaliges Offline-Werkzeug zum Überführen getrennter AW-/BS-Bestände.
  Alte Datenbanken/Configs/JDCTL-Zustände nur lesend; neue gemeinsame Datenbank als eigene Ausgabe.
  Keine Netzwerk-/JDownloader-Aufrufe, keine zweite Weboberfläche.

Die vorherige Zwei-Apps-Verpackung unter `combined/` ist nur noch historische Referenz und Regressionseingang.
Nicht `combined/Dockerfile` bauen, wenn die neue gemeinsame Anwendung gewünscht ist.

## Beide Images bauen

Vom Root dieses Repositories, mit Podman:

```sh
podman build --format docker --target runtime \
  --build-arg REVISION="$(git rev-parse HEAD)" -t localhost/media-watcher:local .
podman build --format docker --target importer \
  --build-arg REVISION="$(git rev-parse HEAD)" -t localhost/media-watcher-importer:local .
WATCH_IMAGE=localhost/media-watcher:local IMPORTER_IMAGE=localhost/media-watcher-importer:local \
  CONTAINER_ENGINE=podman python integration/image_acceptance.py
```

Mit Docker statt Podman `--format docker` weglassen und `CONTAINER_ENGINE=docker` setzen.
Bei Podman das Docker-Format beibehalten, damit HEALTHCHECK nicht verloren geht. Der Build führt die alten
Provider-Regressionen, die Vorgänger-Verpackungstests und die neue gemeinsame Suite aus. Die Image-Abnahme
prüft danach den echten Übergang **Legacy-Testdaten → Importer → gemeinsame Anwendung**, nicht nur Mocks.
Die Tests verwenden ausschließlich Wegwerfdaten/-container, Quellseiten-Fixtures und einen ausdrücklich
simulierten lokalen JDownloader-HTTP-Empfänger; sie beweisen keine echten Hoster-/Captcha-Downloads.

## Neuinstallation

1. `MW_API_KEY` in `compose.yaml` eintragen. `.env.example` lokal als `.env` übernehmen, optional Passwort und neue Config-/Daten-/Medienpfade setzen.
2. Verzeichnisse für UID/GID568 beschreibbar machen. `APP_DATA_DIR` enthält nur den gemeinsamen neuen Bestand.
3. `docker compose -f compose.yaml up -d` startet die normale Anwendung und JDownloader, **keinen Importer**.
4. Webport8080 ist im Beispiel nur an127.0.0.1 gebunden. Für LAN-Zugriff `WATCH_BIND_IP` auf die NAS-Adresse
   setzen oder einen HTTPS-Reverse-Proxy benutzen. Basic-Auth ohne HTTPS nicht öffentlich exponieren.

Eine leere gemeinsame Datenbank wird initialisiert. Eine alte AW-/BS-Datenbank wird nicht automatisch
umgedeutet oder importiert. Für Bestandsdaten ausschließlich den separaten Importer verwenden.

## Bestehende Daten übernehmen

[Einmal-Import, Sicherheitsgrenzen und Rollback](docs/IMPORT.md) · [Importer-Compose](compose.import.yaml)

Alte Scheduler stoppen, konsistente Backups erstellen, beide Quellen **read-only** und ein **neues**
Ausgabeverzeichnis an den Importer binden. Danach nur die neue gemeinsame Datenbank mit der normalen
Anwendung betreiben. Der Importer muss nicht dauerhaft installiert oder gestartet bleiben.

## Weboberfläche und Fortschritt

- **Status (`/`)** ist die Startseite: tatsächliche aktuelle Arbeit (Quellensuche, Linkauflösung,
  JD-Übergabe, beobachteter Download/Warten, Medienverschiebung und Jellyfin-Meldung) sowie die nächsten
  bereiten Downloads nach denselben Auswahlregeln wie der Scheduler. Eine Vorschau reserviert keine Jobs.
  Deaktivierte Hintergrundschleifen und zurückgestellte Jobs werden ausdrücklich angezeigt.
- **Series (`/series`)** zeigt `heruntergeladen/passende bekannte Folgen`, z.B. `11/15`. Jede Folge zählt
  einmal, auch wenn mehrere Sprachversionen vorliegen. Der Nenner berücksichtigt Startposition, Sprachen,
  ignorierte Folgen und Extras; bereits heruntergeladene Folgen bleiben als Historie enthalten. Pausierte
  Serien verlieren dadurch ihren Fortschritt nicht. `done` belegt den gespeicherten Downloadstatus, keine
  neue Dateisystemprüfung; die Medienverschiebung ist ein separater Schritt.
- **Queue** enthält offene/laufende Aufträge und heruntergeladene Dateien, deren Medienverschiebung noch
  aussteht. Fertig verarbeitete Folgen gehören in **History** bzw. die Serienansicht, Fehler in **Errors**.
- Listen und Seriendetails sind auf **50 Einträge pro Seite** begrenzt. `/api/status` enthält weiterhin
  `series` und `jobs`, jetzt als begrenzte Seiten mit `pagination` und `dashboard`; `page`, `provider`,
  `view` (`all`, `queue`, `history`, `errors`, `series`) und `series_id` steuern die Auswahl.
- Live-Events übertragen nur eine kompakte Änderungsrevision. Aktualisiert wird das aktuelle
  Inhaltsfragment, nicht die gesamte Seite; fokussierte Formulare werden dabei nicht überschrieben.
  Dashboard-Reads rufen keine externen JD-/Provider-APIs auf. Nur frische JD-Beobachtungen rechtfertigen
  die Anzeige „Download läuft“; unbekannte/veraltete Beobachtungen werden als eingereiht dargestellt.

## Sichere Wiederaufnahme von Downloads

- Vor einer neuen Quellenauflösung/JD-Übergabe wird das konfigurierte Medienziel geprüft.
  Genau eine vorhandene, nicht leere kanonische Datei mit eindeutiger Serien-, Folgen- und
  Sprachzuordnung wird ohne neuen Download übernommen. Andere Dateinamen derselben Folge,
  mehrere Formate, unklare Sprache oder ein nicht erreichbares Medienverzeichnis führen zu
  einem sichtbaren Fehler statt einer erneuten Übergabe. Die Prüfung ist lesend und auf das
  erwartete Zielverzeichnis begrenzt; sie ist kein rekursiver Vollabgleich beliebiger Dateinamen.
  Ohne konfiguriertes Medienziel bleibt reiner Downloadbetrieb möglich.
- Ein JD-Fertigflag allein reicht nicht für eine neue Abschlussübernahme: Die Videodatei muss
  vorhanden und nicht leer sein. Widerspricht eine im Dateinamen erkennbare Staffel-/Folgennummer
  dem Auftrag, bleibt dieser zur Klärung reserviert. Undurchsichtige Hoster-Dateinamen sind für
  eindeutig eigene Links weiterhin erlaubt.
- Fremde, nicht bereits einem Auftrag zugeordnete JD-Historie wird nur über ein exakt passendes
  Paket oder vollständige Serien-/Handle-, Folgen- und Sprachmerkmale berücksichtigt. Gemeinsame
  Wörter wie „The“ oder „Last“ sind kein Seriennachweis. Ein bereits von einem anderen Job
  beanspruchter Dateipfad wird nicht erneut als Abschluss übernommen.
- Antwortet JD nach einem Neustart mit einer noch leeren Downloadliste, bleibt ein vorhandener
  Queue-Auftrag samt IDs reserviert. Fehlende Links oder nicht nachweisbare fertige Dateien werden
  sichtbar als Fehler gemeldet, nicht automatisch erneut heruntergeladen. Erscheinen die Links
  später wieder, wird der bestehende Auftrag weiter verarbeitet. Bei dauerhaft manuell entfernten
  Links ist eine bewusste Klärung oder das Überspringen des Auftrags nötig.
- Diese Regeln reparieren keine früher falsch gespeicherten `done`-Einträge rückwirkend.
  Eine Korrektur solcher Bestandsdaten benötigt eine gesonderte, gesicherte Prüfung.

## Konfiguration und CLI

- Ein Konfigurationsdokument: `MW_CONFIG`, Standard `/config/media-watcher.json`.
- Eine gemeinsame DB: `MW_DB`, Standard `/data/media-watcher.db`.
- Ein Webserver: `MW_WEB_HOST`, `MW_WEB_PORT`, `MW_WEB_USER`, `MW_WEB_PASSWORD`, `MW_API_KEY`.
- `MW_API_KEY` (mindestens 32 Zeichen) wird direkt im Stack eingetragen und als `Authorization: Bearer <Key>`
  gesendet. Ist nur der Key gesetzt, ist die HTML-Oberfläche gesperrt; Benutzer/Passwort öffnen sie als Fallback.
  Ohne Key und ohne Benutzer ist alles offen.
- JDownloader-Anzeige in Organizr ohne zweite Anmeldung (NethServer 8): `deploy/ns8-jd-route.py <organizr-host>
  <media-watcher-url> <lan-netz>` auf dem Knoten ausführen und im Plugin „JDownloader-Anzeige“ auf `/jd/` setzen.
- `MW_WEB_UI=0` schaltet die eingebaute HTML-Oberfläche (Seiten, Live-Stream) ab; der JDownloader-Proxy `/jd` (abschaltbar mit
  leerem `MW_JD_WEB`), die
  [JSON-API `/api/v1`](docs/API.md) für das Organizr-Plugin sowie `/healthz` und `/api/status` bleiben aktiv.
- Gemeinsamer JDownloader: `MW_JD_API`, `MW_JD_WEB`.
- Quellenbezogene Optionen unter `providers.aw` und `providers.bs`, z.B. Sprachen, Hoster, Medienziele.
- `MW_QUEUE_INTERVAL`, `MW_SCAN_INTERVAL`, `MW_MEDIA_INTERVAL` steuern Hintergrundarbeit;0 deaktiviert die
  jeweilige Schleife für Vorabkontrolle. Bereits laufende Downloads im JDownloader werden dadurch nicht gestoppt.
- Healthchecks unterscheiden Warteintervalle von langen Arbeitsschritten. In der JSON-Hauptkonfiguration
  begrenzen `queue_task_timeout_seconds` (Standard600), `scan_task_timeout_seconds` und
  `media_task_timeout_seconds` (je21600) die Frische eines laufenden Arbeitsschritts. Alle Werte müssen
  endlich und positiv sein. Große Kopien dürfen länger als45s dauern; ein überschrittenes Arbeitsbudget
  meldet unhealthy, bricht aber keine Kopie ab und startet keinen zweiten Worker. Bei langsamem Storage
  das Medienbudget bewusst anpassen. Tote Threads werden unabhängig davon sofort als unhealthy erkannt.

```sh
python -m media_watcher --help
python -m media_watcher config
python -m media_watcher serve
python -m media_watcher health
```

Provider behalten eigene Quellregeln (u.a. BS-Slug-Großschreibung, Sprachpfade und Specials gegenüber
Aniworld-Filmen). Gemeinsame Serien-IDs ersetzen quellenübergreifend mehrdeutige Slug-Routen. Der Scheduler
reserviert Arbeit atomar und speichert Übergabetokens vor externen API-Aufrufen. Eine nach Timeout unklare
Übergabe muss abgeglichen werden, nicht blind wiederholt; über HTTP gibt es keine verteilte DB-Transaktion.
Ein Quellen-/Hosterfehler darf Arbeit der anderen Quelle nicht dauerhaft blockieren.

### Unklare Downloadübergabe auflösen

Bei einem HTTP-Timeout kann JDownloader einen Auftrag bereits erhalten haben. Deshalb wird ein Auftrag
mit Status `submitting` nicht automatisch erneut gesendet, nur weil sein Übergabetoken gerade fehlt.
Die Queue bietet dafür **Resolve submission** mit Skip oder Retry. Zuerst JDownloader prüfen. Beobachtete
Token-Links werden vor der Freigabe entfernt und ihre Entfernung bestätigt. Fehlt das Token auch in einem
frischen Snapshot, ist zusätzlich die ausdrückliche Checkbox zur Aufgabe einer unbeobachteten Übergabe
nötig. Ohne erreichbaren JDownloader oder bei nicht bestätigter Entfernung bleibt der Platz reserviert.
Später eintreffende Links aufgegebener Tokens werden bei folgenden Queue-Ticks zur Entfernung vorgemerkt;
bei JD-Fehlern kann dies verzögert erfolgen. Das ist keine Garantie gegen kurzzeitig verspätete Downloads.
Ein sicher vor dem ersten `addLinks` verweigerter Verbindungsaufbau wird dagegen ohne erneute Übergabe
freigegeben. Die alten absoluten Link-/Jobfristen bleiben bestehen und zählen auch verstrichene Pausenzeit.

## CI, Publikation und Herkunft

CI validiert beide Compose-Dateien, baut beide Images und führt die vollständige Offline-/Image-Abnahme aus.
Nur ein expliziter Workflow auf `main` mit `publish=true` veröffentlicht anschließend die erneut getesteten
Artefakte nach `ghcr.io/platypuschan/media-watcher` und `ghcr.io/platypuschan/media-watcher-importer`.
Normale Pushes/PRs veröffentlichen nichts und rollen nichts auf einem NAS aus.

Die Parser und bewährten Download-/Medienregeln stammen aus AW8d6d64e/BS9371ebd. Alte Quellsnapshots unter
`combined/vendor/`, monolithische Dateien und ihre Tests bleiben als Provenienz/Regressionseingang erhalten,
werden aber nicht als alte Anwendungen in die neuen Runtime-Images kopiert. `combined/sources.lock.json`
prüft die unveränderten historischen Eingänge; das neue modulare Produkt hat eigene Tests.
