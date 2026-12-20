# aw-watch und JDownloader auf TrueNAS

Diese Anleitung richtet **eine** TrueNAS-App mit zwei Diensten ein (Vorlage: [`deploy/truenas-compose.yaml`](../deploy/truenas-compose.yaml)):

| Dienst | Image | Aufgabe |
|---|---|---|
| `jdownloader` | `jlesage/jdownloader-2` | lädt herunter; Web-Oberfläche (noVNC) nur intern auf Port 5800, optional MyJDownloader |
| `aw-watch` | `ghcr.io/platypuschan/aw-watch` | Orchestrierung: Weboberfläche auf Port 8080, reicht unter `/jd/` die JDownloader-Oberfläche durch; wartet auf JDownloader, dann jede Minute `jdctl watch` (Failover) und Prüfen/Übergeben, alle 6 Stunden Scan der Seite |

Die Dienste sprechen über das interne Netz der App miteinander (`http://jdownloader:3128`). Die lokale
JDownloader-API ist unverschlüsselt und ohne Anmeldung – darum wird Port **3128 nicht veröffentlicht**. Auch die
JDownloader-Oberfläche (5800) bleibt intern: aw-watch reicht sie unter `http://<truenas>:8080/jd/` durch, geschützt
durch die Anmeldung von aw-watch. Von außen erreichbar ist nur Port **8080**.

Die lokale API schaltet ein kleines Init-Skript ein, das die Compose-Datei als `configs:`-Eintrag mitbringt
(`/etc/cont-init.d/56-local-api.sh` im JDownloader-Container). Das Image führt es bei jedem Start aus – nach dem
eigenen Schritt, der bei neuer Installation die Standardkonfiguration anlegt, und bevor JDownloader startet. Auf
dem TrueNAS-Host sind dafür keine zusätzlichen Dateien nötig.

Voraussetzung: TrueNAS SCALE / Community Edition **24.10 oder neuer** (Apps auf Docker-Basis). Getestet wurde der
Verbund mit Podman (echtes `jlesage/jdownloader-2:v26.09.1` + dieses Image); die TrueNAS-Oberfläche selbst nicht.

## 1. Datasets anlegen

**Datasets → Add Dataset**, jeweils mit **Dataset Preset: Apps** (gibt dem Benutzer `apps`, UID/GID 568, Schreibrechte):

| Dataset (Beispiel) | Inhalt | im Container |
|---|---|---|
| `tank/apps/jdownloader/config` | JDownloader-Installation, Einstellungen, Downloadliste | `/config` (jdownloader) |
| `tank/apps/aw-watch/config` | `jdctl.json`, `aw-watch.json` | `/config` (aw-watch) |
| `tank/apps/aw-watch/data` | `aw-watch.db`, `jdctl-state.json` | `/data` (aw-watch) |
| `tank/media/downloads` | Downloads, solange sie laufen | `/output` (jdownloader **und** aw-watch) |
| `tank/jellyfin-media/Anime` | Bibliotheksordner der Jellyfin-Bibliothek „Anime“ | `/data/media/Anime` (aw-watch, **gleicher Pfad wie in der Jellyfin-App**) |

Für ein vorhandenes Medien-Dataset (z. B. mit SMB-Freigabe für Jellyfin) dem Benutzer `apps` per ACL
Schreibrechte geben (**Datasets → Dataset → Permissions → Edit**).

Beide Container laufen als 568:568. Ein `… ist für UID 568 nicht beschreibbar` im Log von `aw-watch` heißt:
Besitzer/ACL des Datasets prüfen.

Jellyfin braucht auf den Medienordner nur Lesezugriff; aw-watch (568) braucht Schreibrechte.

## 2. Zugriff auf das aw-watch-Image

Das Image entsteht durch den GitHub-Workflow `Test und Image` bei jedem Push auf `main`
(`ghcr.io/platypuschan/aw-watch:main`, zusätzlich `sha-…` und bei Tags `vX.Y.Z`). Weil das Repo privat ist, ist
auch das Paket privat. Zwei Möglichkeiten:

- **Anmelden (empfohlen):** Auf GitHub ein Token anlegen (*Settings → Developer settings → Personal access tokens
  (classic)*, nur Scope `read:packages`). In TrueNAS **Apps → Configuration → Sign-in to a Docker registry →
  Add Registry**: *Other Registry*, URI `ghcr.io`, Benutzername `Platypuschan`, Passwort = Token.
  Falls die App das Image trotzdem nicht ziehen kann: **Apps → Configuration → Manage Container Images → Pull Image**,
  Image `ghcr.io/platypuschan/aw-watch`, Tag `main`, unter *Docker Registry Authentication* dieselben Daten.
- **Öffentlich machen:** GitHub → Profil → *Packages* → `aw-watch` → *Package settings* → *Change visibility*.
  Dann enthält das öffentliche Image den Code von `aw-watch` und `jdctl`.

## 3. App installieren

1. **Apps → Discover → ⋮ → Install via YAML**, Name z. B. `jdownloader`.
2. Inhalt von [`deploy/truenas-compose.yaml`](../deploy/truenas-compose.yaml) einfügen und alle Zeilen mit
   `ANPASSEN` ändern:
   - die vier Pfade unter `/mnt/…` (Datasets aus Schritt 1),
   - optional `MYJDOWNLOADER_EMAIL` / `MYJDOWNLOADER_PASSWORD`. Läuft der alte Proxmox-JDownloader noch, einen
     anderen `MYJDOWNLOADER_DEVICE_NAME` wählen oder den alten vorher stoppen.
   - `AW_WEB_USER` / `AW_WEB_PASSWORD` für die aw-watch-Oberfläche – sie schützen auch die durchgereichte
     JDownloader-Oberfläche (beide leer = ohne Anmeldung, dann kann jeder im Heimnetz JDownloader bedienen),
   - ist Port 8080 auf dem TrueNAS-Host belegt, den linken Wert von `"8080:8080"` ändern.
   - Medienordner: den Bibliotheksordner unter demselben Pfad einbinden wie in der Jellyfin-App. Bindet
     Jellyfin `/mnt/cold-storage/jellyfin-media` als `/data/media` ein, dann bei aw-watch
     `/mnt/cold-storage/jellyfin-media/Anime:/data/media/Anime` und `AW_MEDIA_DIR: /data/media/Anime`. Serien
     landen in `/data/media/Anime/<Serientitel>/Season 01/`. Der JDownloader-Dienst braucht den Ordner nicht.
   - Jellyfin: `AW_JELLYFIN_API_KEY` eintragen und das Netz `aw-jellyfin` anlegen, siehe
     [Jellyfin anbinden](#jellyfin-anbinden). Ohne Jellyfin: `AW_JELLYFIN_URL` leeren und den `networks:`-Teil
     entfernen.
3. **Save**. Beim ersten Start lädt JDownloader Updates nach (einige Minuten).

Die Passwörter stehen im Klartext in der App-Konfiguration; wer TrueNAS administriert, sieht sie.

### Jellyfin anbinden

aw-watch meldet neue Dateien über die Jellyfin-API und wartet, solange Jellyfin einen Bibliotheksscan
ausführt. Dazu muss es Jellyfin erreichen. Läuft Jellyfin an einem **macvlan**-Netz, geht das vom selben Host
aus nicht: Host und Container in Bridge-Netzen dürfen macvlan-Adressen grundsätzlich nicht erreichen. Darum
bekommen beide Apps zusätzlich ein gemeinsames internes Netz.

1. Einmalig in der TrueNAS-Shell:
   ```sh
   sudo docker network create --internal aw-jellyfin
   ```
   `--internal`: Das Netz hat kein Gateway. Jellyfin behält seinen Standardweg über macvlan (Heimnetz,
   Internet), das neue Netz dient nur dem Verkehr zwischen den beiden Containern.
2. **Jellyfin-App → Edit**: dem Jellyfin-Dienst das Netz mit dem Alias `jellyfin` hinzufügen und es oben als
   extern deklarieren. Die vorhandenen macvlan-Einträge bleiben, wie sie sind:
   ```yaml
   services:
     jellyfin:
       networks:
         <vorhandenes-macvlan-netz>:      # unverändert (z. B. mit ipv4_address)
         aw-jellyfin:
           aliases: [jellyfin]
   networks:
     <vorhandenes-macvlan-netz>:          # unverändert
     aw-jellyfin:
       external: true
   ```
3. aw-watch-App: Die Vorlage enthält `AW_JELLYFIN_URL: http://jellyfin:8096`, den Eintrag `- aw-jellyfin`
   beim Dienst und den Block `networks: aw-jellyfin: external: true`.
4. API-Schlüssel: Jellyfin → **Dashboard → API-Schlüssel → +**, Name z. B. `aw-watch`, als
   `AW_JELLYFIN_API_KEY` eintragen.

Prüfen: Nach der ersten fertigen Folge steht im Log von `aw-watch` `Jellyfin: … gemeldet` bzw.
`Jellyfin: neue Serie … – Bibliothek „Anime“ wird eingelesen`. Wartet eine Datei, zeigt die Statusseite den
Grund (z. B. `Bibliotheksscan läuft (42 %)`).

## 4. Prüfen

- **Apps → Installed → jdownloader**: `jdownloader` und `aw-watch` stehen auf *running*. Logs: im Bereich
  *Workloads* beim Container auf das Log-Symbol.
- Log von `jdownloader` (am Anfang):
  ```
  [cont-init   ] 56-local-api.sh: lokale API eingeschaltet: {"deprecatedapienabled":true,"deprecatedapilocalhostonly":false,"deprecatedapiport":3128}
  [cont-init   ] 56-local-api.sh: terminated successfully.
  ```
- Log von `aw-watch` beim ersten Start:
  ```
  [entrypoint] /config/jdctl.json angelegt
  [entrypoint] /config/aw-watch.json angelegt
  [entrypoint] jdctl watch alle 60 s; aw-watch: Prüfen/Übergeben alle 60 s, Scan der Seite alle 21600 s
  [entrypoint] warte auf JDownloader (http://jdownloader:3128) …
  [entrypoint] JDownloader erreichbar nach 85 s
  ```
  Beim ersten Start von JDownloader (Updates) kann das Warten einige Minuten dauern; alle 60 s erscheint
  `JDownloader noch nicht erreichbar (… s) – warte weiter`.
- aw-watch-Oberfläche: `http://<truenas>:8080` (nur HTTP), im Log von `aw-watch` steht
  `[web] Weboberfläche auf http://0.0.0.0:8080/ (mit Anmeldung), JDownloader-Oberfläche unter /jd/ → …`. Sie
  ist schon erreichbar, während der Container noch auf JDownloader wartet.
- JDownloader-Oberfläche: in der Seitenleiste **JDownloader-Oberfläche** (öffnet `http://<truenas>:8080/jd/` in
  einem neuen Tab).

## 5. Bedienen

Am einfachsten über die aw-watch-Oberfläche `http://<truenas>:8080`: Status, **+ Serie hinzufügen** (mit allen
vorhandenen Episoden), Serienseiten mit **Neu laden** je Episode und **Serie entfernen** – siehe
[README](../README.md#weboberfläche).

Befehle laufen im `aw-watch`-Container: **Apps → Installed → jdownloader → Workloads → aw-watch → Shell**,
oder in der TrueNAS-Shell (`sudo docker ps` zeigt den Containernamen, meist `ix-jdownloader-aw-watch-1`):

```sh
sudo docker exec -it ix-jdownloader-aw-watch-1 sh
jdctl status                                            # JDownloader erreichbar?
aw-watch add https://aniworld.to/anime/stream/<serie> --lang de,de-sub
aw-watch run -n                                         # Probelauf
aw-watch list
aw-watch jobs -s queued,failed
```

Den regelmäßigen Lauf übernimmt der Container selbst; ein systemd-Timer ist nicht nötig.

### Einstellungen

- `/config/aw-watch.json` und `/config/jdctl.json` im Dataset `aw-watch/config` bearbeiten (z. B. per SMB oder
  in der Container-Shell mit `vi`); wirksam beim nächsten Lauf, ohne Neustart. Schlüssel: siehe
  [README](../README.md#konfiguration-etcaw-watchjson-überschreibbar-per-aw_watch_config) und
  [jdctl/README.md](../jdctl/README.md).
- **Zielordner** müssen JDownloader-Pfade sein, also unter `/output`, z. B. in `aw-watch.json`:
  `"download_dir": "/output/{series}/{season_dir}"`. JDownloader legt darin noch einen Unterordner mit dem
  Paketnamen an (`/output/Serie/Staffel 01/Serie - S01E02 [DE]/datei.mp4`, im Test so beobachtet).
- **Eine Folge nach der anderen** (Standard): `aw-watch` gibt immer nur eine Folge an JDownloader und die
  nächste erst, wenn die vorige fertig ist oder endgültig fehlschlug (geprüft jede Minute). Von der Folge ist
  nur ein Hoster-Link aktiv, die anderen sind Fallback – es läuft also ein Download. Gesteuert über
  `max_queue_per_run` / `max_active` in `aw-watch.json` (Standard je `1`). Was Sie in JDownloader von Hand
  hinzufügen, zählt nicht dazu; wer auch das begrenzen will, stellt in der JDownloader-Oberfläche *Einstellungen →
  Allgemein → Maximale Anzahl gleichzeitiger Downloads* auf 1.
- **Installation von vor Oktober 2026:** Der damalige Startprozess hat alle Standardwerte in `aw-watch.json`
  geschrieben, auch `"max_queue_per_run": 5` und `"max_active": 10`. Diese beiden Zeilen löschen (dann gelten
  die neuen Standardwerte) oder auf `1` setzen. `aw-watch config` zeigt die wirksamen Werte.
- Umgebungsvariablen des `aw-watch`-Dienstes (Sekunden): `AW_SCAN_INTERVAL` (Scan der Seite, Standard 21600,
  `0` = aus), `AW_QUEUE_INTERVAL` (Prüfen/Übergeben, Standard 60, `0` = aw-watch ganz aus),
  `AW_MEDIA_INTERVAL` (fertige Folgen in den Medienordner verschieben, sobald Jellyfin frei ist, Standard 15,
  `0` = im Prüf-Lauf), `AW_JELLYFIN_SETTLE_SECONDS` (Pause nach einer Meldung an Jellyfin, Standard 90),
  `AW_JELLYFIN_MAX_WAIT_MINUTES` (höchstens so lange auf ein beschäftigtes/unerreichbares Jellyfin warten, dann
  trotzdem verschieben; Standard 30, `0` = unbegrenzt),
  `AW_WEB_LIVE_INTERVAL` (Live-Aktualisierung der Weboberfläche, Standard 3),
  `JDCTL_WATCH_INTERVAL` (Standard 60), `AW_WEB_PORT` (Weboberfläche, Standard 8080, `0` = aus; bei Änderung
  auch `ports:` anpassen), `AW_WEB_USER` / `AW_WEB_PASSWORD`, `TZ`. Das frühere `AW_WATCH_INTERVAL` gilt weiter als Scan-Abstand,
  solange `AW_SCAN_INTERVAL` nicht gesetzt ist. `JD_API` gilt nur, solange `/config/jdctl.json` noch nicht
  existiert; danach zählt `api` in dieser Datei.

## 6. Aktualisieren

- **aw-watch:** Der Dienst nutzt `:main`. Neues Image ziehen über **Apps → Configuration → Manage Container
  Images → Pull Image** (`ghcr.io/platypuschan/aw-watch`, Tag `main`), dann die App neu starten. Wer feste
  Versionen will, setzt im YAML einen Tag wie `:0.2.0` (entsteht, sobald im Repo ein Tag `v0.2.0` gepusht wird).
- **JDownloader:** Das Programm aktualisiert sich selbst im Config-Dataset. Das Image (Basis, Java) per neuem Tag
  im YAML (**Edit**), z. B. `jlesage/jdownloader-2:v26.10.1`.

## 6a. aw-watch und bs-watch an einem JDownloader

[`deploy/truenas-compose-aw-bs.yaml`](../deploy/truenas-compose-aw-bs.yaml) startet **einen** JDownloader und beide
Watcher in einem Stack: `aw-watch` (aniworld.to, Port 8080) und `bs-watch` (Burning Series, Port 8081). Die Images
bleiben getrennt (`ghcr.io/platypuschan/aw-watch` und `ghcr.io/platypuschan/bs-watch`); jeder Watcher hat eigene
Config, Datenbank und Medienordner, beide teilen JDownloader und den Download-Ordner `/output`.

- `JDCTL_SINGLE_ACTIVE: "1"` – höchstens **ein** Download gleichzeitig über alle Watcher (voe/dood vertragen keine
  zwei). `jdctl lg add --single-episode` fügt nur etwas hinzu, wenn kein Link der Downloadliste läuft oder wartet.
  Sonst endet es mit Exit 75; der Watcher lässt die Folge `new` (kein verbrauchter Versuch) und fragt beim nächsten
  Lauf erneut. Fertige, fehlgeschlagene und deaktivierte (Fallback-)Links zählen nicht.
- `JDCTL_SHARED_LOCK: /output/.jdctl.lock` – gemeinsame Sperre, die `lg add` vom Linksammler-Schnappschuss bis zum
  Push zusammenhält. Ohne sie könnte ein Watcher das gerade hinzugefügte Paket des anderen als eigenes
  übernehmen. Die Datei liegt im geteilten Download-Ordner; ist die Sperre länger als 30 s belegt (bs.to wartet auf
  ein Captcha), endet der Aufruf ebenfalls mit Exit 75.
- Beide Variablen müssen **bei beiden** Watchern gesetzt sein und auf dieselbe Datei zeigen; `/output` muss in beiden
  Containern derselbe Ordner sein.
- Die JDownloader-Oberfläche erscheint unter `/jd/` bei beiden Watchern.
- bs.to verlangt je Hoster-Link ein reCAPTCHA: MyJDownloader (oder ein Captcha-Dienst) ist für bs-watch nötig.
  Wartet JDownloader auf ein Captcha, zählt der Link als wartend, aw-watch übergibt dann nichts, bis er fertig ist.
- Umzug von zwei getrennten JDownloader-Apps: Queue leerlaufen lassen, danach die Apps zu diesem Stack
  zusammenführen (Pfad `/output` angleichen). Jobs, die noch `queued` waren, verweisen auf Links im alten
  JDownloader und werden `failed` – mit `aw-watch retry <ID>` bzw. `bs-watch retry <ID>` neu anstoßen.

## Wiederholschleifen und von Hand geladene Folgen

- `max_link_minutes` (jdctl, Standard 120): ist der aktive Link nach so langer Zeit nicht fertig – auch wenn JDownloader
  ihn immer wieder neu versucht –, schaltet `jdctl watch` auf die nächste Alternative (nächster Hoster) um. Ist keine
  übrig, wird der Job nach `failed_grace_minutes` `failed` und später neu versucht.
- Lädst du eine Folge selbst (z. B. anderen Hoster in JDownloader), übernimmt `check` sie automatisch, wenn Paketname
  = Jobpaket oder Datei-/Paketname Folgenkennung (S01E02) und Serientitel enthält; der hängende Link wird entfernt.
  Sicher geht es mit `aw-watch adopt <Job-ID> <Link-UUID>` (UUID: `jdctl dl -s finished --json`).

## 7. Umzug vom Proxmox-LXC

1. Im LXC laufende Downloads abschließen, dann den Timer anhalten: `systemctl disable --now aw-watch.timer`
   (falls eingerichtet) und `jdctl-watch.timer`.
2. **jdctl-Einstellungen:** eigene Werte aus `/etc/jdctl.json` (z. B. `language_order`, `host_order`,
   `cleanup_fallbacks`) in `aw-watch/config/jdctl.json` übernehmen – `api` dort **nicht** zurück auf
   `127.0.0.1` setzen.
3. **aw-watch-Datenbank** (falls im LXC schon benutzt): App stoppen, `/var/lib/aw-watch/aw-watch.db` nach
   `aw-watch/data/aw-watch.db` kopieren (Besitzer 568), in `aw-watch/config/aw-watch.json` bleibt
   `"db": "/data/aw-watch.db"`. Eigene Werte aus `/etc/aw-watch.json` übernehmen und Pfade von `/downloads` auf
   `/output` ändern. Jobs, die noch `queued` waren, verweisen auf Links im alten JDownloader und werden beim
   nächsten Lauf `failed` („nicht mehr in der Downloadliste“) – mit `aw-watch retry <ID>` neu anstoßen.
4. JDownloader selbst wird neu eingerichtet (MyJDownloader-Anmeldung, Einstellungen in der Oberfläche); die alte
   Downloadliste wird nicht übernommen.
5. Läuft alles: den LXC stoppen und Autostart abschalten (`pct stop <id>; pct set <id> --onboot 0`).

## 8. Fehlersuche

| Meldung / Symptom | Ursache, Abhilfe |
|---|---|
| `JDownloader-API nicht erreichbar (http://jdownloader:3128)` | JDownloader startet noch (erster Start: Updates), oder `56-local-api.sh` fehlt bzw. ist fehlgeschlagen – Log von `jdownloader` prüfen. `aw-watch` verbraucht in dieser Zeit keine Versuche. |
| Log von `jdownloader`: `56-local-api.sh: WARNING: not executable, ignoring.` | `mode: 0755` beim `configs`-Eintrag fehlt oder wurde nicht übernommen. |
| Log von `jdownloader`: `56-local-api.sh: terminated with error`, Container startet neu | Datei unter `/config/cfg` nicht schreibbar – Rechte des Config-Datasets prüfen (Schritt 1). |
| TrueNAS lehnt das YAML wegen `configs` ab | Ersatzweg: den Inhalt von `content:` (mit einfachem `$` statt `$$`) als Datei `56-local-api.sh` mit Ausführungsrecht im Config-Dataset ablegen und statt `configs:` per `volumes:` einhängen: `- /mnt/tank/apps/jdownloader/config/56-local-api.sh:/etc/cont-init.d/56-local-api.sh:ro`. |
| `aw-watch` startet nicht: Image nicht gefunden / `denied` | Schritt 2 (Registry-Anmeldung oder Paket öffentlich); Image existiert erst nach dem ersten Workflow-Lauf auf `main`. |
| `… ist für UID 568 nicht beschreibbar` | Dataset-Rechte (Schritt 1). |
| „Verschieben fehlgeschlagen: Datei nicht gefunden: /output/…“ | Download-Dataset ist im `aw-watch`-Dienst nicht (oder nicht unter `/output`) eingebunden. |
| „Verschieben fehlgeschlagen: Permission denied“ | Medien-Dataset: Benutzer `apps` (568) Schreibrechte geben. |
| Jellyfin zeigt neue Folgen nicht | Log von `aw-watch`: `Jellyfin: … gemeldet`? Sonst Adresse/API-Schlüssel prüfen. Bei `gemeldet`: Ist der Medienordner in beiden Apps unter demselben Pfad eingebunden (sonst `AW_JELLYFIN_MEDIA_DIR`)? Eine bekannte Serie erscheint erst nach ca. 60 s. |
| Statusseite: „warten auf den Medienordner: Jellyfin nicht erreichbar“ | Netz `aw-jellyfin` angelegt, Jellyfin-App mit Alias `jellyfin` daran angeschlossen und neu gestartet? Test: `sudo docker exec <aw-watch-container> python3 -c "import urllib.request; print(urllib.request.urlopen('http://jellyfin:8096/System/Info/Public').read())"` |
| aw-watch-Oberfläche lädt nicht | `http://` (nicht `https://`) und Port 8080 verwenden; Portzuordnung prüfen. |
| `/jd/` meldet „JDownloader-Oberfläche nicht erreichbar“ | JDownloader startet noch, oder `SECURE_CONNECTION=1` ist noch gesetzt: dann `AW_JD_WEB: https://jdownloader:5800` setzen oder die Zeile beim JDownloader-Dienst löschen. |
| `/jd/` zeigt eine Anmeldeseite von JDownloader | `WEB_AUTHENTICATION` beim JDownloader-Dienst entfernen (die Anmeldung von aw-watch genügt) oder dort zusätzlich anmelden. |
| Downloads landen in `/output/<Paket>` statt im Serienordner | `download_dir` in `aw-watch.json` setzen (Abschnitt 5). |
