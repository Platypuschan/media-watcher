# jdctl – lokale Steuerung für JDownloader 2 (headless)

Dieses Paket enthält ein Kommandozeilen-Werkzeug (`jdctl`) und einen kleinen Wrapper (`jd-add`), mit denen ein
headless laufender JDownloader 2 lokal gesteuert wird. Kernfunktion: Links werden in den Linksammler gegeben,
Dubletten entfernt, pro Episode genau **eine** Videodatei in der bevorzugten Sprache geladen und alle Alternativen
**deaktiviert** („pausiert“) mitgenommen. Schlägt der aktive Download fehl, aktiviert ein Timer automatisch die
nächste Alternative.

Diese README richtet sich an ein anderes KI-Modell/einen Entwickler, der das Werkzeug weiterentwickeln soll, ohne
die Entstehungsgeschichte zu kennen. Alle Aussagen unter „Verifiziert“ wurden gegen eine echte JDownloader-2-Instanz
(Core-Revision 48637, Oktober 2026) getestet.

---

## 1. Paketinhalt

> `jdctl` ist eine unveränderte Kopie aus dem Repo `aw-watch` und wird mit `bs-watch` als Container-Image ausgeliefert
> (siehe `../docker/` und `../docs/TRUENAS.md`). Dort läuft `jdctl` in einem **eigenen** Container und spricht die
> API von JDownloader über das interne Container-Netz an (`api` = `http://jdownloader:3128`). Die Abschnitte zu
> `/opt/jdownloader` und systemd beschreiben die frühere Installation im Proxmox-LXC.

| Datei | Zweck |
|---|---|
| `jdctl.py` | Das Werkzeug (Python 3, nur Standardbibliothek). Installiert als `/usr/local/bin/jdctl`. |
| `jd-add` | Wrapper: `jd-add <URL>…` = `jdctl lg add --push <URL>…`. Installiert als `/usr/local/bin/jd-add`. |
| `../tests/test_jdctl_plan.py`, `../tests/test_jdctl_single.py` | Offline-Unit-Tests der Planungslogik (`plan_package`), brauchen kein JDownloader. |

Die Standardkonfiguration gibt `jdctl config` aus (Abschnitt 6).

## 2. Umgebung / Annahmen

- JDownloader 2 läuft headless als systemd-Dienst `jdownloader` unter dem User `jdownloader`, Installationsordner
  `/opt/jdownloader`, Downloadordner `/downloads`.
- `jdctl` läuft **auf demselben Host/Container** wie JDownloader (die API lauscht nur auf 127.0.0.1).
- Python ≥ 3.8, keine Fremdpakete.
- Steuerung über das Web (my.jdownloader.org / Browser-Addon) läuft parallel über MyJDownloader und ist unabhängig.

## 3. Die verwendete JDownloader-API („Deprecated/Local API“)

JDownloader bietet neben der verschlüsselten MyJDownloader-API eine unverschlüsselte lokale HTTP-API mit denselben
Namespaces/Methoden. Aktivierung über `/opt/jdownloader/cfg/org.jdownloader.api.RemoteAPIConfig.json`
(JDownloader muss beim Schreiben gestoppt sein):

```json
{ "deprecatedapienabled": true, "deprecatedapilocalhostonly": true, "deprecatedapiport": 3128 }
```

### Aufrufkonvention (verifiziert)

```
GET http://127.0.0.1:3128/<namespace>/<methode>?<param1>&<param2>&…
```

- Jeder Parameter ist **ein JSON-Wert, URL-kodiert**, positionsabhängig, getrennt durch `&` (keine `key=value`-Paare).
  Beispiel: `linkgrabberv2/setEnabled?false&%5B123%2C456%5D&%5B%5D` = `setEnabled(false, [123,456], [])`.
- Erfolgsantwort: `{"data": <ergebnis>}`. Fehler: `{"src":"DEVICE","type":"NOT_AVAILABLE"|"API_COMMAND_NOT_FOUND"|…,"data":null}`.
- Implementiert in `api()` in `jdctl.py`.

### Verifizierte Eigenheiten (wichtig!)

1. **Boolesche Felder, die `false` sind, fehlen in der Antwort** (z. B. `enabled`, `finished`, `running`).
   Immer `l.get("enabled")` statt `l["enabled"]` verwenden; fehlend = false.
2. **Link-UUIDs bleiben beim Verschieben** Linksammler → Downloadliste **gleich**; **Paket-UUIDs ändern sich**.
   Darum verfolgt der Failover einzelne Links per UUID.
3. JDownloader verwirft identische URLs (und gleichnamige Mirror-URLs) im Linksammler teilweise schon selbst.
4. `linkgrabberv2/setEnabled(false, …)` deaktiviert Links; deaktivierte Links wandern bei `moveToDownloadlist`
   **mit** in die Downloadliste und werden dort nicht geladen. Das ist der „pausiert“-Mechanismus.
5. JDownloader **stoppt den Downloadcontroller**, wenn nichts mehr aktiv ist. Nach dem Aktivieren einer Alternative
   muss `downloadcontroller/start` aufgerufen werden.
6. `downloadcontroller/getCurrentState` liefert z. B. `RUNNING_STATE`, `STOPPED_STATE` (nicht `RUNNING`).
7. Statustexte sind lokalisiert (Container mit C-Locale → Englisch, z. B. `File not found`, `Finished`). Die
   Fehlererkennung nutzt deshalb eine Regex mit englischen und deutschen Begriffen (`fail_pattern`).
8. Linksammler-Links haben `availability` = `ONLINE` / `OFFLINE` / `UNKNOWN` / `TEMP_UNKNOWN`.

### Verwendete Methoden

| Namespace/Methode | Parameter | Verwendung |
|---|---|---|
| `jd/version` | – | Erreichbarkeit |
| `downloadcontroller/start`, `stop`, `pause(bool)`, `getCurrentState` | | Steuerung |
| `downloadsV2/queryLinks(query)` / `queryPackages(query)` | Feld-Flags, z. B. `{"name":true,"status":true,"packageUUIDs":[…]}` | Downloadliste lesen |
| `downloadsV2/setEnabled(bool, linkIds, pkgIds)`, `removeLinks`, `resetLinks`, `forceDownload` | | Downloadliste ändern |
| `linkgrabberv2/addLinks({links, packageName, destinationFolder, autostart:false})` | | Links hinzufügen |
| `linkgrabberv2/isCollecting` | | Warten, bis der Crawler fertig ist |
| `linkgrabberv2/queryLinks` / `queryPackages` | wie oben | Linksammler lesen |
| `linkgrabberv2/setEnabled`, `removeLinks`, `renamePackage(id,name)`, `setDownloadDirectory(dir, pkgIds)`, `clearList` | | Linksammler ändern |
| `linkgrabberv2/moveToDownloadlist(linkIds, pkgIds)` | | Paket in Downloads verschieben |
| `linkgrabberv2/moveLinks(linkIds, afterLinkID, destPackageID)` | | Links in ein anderes Linksammler-Paket legen (Zusammenführen) |

## 4. Kommandozeile

```
jdctl status                         Überblick (Controller, Anzahl Links je Zustand, Linksammler, Fallback-Gruppen)
jdctl start|stop|pause|resume        Downloadcontroller

jdctl dl [-s STATES] [--pkg RE] [--name RE] [--host RE] [--lang L] [-P] [--json]
     STATES (kommagetrennt): finished,running,failed,disabled,waiting,unfinished,all
jdctl dl enable|disable|rm|reset|force [-p] ID…      (-p = IDs sind Paket-IDs)

jdctl lg [--pkg RE] [--name RE] [--json]             Linksammler inkl. Plan-Markierung
jdctl lg add URL… [--pkg NAME] [--dir PATH] [--push] [--single-episode] [--json]
     --push: nach dem Sammeln nur die NEUEN Pakete pushen; --single-episode: ganzes Paket = eine Episode
     Mit --pkg oder --single-episode werden alle neuen Pakete zu einem zusammengeführt (Name aus --pkg):
     JDownloader verteilt die Links einer Episode sonst nach Dateinamen auf mehrere Pakete, z. B.
     „Titel.der.Folge.mp4“ (VOE) und „Titel der Folge.mp4“. Vorher wird bis `linkcheck_wait` Sekunden auf den
     Linkcheck gewartet, weil JDownloader dabei noch umsortiert.
     --json: neue Pakete samt Link-UUIDs als JSON auf stdout, Meldungen auf stderr (für bs-watch)
jdctl lg enable|disable|rm [-p] ID…
jdctl lg rename PKG_ID NAME | lg dir PATH PKG_ID… | lg clear
jdctl lg push (PKG_ID… | --all) [-n|--dry-run] [--no-start] [--single-episode]

jdctl watch [--loop SEK] [-v]        Failover/Autopush (einmalig; vom Timer jede Minute aufgerufen)
jdctl groups                         überwachte Fallback-Gruppen
jdctl config                         effektive Konfiguration als JSON
```

IDs dürfen als eindeutige Endziffern (≥ 4 Stellen) angegeben werden (`resolve_ids`).
Plan-Markierungen in `jdctl lg`: `★` wird geladen, `⏸` Fallback (deaktiviert), `✗` wird entfernt, `–` vom Nutzer deaktiviert.
Zustände in `jdctl dl` (`dl_state`): `✔ finished`, `▶ running`, `✗ failed` (Status passt auf `fail_pattern` oder
`skipped`), `⏸ disabled`, `· waiting`.

## 5. Ablauf und Algorithmen

### 5.1 `push` (Linksammler → Downloads), Funktion `plan_package()` + `push()`

Für jedes Linksammler-Paket:

1. **Dubletten** (Reihenfolge: ONLINE vor anderen, bevorzugte Hoster zuerst – der erste gewinnt):
   - gleiche URL → entfernen
   - gleicher Dateiname (case-insensitiv) **und** gleiche Größe **und** gleicher Hoster → entfernen
   - gleicher Name+Größe auf **anderem** Hoster = Mirror → bleibt als Fallback
     (`dedupe_mirrors: true` entfernt auch diese)
   - optional `remove_offline: true` → OFFLINE-Links entfernen
2. Vom Nutzer im Linksammler **deaktivierte** Links bleiben deaktiviert und sind keine Kandidaten (`plan["off"]`).
3. **Gruppierung**: nur Videodateien (`video_extensions`). Gruppenschlüssel = `episode_key(name)`:
   `S01E01` aus `S01E01`/`s1e1`/`1x01`, `E05` aus `Episode 5`/`Folge 5`/`Ep5`, sonst `""` (= ganzes Paket eine Gruppe).
4. **Sortierung je Gruppe** (`candidate_key`): Sprachrang → Verfügbarkeit (ONLINE < UNKNOWN < OFFLINE)
   → Hosterrang (`host_order`, Teilstring-Match) → größere Datei zuerst → Name.
5. Erster Kandidat je Gruppe wird **aktiviert**, alle weiteren **deaktiviert**. Nicht-Videodateien
   (Archive, .nfo, Untertitel …) bleiben aktiv.
6. API-Reihenfolge: `removeLinks` (Dubletten) → `setEnabled(false)` → `setEnabled(true)` →
   `moveToDownloadlist([], [paket])` → bei `autostart` `downloadcontroller/start`.
7. Jede Gruppe mit > 1 Kandidat wird als **Fallback-Gruppe** im Zustand gespeichert.

### 5.2 Spracherkennung, Funktion `detect_lang()`

Text = Dateiname (+ Kommentar). Normalisiert: lowercase, alle Nicht-Alphanumerika → Leerzeichen, mit Leerzeichen
umrahmt. Prüfreihenfolge (erster Treffer gewinnt):

| Ergebnis | Muster (vereinfacht) |
|---|---|
| `de-sub` | `german/ger/deutsch/de` + `sub/subs/subbed/untertitel/omu`, `gersub`, `sub german`, `omu` |
| `de` | `german`, `deutsch`, `ger`, `dl` (Dual Language, aber **nicht** `web dl`), `de dub` |
| `en-sub` | `english/eng/en` + sub, `engsub`, `sub english`, sowie bloßes `sub`/`subbed` |
| `en` | `english`, `eng`, `en dub`, `dubbed` |
| `other` | `french/vostfr/spanish/italian/russian/japanese/…` |
| `de`/`en` | Klammerform `[DE]`, `(EN)` |
| `unknown` | sonst |

Rangfolge über `language_order` (Standard: `de, de-sub, en, en-sub, unknown, other`).
Getestete Beispiele: `Show.S01E01.German.DL.1080p.mkv`→de, `…1080p.WEB-DL…`→unknown, `…Japanese.German.Sub…`→de-sub,
`…English.Subbed…`→en-sub, `…GerSub…`→de-sub, `Show [DE] Folge 3`→de, `…OmU…`→de-sub, `…VOSTFR…`→other.

### 5.3 Failover, Funktion `watch_once()` (Timer, jede Minute)

Für jede Fallback-Gruppe im Zustand:

- Kein Link der Gruppe mehr in der Downloadliste → Gruppe beenden.
- Irgendein Link der Gruppe `finished` → Gruppe erledigt; bei `cleanup_fallbacks: true` die übrigen Links entfernen.
- Aktiver Link gilt als **fehlgeschlagen**, wenn: `skipped`, oder `status` passt auf `fail_pattern`, oder
  (`stall_minutes` > 0, Controller läuft und `bytesLoaded` seit `stall_minutes` keinen neuen Höchststand erreicht).
  `running` allein ist kein Fortschritt: Neuversuche und zurückgesetzte Bytezähler setzen die Uhr nicht zurück.
- Bei Fehlschlag: aktiven Link deaktivieren, in `tried` aufnehmen, nächsten noch nicht versuchten Kandidaten
  aktivieren, Controller starten, falls er steht (Eigenheit 5). Keine Alternative mehr → `exhausted`, Meldung einmalig.
- Hat der Nutzer den aktiven Link selbst deaktiviert, aber einen anderen der Gruppe aktiviert, wird dieser als
  aktiv übernommen (kein Eingriff).

**Autopush** (`autopush: true`): Linksammler-Pakete, deren Signatur (`childCount`, `bytesTotal`) seit
`autopush_settle_seconds` unverändert ist und während der Crawler nicht sammelt, werden automatisch gepusht.
Gedacht für Links, die über das Browser-Addon/MyJDownloader in den Linksammler kommen.
**Achtung:** Klickt der Nutzer in MyJDownloader selbst „Download starten“, umgeht das den Filter.

### 5.4 Zustand (`/var/lib/jdctl/state.json`, überschreibbar per `JDCTL_STATE`)

```json
{
  "groups": [{
    "package": "Serie", "key": "S01E01", "created": 1791236451,
    "links": [{"uuid": 1791236433834, "name": "…German.DL….mkv", "url": "…", "lang": "de"}, …],
    "active": 1791236433834, "tried": [], "progress": [uuid, bytesLoaded, ts] | null, "exhausted": false
  }],
  "lg_seen": {"<pkgUUID>": [[childCount, bytesTotal], firstSeenTs]}
}
```
Atomar geschrieben (tmp + `os.replace`).

## 6. Konfiguration (`/etc/jdctl.json`, überschreibbar per `JDCTL_CONFIG`)

Fehlende Schlüssel = Standardwert; leere/ungültige Datei → Warnung + Standardwerte.

| Schlüssel | Standard | Bedeutung |
|---|---|---|
| `api` | `http://127.0.0.1:3128` | Basis-URL der lokalen API |
| `language_order` | `["de","de-sub","en","en-sub","unknown","other"]` | Sprachpriorität |
| `host_order` | `[]` | bevorzugte Hoster (Teilstrings), z. B. `["voe","vidmoly","filemoon","dood"]` |
| `video_extensions` | mkv, mp4, avi, … | was als Video gilt |
| `dedupe_mirrors` | false | gleiche Datei auf anderem Hoster ebenfalls entfernen |
| `remove_offline` | false | OFFLINE-Links beim Push entfernen |
| `autostart` | true | nach Push/Failover Controller starten |
| `linkcheck_wait` | 60 | `lg add`: so lange (s) auf den Linkcheck der neuen Links warten, bevor Pakete zusammengeführt/gepusht werden |
| `autopush` | false | Linksammler automatisch pushen (über `watch`) |
| `autopush_settle_seconds` | 60 | Ruhezeit vor Autopush |
| `cleanup_fallbacks` | false | nach Erfolg Alternativen entfernen |
| `stall_minutes` | 3 | Failover bei fehlendem Fortschritt (0 = aus) |
| `max_link_minutes` | 120 | Failover, wenn der aktive Link so lange nicht fertig ist (fängt Wiederholschleifen ab: Abbruch → Pause → neuer Versuch); 0 = aus |
| `problem_minutes` / `problem_pattern` | 1 / problem\|temporar\|retry… | Hosterproblem („Connection problems“ …) ohne neue Bytes so lange → Failover auf den nächsten Hoster; 0 = aus |
| `fail_pattern` | Regex | Statustexte, die als Fehler gelten |
| `shared_lock` | `""` | Sperrdatei auf einem von allen Watchern geteilten Ordner (Umgebung `JDCTL_SHARED_LOCK`); `lg add`/`lg push`/Autopush laufen darunter |
| `shared_lock_wait` | 30 | so lange (s) auf die Sperre warten, dann Exit 75 |
| `single_active` | false | `lg add --single-episode` nur, wenn kein Link läuft/wartet, sonst Exit 75 (Umgebung `JDCTL_SINGLE_ACTIVE=1`) |

**Mehrere Watcher an einem JDownloader:** Exit-Code **75** (`EX_TEMPFAIL`) heißt „belegt, nichts hinzugefügt“. Die
Watcher (`aw-watch`, `bs-watch`) lassen die Folge dann `new` und fragen später erneut. Beispiel-Stack:
[`../deploy/truenas-compose-aw-bs.yaml`](../deploy/truenas-compose-aw-bs.yaml).


### Schnelle Freigabe bei ausgeschöpften Hostern

`jdctl dl --json` ergänzt jeden Link um `failover_exhausted` (Boolean). Nur wenn die überwachte Gruppe
durch einen bestätigten Fehler/Timeout ausgeschöpft ist und alle noch vorhandenen Links versucht, deaktiviert, nicht laufend und nicht fertig
sind, ist der Wert `true`. Manuell wieder aktivierte Links verhindern das Signal. Die Watcher geben die Folge
beim nächsten Prüflauf frei, ohne zusätzlich `failed_grace_minutes` abzuwarten; das gilt auch bei nur einem Hoster.
Der Fehlversuch verwendet die vorhandenen Retry-/Zurückstellregeln. Fertige Videos haben Vorrang. Schlägt das
konfigurierte Entfernen der Links fehl, bleibt der Job zunächst für einen erneuten Bereinigungsversuch belegt.
Ist eine positive `max_job_minutes`-Frist seit `queued_at` überschritten, geben die Watcher den Slot trotz
Bereinigungsfehler frei: Die ausgeschöpften Links sind bereits bestätigt deaktiviert. Der Jobfehler nennt
die fehlgeschlagene Bereinigung; weitere aktive Links werden dabei nicht entfernt. `max_job_minutes: 0`
schaltet diese Obergrenze weiterhin ausdrücklich ab.

**Reviewhinweise:** Alte Zustandsdateien mit `exhausted`, aber ohne `exhausted_by_error`, liefern absichtlich
kein bestätigtes Erschöpfungssignal; sie werden nicht automatisch als Fehler migriert. Hier gelten weiter
die bisherigen Schonfristen und die konfigurierte Jobobergrenze. Kurze Problem-/Stillstandsfristen können
bei Free-Hostern legitime Warte- oder Abkühlphasen vorzeitig abbrechen. Bei einer gemeinsam genutzten
JDownloader-Instanz sind die Fristen beider Watcher abzustimmen; die kurzen Defaults ersetzen keine
Prüfung der tatsächlichen Hoster-Wartezeiten und der gemeinsamen Instanz.

**Bestehende Installation:** Explizite Werte in der gespeicherten `jdctl.json` bleiben erhalten. Für die kurzen
Fristen in **beiden** Watcher-Containern `/config/jdctl.json` unter Beibehaltung der übrigen Schlüssel anpassen:

```json
{
  "problem_minutes": 1,
  "stall_minutes": 3
}
```

Fehlende Schlüssel verwenden die neuen Defaults. Die Prüfung läuft standardmäßig minütlich, d. h. die
Reaktion erfolgt erst im nächsten Prüflauf nach Überschreiten der Frist; die Queue hat ihren eigenen Prüftakt.
`max_link_minutes` und `max_job_minutes` bleiben unabhängige absolute Obergrenzen. Die Schonfrist bleibt
für unbestätigte Fehler und manuell deaktivierte Links bestehen, nicht für bestätigte Erschöpfung.

## 7. Installation ohne Container (früherer Weg, im JDownloader-Host/LXC als root; die systemd-Units erzeugt `jdownloader-lxc.sh`)

```sh
systemctl stop jdownloader
echo '{"deprecatedapienabled": true, "deprecatedapilocalhostonly": true, "deprecatedapiport": 3128}' \
  > /opt/jdownloader/cfg/org.jdownloader.api.RemoteAPIConfig.json
chown jdownloader:jdownloader /opt/jdownloader/cfg/org.jdownloader.api.RemoteAPIConfig.json
install -m 755 jdctl.py /usr/local/bin/jdctl
install -m 755 jd-add  /usr/local/bin/jd-add
[ -s /etc/jdctl.json ] || jdctl config > /etc/jdctl.json
install -m 644 systemd/jdctl-watch.service systemd/jdctl-watch.timer /etc/systemd/system/
systemctl daemon-reload && systemctl enable --now jdctl-watch.timer
systemctl start jdownloader
jdctl status
```

Hinweis Proxmox: `pct exec <ct> -- …` hat **kein** `/usr/local/bin` im `PATH` → dort absolute Pfade verwenden
(`pct exec 150 -- /usr/local/bin/jdctl status`).

## 8. Teststand

**Verifiziert gegen echtes JDownloader 2** (lokaler HTTP-Testserver mit präparierten Dateinamen):
Hinzufügen, Plan-Anzeige, Push mit Sprachauswahl, Failover in Kette DE → DE-Sub → EN bei „File not found“ inkl.
Controller-Neustart, Gruppenabschluss, `cleanup_fallbacks`, Autopush, alle `lg`-Bearbeitungsbefehle,
ID-Suffixe, Filter `-s/--lang/--json`, `lg add --push` (nur neue Pakete).
**Offline-Unit-Test:** `../tests/test_jdctl_plan.py` (Dubletten, Mirror, Offline, Nutzer-deaktiviert, Gruppierung,
`dedupe_mirrors`, `host_order`).
**Nicht getestet:** echte Hoster (VOE, Doodstream, Filemoon, Vidmoly …), echte Captchas, `stall_minutes`-Pfad
mit realen Wartezeiten, Lauf im Proxmox-Container (nur Syntax/Einbettung geprüft).

## 9. Bekannte Grenzen / offene Punkte

- Sprache wird **nur aus Dateinamen** erkannt. Liefern Crawler Namen ohne Sprachmarker → `unknown`.
  Erweiterungspunkt: `LANG_PATTERNS` bzw. zusätzlich Paketname/Variante auswerten.
- Gruppierung ohne Episodenmarker fasst das ganze Paket zu einer Gruppe zusammen (bei Staffelpaketen ohne
  `SxxEyy` würde nur eine Datei geladen).
- Failover reagiert mit bis zu 60 s Verzögerung (Timer). `jdctl watch --loop 10` als Dienst wäre schneller.
- Captchas: Die API hat `captcha/list|get|solve|skip` (Existenz verifiziert, Lösen nicht getestet). Idee: ntfy-
  Benachrichtigung mit Bild + kleine Lösungs-Webseite. Nicht implementiert.
- Benachrichtigungen bei fertig/fehlgeschlagen/abgebrochen (Webhook/ntfy/Programm) sind **nicht implementiert**.
  Die JDownloader-Erweiterung „Event Scripter“ ließ sich headless installieren (`extensions/install` + Update +
  Neustart), aber nicht aktivieren; Skripte feuerten im Test nicht. Empfohlener Weg: Zustandswechsel in
  `watch_once()` erkennen und dort Hooks auslösen.
- Die lokale API ist unverschlüsselt und ohne Authentifizierung – nur auf 127.0.0.1 betreiben.

## 10. Code-Landkarte (`jdctl.py`)

| Bereich | Funktionen |
|---|---|
| Konfig/Zustand | `load_config`, `load_state`, `save_state` |
| API | `api`, `dl_links`, `dl_packages`, `lg_links`, `lg_packages` |
| Sprache/Gruppen | `detect_lang`, `episode_key`, `is_video`, `lang_rank`, `host_rank`, `candidate_key`, `plan_package` |
| Ausgabe-Helfer | `hsize`, `heta`, `dl_state`, `roles_from_state`, `resolve_ids` |
| Befehle | `cmd_status`, `cmd_control`, `cmd_dl_list`, `cmd_dl_action`, `cmd_lg_list`, `cmd_lg_add`, `cmd_lg_action`, `push`, `cmd_lg_push`, `watch_once`, `cmd_watch`, `cmd_groups`, `cmd_config` |
| CLI | `main` (argparse) |

Code-Kommentare, Hilfetexte und Ausgaben sind auf Deutsch.
