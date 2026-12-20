#!/usr/bin/env python3
"""bs-watch – überwacht Serien auf Burning Series (bs.to) und lädt neue Episoden über jd-add.

Ablauf je Lauf (`bs-watch run`, vom Timer aufgerufen):
  1. scan:  „Neueste Episoden“ der Startseite lesen; betroffene Staffeln beobachteter Serien neu einlesen,
            zusätzlich regelmäßig alle Staffeln (full_sync_hours).
  2. queue: für neue Episoden die Hoster-Seiten der besten gewünschten Sprache ermitteln und mit
            `jd-add --json --single-episode` an JDownloader übergeben. bs.to gibt den eigentlichen Hoster-Link
            nur nach einem reCAPTCHA heraus; das erledigt das bs.to-Plugin von JDownloader (Captcha lösen in
            JDownloader, über MyJDownloader oder einen dort eingetragenen Captcha-Dienst). Darum je Versuch nur
            `hosters_per_try` Hoster (Standard 0 = alle Hoster; jeder kostet ein Captcha), beim nächsten Versuch der nächste.
  3. check: über `jdctl dl --json` prüfen, ob ein Link der Episode fertig ist → erledigt.
            Sind alle Links fehlgeschlagen, wird später ein neuer Versuch gestartet.
  4. media: mit `media_dir` fertige Dateien umbenennen (<Kürzel>-S01E12-<Titel>.GerDub.mp4), in den
            Medienordner verschieben und Jellyfin den neuen Pfad melden.
Zustand in SQLite (Standard /var/lib/bs-watch/bs-watch.db).
"""
import argparse
import errno
import fcntl
import html
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request

CONFIG_PATH = os.environ.get("BS_WATCH_CONFIG", "/etc/bs-watch.json")

DEFAULT_CONFIG = {
    # bs.to selbst ist in Deutschland per DNS gesperrt; die Spiegel stehen auf https://burningseries.domains/
    "base_url": "https://burningseries.ac",
    "db": "/var/lib/bs-watch/bs-watch.db",
    "jd_add": "/usr/local/bin/jd-add",
    "jdctl": "/usr/local/bin/jdctl",
    # gewünschte Sprachen in Reihenfolge (de, de-sub, en-sub, en); je Serie überschreibbar
    "languages": ["de"],
    # erscheint später eine bessere Sprache, die Episode erneut laden
    "upgrade_language": False,
    # alle Staffeln beobachteter Serien spätestens nach so vielen Stunden neu einlesen
    "full_sync_hours": 24,
    # Pause zwischen zwei Anfragen an bs.to (Sekunden)
    "request_delay": 1.5,
    "user_agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128 Safari/537.36",
    # bevorzugte Hoster zuerst, nicht genannte danach; leer = Reihenfolge der Seite
    "host_order": [],
    # so viele Hoster je Versuch an JDownloader geben (jeder kostet dort ein Captcha); 0 = alle.
    # Der nächste Versuch nimmt die nächsten Hoster der Liste.
    "hosters_per_try": 0,
    # so lange darf jd-add dauern – JDownloader wartet beim Einsammeln auf das gelöste Captcha
    "jd_add_timeout": 900,
    # höchstens so viele Episoden je Lauf an JDownloader geben / gleichzeitig in JDownloader;
    # 1/1 = immer nur eine Folge: die nächste erst, wenn die vorige fertig oder fehlgeschlagen ist
    "max_queue_per_run": 1,
    "max_active": 1,
    # Zielordner (None = JDownloader-Standard); Platzhalter: {series} {season} {episode} {lang} {season_dir}
    "download_dir": None,
    "package_name": "{series} - {code} [{lang}]",
    # so lange dürfen alle Links einer Episode fehlgeschlagen sein (jdctl-Failover läuft minütlich)
    "failed_grace_minutes": 20,
    # jeder Versuch nimmt einen anderen Hoster, darum mehr Versuche und kürzere Pausen als bei aw-watch
    "max_attempts": 4,
    "retry_minutes": 30,
    # fehlgeschlagene Links vor einem neuen Versuch aus der Downloadliste entfernen
    "remove_failed_links": True,
    # Failsafe gegen hängende Folgen: höchstens so lange (Minuten) darf eine Folge den Download-Platz belegen
    # (Wiederholschleife eines Hosters, Warten ohne Ende). Danach werden ihre Links entfernt, die Folge zählt als
    # Fehlversuch und die nächste kommt dran. 0 = aus.
    "max_job_minutes": 240,
    # nach max_attempts Fehlversuchen die Folge nicht aufgeben, sondern zurückstellen: erst nach so vielen Stunden
    # wieder versuchen (andere Folgen laufen inzwischen weiter), höchstens max_rounds Runden, dann failed
    "defer_hours": 48,
    "max_rounds": 4,
    # fertige Dateien hierher verschieben (None = aus), z. B. der Jellyfin-Medienordner; muss für bs-watch unter
    # demselben Pfad erreichbar sein wie die Downloads von JDownloader (z. B. beide Container: /output)
    "media_dir": None,
    # nur diese Dateiendungen gelten als fertige Folge; Untertitel u. ä. aus demselben Paket werden nie als Folge
    # übernommen (sonst würde eine .srt statt des Videos umbenannt/verschoben)
    "video_extensions": ["mkv", "mp4", "avi", "m4v", "mov", "wmv", "webm", "flv", "ts", "mpg", "mpeg"],
    # Unterordner und Dateiname (ohne Endung); Platzhalter: {series} {handle} {slug} {season} {episode} {code}
    # {title} {lang}. Specials: Staffel 0, code S00E01 (Jellyfin: Specials).
    "media_path": "{series}/Season {season:02d}",
    "media_name": "{handle}-{code}-{title}.{lang}",
    # Jellyfin über neue Dateien informieren (None = aus): POST /Library/Media/Updated mit dem Dateipfad;
    # jellyfin_media_dir = media_dir aus Sicht von Jellyfin, falls dort anders eingebunden
    "jellyfin_url": None,
    "jellyfin_api_key": None,
    "jellyfin_media_dir": None,
    # mit Jellyfin: nichts verschieben, solange ein Bibliotheksscan läuft; nach jeder Meldung mindestens so lange
    # warten (Jellyfin beginnt erst nach „LibraryMonitorDelay“, Standard 60 s, mit dem Einlesen). Was in der
    # Zwischenzeit fertig wird, bleibt im Download-Ordner und wird danach gemeinsam verschoben.
    "jellyfin_settle_seconds": 90,
}
# per Umgebung überschreibbar (Container): BS_MEDIA_DIR, BS_JELLYFIN_URL, …, BS_JELLYFIN_SETTLE_SECONDS
ENV_KEYS = ("media_dir", "jellyfin_url", "jellyfin_api_key", "jellyfin_media_dir", "jellyfin_settle_seconds")

# Sprachkürzel von bs.to (letzter Teil der Episoden-URL) → eigener Sprachcode
SITE_LANG = {"de": "de", "des": "de-sub", "jps": "en-sub", "en": "en"}
LANG_LABEL = {"de": "DE", "de-sub": "DE-Sub", "en-sub": "EN-Sub", "en": "EN"}
LANG_TAG = {"de": "GerDub", "de-sub": "GerSub", "en-sub": "EngSub", "en": "EngDub"}     # im Dateinamen

# ---------------------------------------------------------------- Konfiguration


def load_config():
    cfg = dict(DEFAULT_CONFIG)
    try:
        with open(CONFIG_PATH) as f:
            text = f.read()
        if text.strip():
            cfg.update(json.loads(text))
    except FileNotFoundError:
        pass
    except json.JSONDecodeError as e:
        print(f"Warnung: {CONFIG_PATH} ist kein gültiges JSON ({e}) – verwende Standardwerte", file=sys.stderr)
    for key in ENV_KEYS:
        value = os.environ.get("BS_" + key.upper())
        if not value:
            continue
        if isinstance(DEFAULT_CONFIG[key], int):
            try:
                value = int(value)
            except ValueError:
                print(f"Warnung: BS_{key.upper()}={value!r} ist keine Zahl – ignoriert", file=sys.stderr)
                continue
        cfg[key] = value
    return cfg


CFG = load_config()


def log(msg):
    print(msg, flush=True)

# ---------------------------------------------------------------- HTTP


class FetchError(Exception):
    pass


_last_request = [0.0]


def _throttle():
    wait = _last_request[0] + CFG["request_delay"] - time.time()
    if wait > 0:
        time.sleep(wait)
    _last_request[0] = time.time()


def site_url(path):
    return urllib.parse.urljoin(CFG["base_url"].rstrip("/") + "/", path.lstrip("/"))


def fetch(path):
    url = site_url(path)
    for attempt in range(3):
        _throttle()
        req = urllib.request.Request(url, headers={"User-Agent": CFG["user_agent"], "Accept-Language": "de"})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as e:
            if e.code == 404:
                raise FetchError(f"{url}: nicht gefunden")
            err = f"HTTP {e.code}"
        except (urllib.error.URLError, OSError) as e:
            err = str(getattr(e, "reason", e))
        time.sleep(5 * (attempt + 1))
    raise FetchError(f"{url}: {err}")

# ---------------------------------------------------------------- Parser


def _text(fragment):
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", fragment or ""))).strip()


SLUG_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]*")


def parse_slug(arg):
    """Slug aus URL (…/serie/<Slug>/…, beliebiger Spiegel) oder direkt. Groß-/Kleinschreibung zählt."""
    m = re.search(r"(?:^|/)serie/([^/?#]+)", arg or "")
    slug = m.group(1) if m else (arg or "").strip().strip("/")
    if not SLUG_RE.fullmatch(slug):
        raise ValueError(f"ungültiger Serien-Slug: {arg}")
    return slug


# serie/<Slug>/<Staffel>/<Folge>-<Titel>[/<Sprache>[/<Hoster>]] – Links auf bs.to sind relativ (ohne „/“)
EP_URL_RE = re.compile(r"(?:^|/)serie/([A-Za-z0-9-]+)/(\d+)/(\d+)(-[^/?#\"]*)?(?:/([a-z]+)(?:/([^/?#\"]+))?)?/?$")


def parse_episode_url(url):
    """→ {slug, season, episode, path, lang, site_lang, hoster} oder None.

    path = Episode ohne Sprache („/serie/X/1/1-Titel“); lang = eigener Code (None ohne Sprachteil)."""
    m = EP_URL_RE.search(html.unescape(url or ""))
    if not m:
        return None
    slug, season, episode, rest, site_lang, hoster = m.groups()
    return {"slug": slug, "season": int(season), "episode": int(episode),
            "path": f"/serie/{slug}/{season}/{episode}{rest or ''}",
            "lang": SITE_LANG.get(site_lang, site_lang) if site_lang else None, "site_lang": site_lang,
            "hoster": urllib.parse.unquote(hoster) if hoster else None}


def parse_season_page(text, slug):
    """Serien-/Staffelseite (immer genau eine Staffel in einer Sprache) →
    {title, seasons: [n], season, site_langs: [kürzel], site_lang: kürzel|None, episodes: [...]}.

    Fehlt die angefragte Sprache, zeigt bs.to eine andere – maßgeblich sind die Sprachteile der Hoster-Links."""
    if 'id="sp_left"' not in text:
        raise FetchError(f"{slug}: keine Serienseite (Serie existiert nicht?)")
    m = re.search(r'<div id="sp_left">\s*<h2>(.*?)(?:<small>(.*?)</small>)?\s*</h2>', text, re.S)
    title = _text(m.group(1)) if m else slug
    seasons = sorted({int(n) for n in re.findall(r'<li class="s(\d+)[^"]*">\s*<a href="/?serie/' + re.escape(slug)
                                                 + r'/\d+', text)})
    sel = re.search(r'<select class="series-language">(.*?)</select>', text, re.S)
    options = re.findall(r'<option value="([a-z]+)"([^>]*)>', sel.group(1)) if sel else []
    site_langs = [v for v, _ in options]
    site_lang = next((v for v, attrs in options if "selected" in attrs), site_langs[0] if site_langs else None)
    episodes = []
    table = re.search(r'<table class="episodes">(.*?)</table>', text, re.S)
    for row in re.findall(r"<tr[^>]*>(.*?)</tr>", table.group(1) if table else "", re.S):
        hrefs = [parse_episode_url(h) for h in re.findall(r'href="([^"]+)"', row)]
        hrefs = [h for h in hrefs if h and h["slug"] == slug]
        if not hrefs:
            continue
        first = hrefs[0]
        t = re.search(r"<strong>(.*?)</strong>", row, re.S)
        ep_title = _text(t.group(1)) if t else ""
        if not ep_title:
            a = re.search(r'title="([^"]*)"', row)
            ep_title = _text(a.group(1)) if a else ""
        langs = {}
        for h in hrefs:
            if h["hoster"] and h["lang"]:
                langs.setdefault(h["lang"], f"{h['path']}/{h['site_lang']}")
        episodes.append({"season": first["season"], "episode": first["episode"], "path": first["path"],
                         "title": ep_title, "langs": langs})
    season = episodes[0]["season"] if episodes else None
    return {"title": title, "seasons": seasons, "season": season, "site_langs": site_langs, "site_lang": site_lang,
            "episodes": episodes}


def parse_new_episodes(text):
    """Startseite, Abschnitt „Neueste Episoden“ → [{slug, season, episode, lang}]."""
    m = re.search(r'<section id="newest_episodes">(.*?)</section>', text, re.S)
    if not m:
        raise FetchError("Startseite: „Neueste Episoden“ nicht gefunden (Seitenaufbau geändert?)")
    out = []
    for href in re.findall(r'<a href="([^"]+)"', m.group(1)):
        info = parse_episode_url(href)
        if info and info["lang"]:
            out.append({k: info[k] for k in ("slug", "season", "episode", "lang")})
    return out


def parse_episode_page(text):
    """Episodenseite (eine Sprache) → [{lang, hoster, path}] in Seitenreihenfolge."""
    if 'class="hoster-player deactivated"' in text:
        return []
    m = re.search(r'<ul class="hoster-tabs top">(.*?)</ul>', text, re.S)
    links, seen = [], set()
    for href in re.findall(r'href="([^"]+)"', m.group(1) if m else ""):
        info = parse_episode_url(href)
        if info and info["hoster"] and info["lang"]:
            path = f"{info['path']}/{info['site_lang']}/{urllib.parse.quote(info['hoster'])}"
            if path not in seen:
                seen.add(path)
                links.append({"lang": info["lang"], "hoster": info["hoster"], "path": path})
    return links

# ---------------------------------------------------------------- Datenbank

SCHEMA = """
CREATE TABLE IF NOT EXISTS series (
    id INTEGER PRIMARY KEY,
    slug TEXT NOT NULL UNIQUE,
    title TEXT NOT NULL,
    languages TEXT,                       -- JSON-Liste, NULL = Konfiguration
    handle TEXT,                          -- Kürzel für Dateinamen, NULL = Anfangsbuchstaben des Titels
    specials INTEGER NOT NULL DEFAULT 0,  -- Staffel 0 („Specials“) mitladen
    start_season INTEGER NOT NULL DEFAULT 0,
    start_episode INTEGER NOT NULL DEFAULT 0,
    active INTEGER NOT NULL DEFAULT 1,
    added_at INTEGER NOT NULL,
    last_full_sync INTEGER
);
CREATE TABLE IF NOT EXISTS episodes (
    id INTEGER PRIMARY KEY,
    series_id INTEGER NOT NULL REFERENCES series(id) ON DELETE CASCADE,
    url TEXT NOT NULL,                    -- Episodenseite ohne Sprache, z. B. /serie/X/1/1-Titel
    season INTEGER NOT NULL,              -- 0 = Specials
    episode INTEGER NOT NULL,
    title TEXT,
    ignored INTEGER NOT NULL DEFAULT 0,   -- beim Hinzufügen schon vorhanden / vor dem Startpunkt
    first_seen INTEGER NOT NULL,
    UNIQUE (series_id, season, episode)
);
CREATE TABLE IF NOT EXISTS episode_langs (
    episode_id INTEGER NOT NULL REFERENCES episodes(id) ON DELETE CASCADE,
    lang TEXT NOT NULL,
    path TEXT NOT NULL,                   -- Episodenseite in dieser Sprache, z. B. /serie/X/1/1-Titel/de
    first_seen INTEGER NOT NULL,
    PRIMARY KEY (episode_id, lang)
);
CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY,
    episode_id INTEGER NOT NULL REFERENCES episodes(id) ON DELETE CASCADE,
    lang TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'new',   -- new, queued, done, failed, skipped
    attempts INTEGER NOT NULL DEFAULT 0,
    next_try INTEGER NOT NULL DEFAULT 0,
    package TEXT,
    link_uuids TEXT,                      -- JSON-Liste der JDownloader-Link-UUIDs
    created_at INTEGER NOT NULL,
    queued_at INTEGER,
    stuck_since INTEGER,
    done_at INTEGER,
    error TEXT,
    file TEXT,                            -- fertige Datei laut JDownloader
    media_file TEXT,                      -- nach dem Verschieben in media_dir
    move_error TEXT,
    rounds INTEGER NOT NULL DEFAULT 0,    -- wie oft die Folge nach max_attempts Fehlversuchen zurückgestellt wurde
    UNIQUE (episode_id, lang)
);
CREATE INDEX IF NOT EXISTS jobs_status ON jobs(status);
CREATE TABLE IF NOT EXISTS jellyfin_pending (path TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
"""


def db_open():
    os.makedirs(os.path.dirname(os.path.abspath(CFG["db"])), exist_ok=True)
    # `bs-watch media` schreibt neben Läufen/Weboberfläche; die halten Schreibsperren u. U. über jdctl-Aufrufe
    db = sqlite3.connect(CFG["db"], timeout=150)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys = ON")
    db.executescript(SCHEMA)
    # Spalten, die nach der ersten Version dazukamen
    if "rounds" not in {r["name"] for r in db.execute("PRAGMA table_info(jobs)")}:
        db.execute("ALTER TABLE jobs ADD COLUMN rounds INTEGER NOT NULL DEFAULT 0")
    db.commit()
    return db


def meta_get(db, key, default=None):
    r = db.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return r["value"] if r else default


def meta_set(db, key, value):
    if value is None:
        db.execute("DELETE FROM meta WHERE key = ?", (key,))
    else:
        db.execute("INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                   (key, str(value)))
    db.commit()


def series_langs(s):
    return json.loads(s["languages"]) if s["languages"] else CFG["languages"]


def get_series(db, arg):
    s = db.execute("SELECT * FROM series WHERE slug = ?", (parse_slug(arg),)).fetchone()
    if not s:
        sys.exit(f"Serie {arg} wird nicht beobachtet")
    return s


def episode_code(season, episode):
    return f"S{season:02d}E{episode:02d}"


HANDLE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,39}")


def default_handle(title):
    """Anfangsbuchstaben der Wörter: „The Exiled Heavy Knight knows how to game the System“ → TEHKkhtgtS"""
    ascii_ = unicodedata.normalize("NFKD", title).encode("ascii", "ignore").decode()
    return "".join(w[0] for w in re.findall(r"[A-Za-z0-9]+", ascii_))[:40] or "Serie"


def parse_handle(text):
    if not HANDLE_RE.fullmatch(text or ""):
        raise ValueError(f"ungültiges Kürzel {text!r}: 1–40 Zeichen, Buchstaben, Ziffern, . _ -")
    return text


def series_handle(s):
    return s["handle"] or default_handle(s["title"])

# ---------------------------------------------------------------- Scan


def sync_series(db, s, seasons=None, ignore_all=False):
    """Staffelseiten einlesen und Episoden/Sprachen speichern. seasons=None → alle Staffeln.

    bs.to zeigt je Seite eine Staffel in einer Sprache: gelesen werden die Standardsprache der Staffel und die
    übrigen gewünschten Sprachen (series_langs), die es für diese Staffel gibt.
    Liefert die Anzahl neuer Episoden und neuer Sprachfassungen."""
    now = int(time.time())
    first = None
    if seasons is None:
        first = parse_season_page(fetch(f"/serie/{s['slug']}"), s["slug"])
        seasons = first["seasons"] or ([first["season"]] if first["season"] is not None else [])
    seasons = [n for n in seasons if n > 0 or s["specials"]]
    wanted = {code for code, lang in SITE_LANG.items() if lang in series_langs(s)}
    new_eps = new_langs = 0
    for n in seasons:
        page = parse_season_page(fetch(f"/serie/{s['slug']}/{n}"), s["slug"])
        pages = [page]
        for code in page["site_langs"]:
            if code != page["site_lang"] and code in wanted:
                pages.append(parse_season_page(fetch(f"/serie/{s['slug']}/{n}/{code}"), s["slug"]))
        for pg in pages:
            german = pg["site_lang"] == "de"
            for e in pg["episodes"]:
                if e["season"] != n:
                    continue
                row = db.execute("SELECT id, title FROM episodes WHERE series_id = ? AND season = ? AND episode = ?",
                                 (s["id"], e["season"], e["episode"])).fetchone()
                if row:
                    eid = row["id"]
                    # deutscher Titel bevorzugt, sonst der zuerst gesehene
                    if e["title"] and (german or not row["title"]):
                        db.execute("UPDATE episodes SET title = ?, url = ? WHERE id = ?", (e["title"], e["path"], eid))
                else:
                    before_start = e["season"] > 0 and \
                        (e["season"], e["episode"]) < (s["start_season"], s["start_episode"])
                    eid = db.execute(
                        "INSERT INTO episodes (series_id, url, season, episode, title, ignored, first_seen) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (s["id"], e["path"], e["season"], e["episode"], e["title"],
                         int(ignore_all or before_start), now)).lastrowid
                    new_eps += 1
                for lang, path in e["langs"].items():
                    cur = db.execute("INSERT OR IGNORE INTO episode_langs (episode_id, lang, path, first_seen) "
                                     "VALUES (?, ?, ?, ?)", (eid, lang, path, now))
                    new_langs += cur.rowcount
    if first:
        db.execute("UPDATE series SET last_full_sync = ?, title = ? WHERE id = ?", (now, first["title"], s["id"]))
    db.commit()
    return new_eps, new_langs


def scan(db, full=False):
    series = {s["slug"]: s for s in db.execute("SELECT * FROM series WHERE active = 1")}
    if not series:
        return
    todo = {}
    try:
        for e in parse_new_episodes(fetch("/")):
            s = series.get(e["slug"])
            # ungewünschte Sprachen liest sync_series nicht ein – sonst würde die Staffel bei jedem Scan neu gelesen
            if not s or e["lang"] not in series_langs(s) or (e["season"] == 0 and not s["specials"]):
                continue
            known = db.execute(
                "SELECT 1 FROM episodes e JOIN episode_langs l ON l.episode_id = e.id "
                "WHERE e.series_id = ? AND e.season = ? AND e.episode = ? AND l.lang = ?",
                (s["id"], e["season"], e["episode"], e["lang"])).fetchone()
            if not known:
                todo.setdefault(s["slug"], set()).add(e["season"])
    except FetchError as e:
        log(f"Warnung: {e}")
    stale = time.time() - CFG["full_sync_hours"] * 3600
    for slug, s in series.items():
        if full or not s["last_full_sync"] or s["last_full_sync"] < stale:
            seasons = None
        elif slug in todo:
            seasons = sorted(todo[slug])
        else:
            continue
        yield_db_lock()
        try:
            n_eps, n_langs = sync_series(db, s, seasons)
        except FetchError as e:
            log(f"{s['title']}: {e}")
            continue
        if n_eps or n_langs:
            log(f"{s['title']}: {n_eps} neue Episode(n), {n_langs} neue Sprachfassung(en)")


def reconcile_pending_jobs(db, s):
    """Noch nicht übergebene Jobs für abgewählte Sprachen entfernen; Historie erhalten."""
    prefs = series_langs(s)
    for j in db.execute("SELECT j.id, j.lang FROM jobs j JOIN episodes e ON e.id = j.episode_id "
                        "WHERE e.series_id = ? AND j.status = 'new'", (s["id"],)).fetchall():
        if j["lang"] not in prefs:
            db.execute("DELETE FROM jobs WHERE id = ?", (j["id"],))


def plan_jobs(db):
    """Jobs für Episoden anlegen, deren beste gewünschte Sprache noch nicht geladen/geplant ist."""
    now, created = int(time.time()), 0
    for s in db.execute("SELECT * FROM series WHERE active = 1").fetchall():
        reconcile_pending_jobs(db, s)
        prefs = series_langs(s)
        for e in db.execute("SELECT id FROM episodes WHERE series_id = ? AND ignored = 0 "
                            "AND (season > 0 OR ?)", (s["id"], s["specials"])).fetchall():
            have = {r["lang"] for r in db.execute("SELECT lang FROM episode_langs WHERE episode_id = ?", (e["id"],))}
            best = next((l for l in prefs if l in have), None)
            if not best:
                continue
            jobs = {r["lang"]: r["status"] for r in db.execute("SELECT lang, status FROM jobs WHERE episode_id = ?",
                                                                (e["id"],))}
            if best in jobs:
                continue
            if jobs:
                # schon eine Fassung geplant/geladen: nur bei upgrade_language und wenn alle bisherigen schlechter sind
                rank = {l: i for i, l in enumerate(prefs)}
                if not CFG["upgrade_language"] or any(rank.get(l, 99) < rank[best] for l in jobs):
                    continue
            db.execute("INSERT INTO jobs (episode_id, lang, created_at) VALUES (?, ?, ?)", (e["id"], best, now))
            created += 1
    db.commit()
    return created

# ---------------------------------------------------------------- JDownloader


def _safe(name):
    return re.sub(r"\s+", " ", re.sub(r'[\\/:*?"<>|\x00-\x1f]+', " ", name)).strip(" .") or "unbenannt"


def job_info(db, job_id):
    return db.execute(
        "SELECT j.*, e.url, e.season, e.episode, e.title AS ep_title, s.title AS series, s.slug, s.handle, "
        "l.path AS lang_path FROM jobs j JOIN episodes e ON e.id = j.episode_id JOIN series s ON s.id = e.series_id "
        "LEFT JOIN episode_langs l ON l.episode_id = j.episode_id AND l.lang = j.lang WHERE j.id = ?",
        (job_id,)).fetchone()


def fail_job(db, j, error, final=False, dry_run=False):
    """Fehlversuch buchen. Nach max_attempts Versuchen wird die Folge zurückgestellt (defer_hours später wieder,
    attempts neu ab 0), damit sie die Schleife nicht blockiert und trotzdem nicht vergessen wird; erst nach
    max_rounds Runden gilt sie als failed. final=True (Links von Hand entfernt) gibt sofort auf."""
    if dry_run:
        log(f"Probelauf: Job #{j['id']}: {error} (unverändert)")
        return
    attempts = j["attempts"] + 1
    rounds = j["rounds"] or 0
    deferred = not final and attempts >= CFG["max_attempts"] and rounds + 1 < CFG["max_rounds"]
    final = final or (attempts >= CFG["max_attempts"] and not deferred)
    wait = CFG["defer_hours"] * 3600 if deferred else CFG["retry_minutes"] * 60
    db.execute("UPDATE jobs SET status = ?, attempts = ?, rounds = ?, next_try = ?, error = ?, stuck_since = NULL, "
               "link_uuids = CASE WHEN ? THEN link_uuids ELSE NULL END WHERE id = ?",
               ("failed" if final else "new", 0 if deferred else attempts, rounds + 1 if deferred else rounds,
                int(time.time()) + wait, error, int(final), j["id"]))
    db.commit()
    label = f"{j['series']} {episode_code(j['season'], j['episode'])} [{LANG_LABEL.get(j['lang'], j['lang'])}]"
    if final:
        log(f"{label}: {error} – aufgegeben")
    elif deferred:
        log(f"{label}: {error} – {CFG['max_attempts']} Fehlversuche, zurückgestellt "
            f"(Runde {rounds + 1}/{CFG['max_rounds']}), nächste Folge kommt dran; neuer Versuch in {CFG['defer_hours']} h")
    else:
        log(f"{label}: {error} – neuer Versuch in {CFG['retry_minutes']} min")


def host_sort_key(link):
    order = [h.lower() for h in CFG["host_order"]]
    return next((i for i, h in enumerate(order) if h in link["hoster"].lower()), len(order))


# so meldet JDownloader einen Crawler-Link, dessen Captcha nicht gelöst wurde (Name „Wrong Captcha!<Hoster>“)
CAPTCHA_RETRY_HOST = "linkcrawlerretry"


def pick_hosters(links, attempt):
    """Hoster für diesen Versuch: hosters_per_try Stück ab Position attempt × hosters_per_try (reihum)."""
    n = CFG["hosters_per_try"]
    if not n or n >= len(links):
        return links
    start = (attempt * n) % len(links)
    return (links[start:] + links[:start])[:n]


JD_BUSY = 75     # Exit-Code von jd-add/jdctl: JDownloader belegt (anderer Watcher, ein Download gleichzeitig)


def queue_job(db, j, dry_run=False):
    label = f"{j['series']} {episode_code(j['season'], j['episode'])} [{LANG_LABEL.get(j['lang'], j['lang'])}]"
    if not j["lang_path"]:
        return fail_job(db, j, "Sprachfassung nicht mehr bekannt (`bs-watch sync` liest neu ein)", dry_run=dry_run)
    try:
        links = [l for l in parse_episode_page(fetch(j["lang_path"])) if l["lang"] == j["lang"]]
    except FetchError as e:
        return fail_job(db, j, str(e), dry_run=dry_run)
    if not links:
        return fail_job(db, j, "keine Hoster-Links in dieser Sprache", dry_run=dry_run)
    links.sort(key=host_sort_key)
    links = pick_hosters(links, j["attempts"])
    urls = [site_url(l["path"]) for l in links]
    fields = {"series": _safe(j["series"]), "season": j["season"], "episode": j["episode"],
              "lang": LANG_LABEL.get(j["lang"], j["lang"]), "code": episode_code(j["season"], j["episode"]),
              "season_dir": "Specials" if j["season"] == 0 else f"Staffel {j['season']:02d}"}
    pkg = _safe(CFG["package_name"].format(**fields))
    cmd = [CFG["jd_add"], "--json", "--single-episode", "--pkg", pkg]
    if CFG["download_dir"]:
        cmd += ["--dir", CFG["download_dir"].format(**fields)]
    cmd += urls
    hosts = ", ".join(l["hoster"] for l in links)
    if dry_run:
        log(f"{label}: würde {len(urls)} Link(s) übergeben ({hosts})")
        return
    log(f"{label}: übergebe {len(urls)} Link(s) an jd-add ({hosts}) – JDownloader fragt ein Captcha je Link ab")
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=CFG["jd_add_timeout"])
    except (OSError, subprocess.TimeoutExpired) as e:
        return fail_job(db, j, f"jd-add: {e} (Captcha nicht gelöst?)")
    if p.returncode == JD_BUSY:
        # anderer Watcher übergibt gerade oder lädt noch (ein Download gleichzeitig): Versuch nicht verbrauchen
        log(f"{label}: JDownloader belegt – warte ({(p.stderr or p.stdout).strip()[-200:]})")
        return "busy"
    if p.returncode != 0:
        return fail_job(db, j, f"jd-add Exit {p.returncode}: {(p.stderr or p.stdout).strip()[-300:]}")
    try:
        res = json.loads(p.stdout.strip().splitlines()[-1])
        links_jd = [l for pk in res["packages"] for l in pk["links"]]
        uuids = [l["uuid"] for l in links_jd if l.get("host") != CAPTCHA_RETRY_HOST]
        retry = [l["uuid"] for l in links_jd if l.get("host") == CAPTCHA_RETRY_HOST]
    except (ValueError, KeyError, IndexError, TypeError):
        return fail_job(db, j, f"jd-add: unerwartete Ausgabe {p.stdout.strip()[-200:]!r} – jdctl gepatcht?")
    if retry:
        # Platzhalter „Wrong Captcha!…“ des bs.to-Plugins: sofort entfernen statt 20 min auf „fehlgeschlagen“ warten
        subprocess.run([CFG["jdctl"], "dl", "rm"] + [str(u) for u in retry], capture_output=True, text=True,
                       timeout=120)
    if not uuids and retry:
        return fail_job(db, j, f"Captcha nicht gelöst ({hosts}) – JDownloader braucht einen Captcha-Löser "
                               "(MyJDownloader verbunden oder Captcha-Dienst eingetragen)")
    if not uuids:
        return fail_job(db, j, f"JDownloader hat keine Links angelegt ({hosts}: Captcha nicht gelöst, offline "
                               "oder Crawler-Fehler)")
    db.execute("UPDATE jobs SET status = 'queued', package = ?, link_uuids = ?, queued_at = ?, stuck_since = NULL, "
               "error = NULL WHERE id = ?", (pkg, json.dumps(uuids), int(time.time()), j["id"]))
    db.commit()
    log(f"{label}: in JDownloader als „{pkg}“ ({len(uuids)} Link(s))")


def queue(db, dry_run=False):
    active = db.execute("SELECT COUNT(*) FROM jobs WHERE status = 'queued'").fetchone()[0]
    limit = max(0, min(CFG["max_queue_per_run"], CFG["max_active"] - active))
    if not limit:
        return
    rows = db.execute(
        "SELECT j.id, j.lang, s.languages FROM jobs j JOIN episodes e ON e.id = j.episode_id "
        "JOIN series s ON s.id = e.series_id "
        "WHERE j.status = 'new' AND j.next_try <= ? AND s.active = 1 "
        "AND (e.season > 0 OR s.specials = 1) "
        "ORDER BY j.attempts > 0, s.id, e.season = 0, e.season, e.episode", (int(time.time()),)).fetchall()
    # Folgen mit Fehlversuch kommen nach allen frischen: eine kaputte Folge blockiert nicht wieder und wieder den Platz
    # Erst filtern, dann begrenzen: abgewählte Jobs dürfen keine freien Plätze blockieren.
    rows = [r for r in rows if r["lang"] in series_langs(r)][:limit]
    if rows and not dry_run:
        # JDownloader nicht erreichbar (z. B. Neustart): nichts übergeben, statt Versuche zu verbrauchen
        try:
            jd_links()
        except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as e:
            log(f"JDownloader nicht erreichbar, {len(rows)} Episode(n) warten: {e}")
            return
    for r in rows:
        if queue_job(db, job_info(db, r["id"]), dry_run) == "busy":
            break


def jd_links(timeout=120):
    p = subprocess.run([CFG["jdctl"], "dl", "-s", "all", "--json"], capture_output=True, text=True, timeout=timeout)
    if p.returncode != 0:
        raise RuntimeError(f"jdctl dl: {(p.stderr or p.stdout).strip()[-300:]}")
    return {l["uuid"]: l for l in json.loads(p.stdout or "[]")}


def _norm(text):
    return re.sub(r"[^a-z0-9]+", " ", (text or "").lower()).strip()


def is_video(name):
    ext = os.path.splitext(name or "")[1].lstrip(".").lower()
    return ext in CFG["video_extensions"]


def pick_video(links):
    """Aus fertigen Links die Videodatei wählen (größte zuerst); Untertitel/Beiwerk zählen nie."""
    vids = [l for l in links if is_video(l.get("name"))]
    return sorted(vids, key=lambda l: -(l.get("bytesTotal") or 0))[:1]


def manual_match(j, l):
    """Gehört der fertige, nicht von uns übergebene Link `l` zur Folge des Jobs `j`?

    Von Hand (oder über einen anderen Hoster) geladen: gleicher Paketname wie der Job, oder Folgenkennung
    (S01E02 / 1x02) im Datei-/Paketnamen und mindestens die Hälfte der Wörter des Serientitels."""
    if not is_video(l.get("name")):
        return False
    if l.get("package") and l["package"] == j["package"]:
        return True
    if j["season"] == 0:
        return False
    hay = f" {_norm(l.get('name'))} | {_norm(l.get('package'))} "
    code = rf"\b(s0*{j['season']}e0*{j['episode']}|0*{j['season']}x0*{j['episode']})\b"
    words = hay.split()
    title = [w for w in _norm(j["series"]).split() if len(w) >= 3]
    return bool(re.search(code, hay)) and bool(title) and sum(w in words for w in title) >= (len(title) + 1) // 2


def tracked_uuids(db):
    out = set()
    for (raw,) in db.execute("SELECT link_uuids FROM jobs WHERE link_uuids IS NOT NULL"):
        out.update(json.loads(raw or "[]"))
    return out


def check(db, dry_run=False):
    jobs = [job_info(db, r["id"]) for r in db.execute("SELECT id FROM jobs WHERE status = 'queued'")]
    if not jobs:
        return
    try:
        links = jd_links()
    except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as e:
        log(f"Downloadstatus nicht abrufbar: {e}")
        return
    now = int(time.time())
    for j in jobs:
        label = f"{j['series']} {episode_code(j['season'], j['episode'])} [{LANG_LABEL.get(j['lang'], j['lang'])}]"
        present = [links[u] for u in json.loads(j["link_uuids"] or "[]") if u in links]
        finished = pick_video([l for l in present if l["state"] == "finished"])
        adopted = False
        if not finished:
            # eine von Hand geladene Fassung (anderer Hoster/Paket) zählt ebenfalls
            own = tracked_uuids(db)
            found = pick_video([l for l in links.values() if l["state"] == "finished" and l["uuid"] not in own
                                and manual_match(j, dict(l, package=l.get("package")))])
            if found:
                finished, adopted = found, True
        if finished:
            log(f"{label}: fertig" + (" (von Hand geladene Datei übernommen)" if adopted else ""))
            if adopted and present and not dry_run:
                # der noch laufende/wiederholende Link der Folge wird nicht mehr gebraucht
                subprocess.run([CFG["jdctl"], "dl", "rm"] + [str(l["uuid"]) for l in present],
                               capture_output=True, text=True, timeout=120)
            fin = finished[0]
            path = os.path.join(fin["saveTo"], fin["name"]) if fin.get("saveTo") and fin.get("name") else None
            if not dry_run:
                db.execute("UPDATE jobs SET status = 'done', done_at = ?, error = NULL, stuck_since = NULL, file = ?, "
                           "media_file = NULL, move_error = NULL WHERE id = ?", (now, path, j["id"]))
        elif not present:
            # nicht automatisch neu laden: wer Links von Hand entfernt, will sie meist nicht mehr
            if not dry_run:
                fail_job(db, j, "Links nicht mehr in der Downloadliste (`bs-watch retry` lädt neu)", final=True)
        elif all(l.get("failover_exhausted") is True for l in present):
            # jdctl has tried every hoster, even if there was only one. This is
            # definitive: do not occupy the episode slot for another grace period.
            if not dry_run:
                cleanup_failed = False
                if CFG["remove_failed_links"]:
                    try:
                        p = subprocess.run([CFG["jdctl"], "dl", "rm"] + [str(l["uuid"]) for l in present],
                                           capture_output=True, text=True, timeout=120)
                        if p.returncode != 0:
                            log(f"{label}: ausgeschöpfte Hoster konnten nicht entfernt werden; versuche erneut")
                            cleanup_failed = True
                    except (OSError, subprocess.TimeoutExpired) as e:
                        log(f"{label}: ausgeschöpfte Hoster konnten nicht entfernt werden: {e}")
                        cleanup_failed = True
                if cleanup_failed:
                    # Exhaustion confirms disabled links: release the slot at the
                    # configured deadline without removing any other active links.
                    if CFG["max_job_minutes"] > 0 and j["queued_at"] and now - j["queued_at"] > CFG["max_job_minutes"] * 60:
                        fail_job(db, j, f"alle Hoster ausgeschöpft; Bereinigung fehlgeschlagen nach {CFG['max_job_minutes']} min")
                    continue
                fail_job(db, j, "alle Hoster ausgeschöpft")
        elif CFG["max_job_minutes"] and j["queued_at"] and now - j["queued_at"] > CFG["max_job_minutes"] * 60:
            # Failsafe: die Folge belegt den Download-Platz zu lange (Hoster macht immer wieder Probleme):
            # Links entfernen, Fehlversuch buchen, die nächste Folge kommt dran, diese später erneut
            if not dry_run:
                subprocess.run([CFG["jdctl"], "dl", "rm"] + [str(l["uuid"]) for l in present],
                               capture_output=True, text=True, timeout=120)
                fail_job(db, j, f"nicht fertig nach {CFG['max_job_minutes']} min (Hoster hängt)")
        elif any(l["state"] in ("running", "waiting") for l in present):
            if j["stuck_since"] and not dry_run:
                db.execute("UPDATE jobs SET stuck_since = NULL WHERE id = ?", (j["id"],))
        elif not j["stuck_since"]:
            if not dry_run:
                db.execute("UPDATE jobs SET stuck_since = ? WHERE id = ?", (now, j["id"]))
        elif now - j["stuck_since"] >= CFG["failed_grace_minutes"] * 60 and not dry_run:
            if CFG["remove_failed_links"]:
                subprocess.run([CFG["jdctl"], "dl", "rm"] + [str(l["uuid"]) for l in present],
                               capture_output=True, text=True, timeout=120)
            fail_job(db, j, "alle Links fehlgeschlagen")
    db.commit()


_RUN_LOCK = []          # die vom Lauf gehaltene Sperre (nur `run`), damit der Scan sie zwischen Serien freigeben kann


def yield_db_lock():
    """Langer Scan: Sperre zwischen zwei Serien kurz abgeben, damit Weboberfläche, CLI und Prüfen/Übergeben
    nicht Minuten bis Stunden warten (419 Serien = langer Lauf). Jede Serie ist mit sync_series abgeschlossen."""
    if _RUN_LOCK:
        _RUN_LOCK[0].close()
        time.sleep(1.1)                     # Wartende (Abfrage im Sekundentakt) kommen zum Zug
        _RUN_LOCK[0] = db_lock()


def db_lock(wait=None, name="lock"):
    """Sperre gegen gleichzeitige Läufe/Änderungen (Timer, Handaufruf, Weboberfläche).

    wait=None: warten, bis frei; sonst höchstens wait Sekunden. Liefert die offene Sperrdatei oder None.
    name="media": eigene Sperre für das Verschieben in den Medienordner (läuft neben Downloads und Weboberfläche)."""
    lock = open(CFG["db"] + "." + name, "w")
    if wait is None:
        fcntl.flock(lock, fcntl.LOCK_EX)
        return lock
    deadline = time.time() + wait
    while True:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return lock
        except BlockingIOError:
            if time.time() >= deadline:
                lock.close()
                return None
            time.sleep(1)

# ---------------------------------------------------------------- Medienordner / Jellyfin


def media_target(j, ext):
    """Zielpfad in media_dir für einen Job (Felder aus job_info)."""
    title = _safe(j["ep_title"])[:120] if (j["ep_title"] or "").strip() else ""
    fields = {"series": _safe(j["series"]), "handle": j["handle"] or default_handle(j["series"]), "slug": j["slug"],
              "season": j["season"], "episode": j["episode"], "code": f"S{j['season']:02d}E{j['episode']:02d}",
              "title": title, "lang": LANG_TAG.get(j["lang"], j["lang"])}
    name = CFG["media_name"].format(**fields)
    name = re.sub(r"[-_ ]+(?=\.)|[-_ ]+$", "", re.sub(r"-{2,}", "-", name))     # leerer Titel: kein „--“/„-.“
    sub = "/".join(_safe(part) for part in CFG["media_path"].format(**fields).split("/") if part.strip())
    return os.path.join(CFG["media_dir"], sub, _safe(name) + ext)


def move_file(src, dst):
    """Datei verschieben, auch über Dateisystemgrenzen (Kopie unter Hilfsnamen, dann umbenennen)."""
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    try:
        os.replace(src, dst)
    except OSError as e:
        if e.errno != errno.EXDEV:
            raise
        # versteckter Hilfsname: Jellyfin ignoriert Punkt-Dateien, sieht also keine halbe Kopie
        tmp = os.path.join(os.path.dirname(dst), "." + os.path.basename(dst) + ".bs-part")
        try:
            shutil.copyfile(src, tmp)
            os.replace(tmp, dst)
        except BaseException:
            if os.path.exists(tmp):
                os.remove(tmp)
            raise
        os.remove(src)
    remove_empty_dirs(os.path.dirname(src))


def remove_empty_dirs(path):
    """Leeren Paketordner von JDownloader entfernen, dazu leere Elternordner unterhalb des festen Teils von
    download_dir (bei "/output/{series}/{season_dir}" also bis vor /output, nie /output selbst)."""
    dd = CFG["download_dir"] or ""
    stop = os.path.normpath(dd.split("{", 1)[0]) if "{" in dd else None
    while True:
        try:
            os.rmdir(path)
        except OSError:
            return
        path = os.path.dirname(path)
        if not stop or not path.startswith(stop.rstrip("/") + "/"):
            return


def jellyfin_path(path):
    """Pfad aus Sicht von Jellyfin (jellyfin_media_dir, falls Jellyfin media_dir anders eingebunden hat)."""
    root = (CFG["media_dir"] or "").rstrip("/")
    if CFG["jellyfin_media_dir"] and root and (path == root or path.startswith(root + "/")):
        return CFG["jellyfin_media_dir"].rstrip("/") + path[len(root):]
    return path


def jellyfin_request(path, body=None):
    req = urllib.request.Request(CFG["jellyfin_url"].rstrip("/") + path, method="POST" if body is not None else "GET",
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Content-Type": "application/json", "Accept": "application/json",
                                          "Authorization": f'MediaBrowser Token="{CFG["jellyfin_api_key"]}"'})
    with urllib.request.urlopen(req, timeout=30) as r:
        data = r.read()
    return json.loads(data) if data else None


def jellyfin_on():
    return bool(CFG["jellyfin_url"] and CFG["jellyfin_api_key"])


def jellyfin_busy():
    """Grund zum Warten oder None: Bibliotheksscan (Aufgabe RefreshLibrary) läuft, oder die Bibliothek mit
    media_dir wird gerade eingelesen/steht in der Warteschlange. Nicht erreichbar zählt als Grund (sicherer)."""
    try:
        for t in jellyfin_request("/ScheduledTasks?isHidden=false") or []:
            if t.get("Key") == "RefreshLibrary" and t.get("State") not in (None, "Idle"):
                pct = t.get("CurrentProgressPercentage")
                return "Bibliotheksscan läuft" + (f" ({pct:.0f} %)" if isinstance(pct, (int, float)) else "")
        target = jellyfin_path(CFG["media_dir"]).rstrip("/")
        for lib in jellyfin_request("/Library/VirtualFolders") or []:
            locs = [l.rstrip("/") for l in lib.get("Locations") or []]
            if any(target == l or target.startswith(l + "/") or l.startswith(target + "/") for l in locs) \
                    and lib.get("RefreshStatus") in ("Active", "Queued"):
                return f"Bibliothek „{lib.get('Name')}“ wird eingelesen"
    except (urllib.error.URLError, OSError, ValueError) as e:
        return f"Jellyfin nicht erreichbar ({getattr(e, 'reason', e)})"
    return None


def jellyfin_library(path):
    """(Bibliothek, Ordner) aus /Library/VirtualFolders, in dem path liegt, sonst (None, None)."""
    for lib in jellyfin_request("/Library/VirtualFolders") or []:
        for loc in (l.rstrip("/") for l in lib.get("Locations") or []):
            if path.startswith(loc + "/"):
                return lib, loc
    return None, None


def notify_jellyfin(paths):
    """Jellyfin neue Dateien melden, je Bibliothek mit einer Anfrage.

    Kennt Jellyfin den Serienordner schon, genügt POST /Library/Media/Updated (liest nach LibraryMonitorDelay
    nur die betroffenen Ordner neu ein). Einen neuen Serienordner findet Jellyfin so nicht – die Bibliothek selbst
    ist kein Element mit diesem Pfad –, dann wird diese Bibliothek neu eingelesen (wie „Bibliothek scannen“;
    Metadaten nur für neue Einträge); das erfasst auch die übrigen Dateien darin."""
    if not (jellyfin_on() and paths):
        return False
    try:
        groups = {}                      # ItemId (None = keine Bibliothek) → (Bibliothek, Ordner, Pfade)
        for p in (jellyfin_path(p) for p in paths):
            lib, loc = jellyfin_library(p)
            groups.setdefault(lib.get("ItemId") if lib else None, (lib, loc, []))[2].append(p)
        for lib, loc, jpaths in groups.values():
            new_series = []
            if lib and lib.get("ItemId"):
                known = {(i.get("Path") or "").rstrip("/") for i in (jellyfin_request(
                    f"/Items?ParentId={lib['ItemId']}&Recursive=true&IncludeItemTypes=Series&Fields=Path") or {}
                ).get("Items", [])}
                new_series = sorted({loc + "/" + p[len(loc) + 1:].split("/")[0] for p in jpaths
                                     if "/" in p[len(loc) + 1:]} - known)
            if new_series:
                jellyfin_request(f"/Items/{lib['ItemId']}/Refresh?Recursive=true&MetadataRefreshMode=Default"
                                 "&ImageRefreshMode=Default&ReplaceAllMetadata=false&ReplaceAllImages=false", {})
                log(f"Jellyfin: neue Serie {', '.join(os.path.basename(d) for d in new_series)} – "
                    f"Bibliothek „{lib.get('Name')}“ wird eingelesen ({len(jpaths)} Datei(en))")
                continue
            if not lib:
                log(f"Jellyfin: keine Bibliothek enthält {jpaths[0]} – melde trotzdem den Pfad")
            jellyfin_request("/Library/Media/Updated",
                             {"Updates": [{"Path": p, "UpdateType": "Created"} for p in jpaths]})
            log(f"Jellyfin: {len(jpaths)} neue Datei(en) gemeldet")
    except (urllib.error.URLError, OSError, ValueError) as e:
        log(f"Jellyfin nicht benachrichtigt: {getattr(e, 'reason', e)}")
        return False
    return True


SUB_EXTENSIONS = (".srt", ".ass", ".ssa", ".vtt", ".sub")


def repair_wrong_files(db):
    """Alt-Fehler beheben: Jobs, bei denen ein Untertitel (.srt …) statt des Videos als Datei vermerkt wurde.

    Das Video liegt dann noch im Download-Ordner. Es wird – wenn eindeutig – als Datei des Jobs gesetzt und
    beim nächsten Durchgang verschoben; ein schon verschobener Untertitel liegt unter dem Zielnamen der Folge
    und bleibt dort als Beiwerk neben dem Video liegen."""
    rows = db.execute("SELECT j.id FROM jobs j WHERE j.status = 'done' AND j.file IS NOT NULL").fetchall()
    for r in rows:
        j = job_info(db, r["id"])
        if not j or is_video(j["file"]):
            continue
        folder = os.path.dirname(j["file"])
        try:
            names = [n for n in os.listdir(folder) if is_video(n) and os.path.isfile(os.path.join(folder, n))]
        except OSError:
            continue
        if len(names) > 1 and j["season"]:
            code = re.compile(rf"(?<![a-z0-9])(s0*{j['season']}e0*{j['episode']}|0*{j['season']}x0*{j['episode']})(?![0-9])", re.I)
            names = [n for n in names if code.search(n)]
        if len(names) != 1:
            continue
        video = os.path.join(folder, names[0])
        label = f"{j['series']} {episode_code(j['season'], j['episode'])} [{LANG_LABEL.get(j['lang'], j['lang'])}]"
        db.execute("UPDATE jobs SET file = ?, media_file = NULL, move_error = NULL WHERE id = ? AND file = ?",
                   (video, j["id"], j["file"]))
        db.commit()
        log(f"{label}: Untertitel statt Video vermerkt – korrigiert auf {names[0]}")


def move_sidecars(src, dst):
    """Untertitel neben dem Video (gleicher Dateiname vor der Endung) mit dem neuen Namen mitnehmen."""
    sfolder, sstem = os.path.dirname(src), os.path.splitext(os.path.basename(src))[0]
    for n in sorted(os.listdir(sfolder)) if os.path.isdir(sfolder) else []:
        stem, ext = os.path.splitext(n)
        if ext.lower() in SUB_EXTENSIONS and (stem == sstem or stem.startswith(sstem + ".")):
            tail = stem[len(sstem):]            # z. B. ".de"
            try:
                move_file(os.path.join(sfolder, n), os.path.splitext(dst)[0] + tail + ext)
            except OSError as e:
                log(f"Untertitel {n} nicht verschoben: {e}")


def postprocess(db):
    """Fertige Dateien umbenennen und nach media_dir verschieben; Fehler werden beim nächsten Lauf wiederholt.

    Mit Jellyfin nur, wenn Jellyfin gerade nichts einliest und die letzte Meldung mindestens
    jellyfin_settle_seconds zurückliegt; dann alle bis dahin fertigen Dateien auf einmal, mit einer Meldung.
    Was währenddessen fertig wird, bleibt im Download-Ordner bis zum nächsten Durchgang."""
    if not CFG["media_dir"]:
        return
    repair_wrong_files(db)
    rows = db.execute("SELECT j.id FROM jobs j JOIN episodes e ON e.id = j.episode_id "
                      "WHERE j.status = 'done' AND j.file IS NOT NULL AND j.media_file IS NULL "
                      "ORDER BY j.done_at, j.id").fetchall()
    pending = db.execute("SELECT path FROM jellyfin_pending").fetchall() if jellyfin_on() else []
    if not rows and not pending:
        meta_set(db, "media_wait", None)
        return
    if jellyfin_on():
        since = time.time() - float(meta_get(db, "jellyfin_notified", 0))
        if since < CFG["jellyfin_settle_seconds"]:
            wait = f"Pause nach der letzten Meldung an Jellyfin (noch {CFG['jellyfin_settle_seconds'] - since:.0f} s)"
        else:
            wait = jellyfin_busy()
        if wait:
            # nur bei neuem Grund protokollieren (Countdown/Prozent zählen nicht)
            if wait.split(" (")[0] != (meta_get(db, "media_wait") or "").split(" (")[0]:
                log(f"{len(rows)} Datei(en), {len(pending)} ausstehende Meldung(en) warten auf Jellyfin: {wait}")
            meta_set(db, "media_wait", wait)
            return
    meta_set(db, "media_wait", None)
    for r in rows:
        j = job_info(db, r["id"])
        if not j:                        # inzwischen zurückgesetzt/entfernt
            continue
        label = f"{j['series']} {episode_code(j['season'], j['episode'])} [{LANG_LABEL.get(j['lang'], j['lang'])}]"
        try:
            try:
                dst = media_target(j, os.path.splitext(j["file"])[1] or ".mp4")
            except (KeyError, ValueError, IndexError) as e:
                raise OSError(f"media_path/media_name ungültig ({type(e).__name__}: {e})")
            if os.path.exists(j["file"]):
                move_sidecars(j["file"], dst)       # vor dem Video: dessen Ordner wird danach ggf. leer entfernt
                move_file(j["file"], dst)
            elif not os.path.exists(dst):        # schon verschoben, aber nicht vermerkt (Abbruch) → in Ordnung
                raise OSError(f"Datei nicht gefunden: {j['file']}")
        except OSError as e:
            msg = f"Verschieben fehlgeschlagen: {e}"
            if msg != j["move_error"]:
                log(f"{label}: {msg}")
            db.execute("UPDATE jobs SET move_error = ? WHERE id = ?", (msg, j["id"]))
            db.commit()
            continue
        # nur vermerken, wenn der Job noch derselbe ist (Weboberfläche kann ihn währenddessen zurücksetzen)
        db.execute("UPDATE jobs SET media_file = ?, move_error = NULL WHERE id = ? AND file = ?",
                   (dst, j["id"], j["file"]))
        if jellyfin_on():
            db.execute("INSERT OR IGNORE INTO jellyfin_pending (path) VALUES (?)", (dst,))
        db.commit()
        log(f"{label}: → {dst}")
    if jellyfin_on():
        paths = [r["path"] for r in db.execute("SELECT path FROM jellyfin_pending ORDER BY path")]
        if paths:
            if notify_jellyfin(paths):
                db.executemany("DELETE FROM jellyfin_pending WHERE path = ?", [(p,) for p in paths])
                db.commit()
            # Auch nach Fehlschlag Pause einhalten; die Meldung bleibt bis zum Erfolg gespeichert.
            meta_set(db, "jellyfin_notified", int(time.time()))

# ---------------------------------------------------------------- Befehle


def parse_start(text):
    m = re.fullmatch(r"[sS](\d+)(?:[eE](\d+))?", text or "")
    if not m:
        raise argparse.ArgumentTypeError("Format SxxEyy oder Sxx, z. B. S02E05")
    return int(m.group(1)), int(m.group(2) or 0)


def parse_langs(text):
    langs = [l.strip() for l in text.split(",") if l.strip()]
    bad = [l for l in langs if l not in LANG_LABEL]
    if bad or not langs:
        raise argparse.ArgumentTypeError(f"Sprachen: {', '.join(LANG_LABEL)} (kommagetrennt)")
    return langs


def add_series(db, arg, langs=None, specials=False, backlog=False, start=None, handle=None):
    """Serie aufnehmen und alle Staffeln einlesen. Ohne backlog/start gilt alles Vorhandene als bekannt.

    Liefert (Serie, Anzahl Episoden, davon zum Laden vorgemerkt, Anzahl Staffeln)."""
    slug = parse_slug(arg)
    if db.execute("SELECT 1 FROM series WHERE slug = ?", (slug,)).fetchone():
        raise ValueError(f"{slug} wird bereits beobachtet (ändern mit `bs-watch set`)")
    if handle:
        parse_handle(handle)
    page = parse_season_page(fetch(f"/serie/{slug}"), slug)
    st = start or (0, 0)
    sid = db.execute("INSERT INTO series (slug, title, languages, handle, specials, start_season, start_episode, "
                     "added_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                     (slug, page["title"], json.dumps(langs) if langs else None, handle or default_handle(page["title"]),
                      int(specials), st[0], st[1], int(time.time()))).lastrowid
    db.commit()
    s = db.execute("SELECT * FROM series WHERE id = ?", (sid,)).fetchone()
    try:
        n_eps, _ = sync_series(db, s, ignore_all=not (backlog or start))
    except FetchError:
        # halb eingelesen nicht stehen lassen: der nächste Scan würde den Rest sonst als neu laden
        db.rollback()
        db.execute("DELETE FROM series WHERE id = ?", (sid,))
        db.commit()
        raise
    if start:
        db.execute("UPDATE episodes SET ignored = 1 WHERE series_id = ? AND season = 0", (sid,))
        db.commit()
    todo = db.execute("SELECT COUNT(*) FROM episodes WHERE series_id = ? AND ignored = 0", (sid,)).fetchone()[0]
    return s, n_eps, todo, len([n for n in page["seasons"] if n > 0])


def remove_series(db, s):
    db.execute("DELETE FROM series WHERE id = ?", (s["id"],))
    db.commit()


def reset_episode(db, episode_id):
    """Episode neu laden: ihre Links aus der JDownloader-Downloadliste entfernen (Dateien bleiben),
    alle Jobs vergessen und neu einplanen. Liefert den neuen Job oder None (keine gewünschte Sprache)."""
    e = db.execute("SELECT e.*, s.active FROM episodes e JOIN series s ON s.id = e.series_id WHERE e.id = ?",
                   (episode_id,)).fetchone()
    if not e:
        raise ValueError(f"Episode #{episode_id} unbekannt")
    if not e["active"]:
        raise ValueError("Serie ist pausiert (fortsetzen mit `bs-watch set <serie> --active 1`)")
    jobs = db.execute("SELECT * FROM jobs WHERE episode_id = ?", (episode_id,)).fetchall()
    uuids = [u for j in jobs for u in json.loads(j["link_uuids"] or "[]")]
    if uuids:
        try:
            links = jd_links()
            present = [u for u in uuids if u in links]
        except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as err:
            # ein laufender Download bliebe sonst neben dem neuen in JDownloader stehen
            if any(j["status"] == "queued" for j in jobs):
                raise ValueError(f"JDownloader nicht erreichbar, laufender Download nicht entfernt: {err}")
            present = []
        if present:
            p = subprocess.run([CFG["jdctl"], "dl", "rm"] + [str(u) for u in present],
                               capture_output=True, text=True, timeout=120)
            if p.returncode != 0:
                raise ValueError(f"jdctl dl rm: {(p.stderr or p.stdout).strip()[-300:]}")
    db.execute("DELETE FROM jobs WHERE episode_id = ?", (episode_id,))
    db.execute("UPDATE episodes SET ignored = 0 WHERE id = ?", (episode_id,))
    db.commit()
    plan_jobs(db)
    return db.execute("SELECT * FROM jobs WHERE episode_id = ?", (episode_id,)).fetchone()


def cmd_add(db, a):
    s, n_eps, todo, n_seasons = add_series(db, a.series, a.lang, a.specials, a.backlog, a.start, a.handle)
    log(f"{s['title']} hinzugefügt: {n_eps} Episode(n) in {n_seasons} Staffel(n), "
        f"{todo} zum Laden vorgemerkt, Sprachen {', '.join(series_langs(s))}, Kürzel {series_handle(s)}")


def cmd_set(db, a):
    s = get_series(db, a.series)
    if a.lang:
        db.execute("UPDATE series SET languages = ? WHERE id = ?", (json.dumps(a.lang), s["id"]))
    if a.active is not None:
        db.execute("UPDATE series SET active = ? WHERE id = ?", (int(a.active), s["id"]))
    if a.specials is not None:
        db.execute("UPDATE series SET specials = ? WHERE id = ?", (int(a.specials), s["id"]))
    if a.handle:
        db.execute("UPDATE series SET handle = ? WHERE id = ?", (parse_handle(a.handle), s["id"]))
    if a.lang:
        reconcile_pending_jobs(db, db.execute("SELECT * FROM series WHERE id = ?", (s["id"],)).fetchone())
    db.commit()
    log(f"{s['title']}: gespeichert")
    if a.lang or a.specials:
        # neue Sprachen/Specials liest erst ein Abgleich ein (sonst erst beim nächsten vollständigen Scan)
        n_eps, n_langs = sync_series(db, db.execute("SELECT * FROM series WHERE id = ?", (s["id"],)).fetchone())
        log(f"{s['title']}: {n_eps} neue Episode(n), {n_langs} neue Sprachfassung(en)")


def cmd_rm(db, a):
    s = get_series(db, a.series)
    remove_series(db, s)
    log(f"{s['title']}: entfernt (Downloads in JDownloader bleiben unberührt)")


def cmd_list(db, a):
    rows = db.execute(
        "SELECT s.*, (SELECT COUNT(*) FROM episodes e WHERE e.series_id = s.id) AS eps, "
        "(SELECT COUNT(*) FROM jobs j JOIN episodes e ON e.id = j.episode_id WHERE e.series_id = s.id "
        " AND j.status = 'done') AS done, "
        "(SELECT COUNT(*) FROM jobs j JOIN episodes e ON e.id = j.episode_id WHERE e.series_id = s.id "
        " AND j.status IN ('new', 'queued')) AS open, "
        "(SELECT COUNT(*) FROM jobs j JOIN episodes e ON e.id = j.episode_id WHERE e.series_id = s.id "
        " AND j.status = 'failed') AS failed FROM series s ORDER BY s.title").fetchall()
    if a.json:
        print(json.dumps([dict(r) for r in rows], ensure_ascii=False, indent=1))
        return
    for r in rows:
        sync = time.strftime("%d.%m. %H:%M", time.localtime(r["last_full_sync"])) if r["last_full_sync"] else "nie"
        print(f"{'●' if r['active'] else '○'} {r['title']} ({r['slug']}, {series_handle(r)}) – {r['eps']} Ep., "
              f"{r['done']} geladen, "
              f"{r['open']} offen, {r['failed']} fehlgeschlagen; Sprachen {','.join(series_langs(r))}; Abgleich {sync}")


STATUS_ICON = {"new": "·", "queued": "▶", "done": "✔", "failed": "✗", "skipped": "–"}


def cmd_jobs(db, a):
    q = ("SELECT j.*, e.season, e.episode, e.title AS ep_title, s.title AS series FROM jobs j "
         "JOIN episodes e ON e.id = j.episode_id JOIN series s ON s.id = e.series_id WHERE 1=1")
    args = []
    if a.series:
        q += " AND s.slug = ?"
        args.append(parse_slug(a.series))
    if a.state:
        st = a.state.split(",")
        q += f" AND j.status IN ({','.join('?' * len(st))})"
        args += st
    rows = db.execute(q + " ORDER BY s.title, e.season = 0, e.season, e.episode", args).fetchall()
    if a.json:
        print(json.dumps([dict(r) for r in rows], ensure_ascii=False, indent=1))
        return
    for r in rows:
        extra = f" – {r['error']}" if r["error"] and r["status"] != "done" else ""
        print(f"{STATUS_ICON.get(r['status'], '?')} #{r['id']:<5} {r['series']} {episode_code(r['season'], r['episode'])} "
              f"[{LANG_LABEL.get(r['lang'], r['lang'])}] {r['ep_title'] or ''}{extra}")


def cmd_adopt(db, a):
    j = job_info(db, a.id)
    if not j:
        sys.exit(f"#{a.id}: unbekannt")
    try:
        links = jd_links()
    except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as e:
        sys.exit(f"Downloadstatus nicht abrufbar: {e}")
    l = links.get(a.link)
    if not l or l["state"] != "finished":
        sys.exit(f"Link {a.link}: nicht in der Downloadliste oder nicht fertig (`jdctl dl -s finished`)")
    if not is_video(l.get("name")):
        sys.exit(f"Link {a.link}: {l.get('name')} ist keine Videodatei ({', '.join(CFG['video_extensions'])})")
    path = os.path.join(l["saveTo"], l["name"]) if l.get("saveTo") and l.get("name") else None
    db.execute("UPDATE jobs SET status = 'done', done_at = ?, error = NULL, stuck_since = NULL, file = ?, "
               "media_file = NULL, move_error = NULL, link_uuids = ? WHERE id = ?",
               (int(time.time()), path, json.dumps([a.link]), a.id))
    db.commit()
    log(f"#{a.id}: als erledigt mit {l['name']} übernommen")


def cmd_mark(db, a):
    status = {"retry": "new", "skip": "skipped", "done": "done"}[a.action]
    n = 0
    for jid in a.ids:
        j = db.execute("SELECT id FROM jobs WHERE id = ?", (jid,)).fetchone()
        if not j:
            log(f"#{jid}: unbekannt")
            continue
        db.execute("UPDATE jobs SET status = ?, next_try = 0, error = NULL, stuck_since = NULL, "
                   "attempts = CASE WHEN ? = 'new' THEN 0 ELSE attempts END, "
                   "rounds = CASE WHEN ? = 'new' THEN 0 ELSE rounds END, "
                   "done_at = CASE WHEN ? = 'done' THEN ? ELSE done_at END WHERE id = ?",
                   (status, status, status, status, int(time.time()), jid))
        n += 1
    db.commit()
    log(f"{n} Job(s) → {status}")


def parse_code(text):
    """S01E03 → (1, 3), S00E02 (Special) → (0, 2)"""
    m = re.fullmatch(r"[sS](\d+)[eE](\d+)", (text or "").strip())
    if not m:
        raise argparse.ArgumentTypeError("Format SxxEyy (Specials: S00Exx), z. B. S01E03")
    return int(m.group(1)), int(m.group(2))


def cmd_reset(db, a):
    s = get_series(db, a.series)
    for season, episode in a.episodes:
        code = episode_code(season, episode)
        e = db.execute("SELECT id FROM episodes WHERE series_id = ? AND season = ? AND episode = ?",
                       (s["id"], season, episode)).fetchone()
        if not e:
            log(f"{s['title']} {code}: unbekannt")
            continue
        j = reset_episode(db, e["id"])
        log(f"{s['title']} {code}: " + (f"wird neu geladen [{LANG_LABEL.get(j['lang'], j['lang'])}]" if j
                                         else "zurückgesetzt, aber keine gewünschte Sprache verfügbar"))


def cmd_sync(db, a):
    s = get_series(db, a.series)
    n_eps, n_langs = sync_series(db, s)
    log(f"{s['title']}: {n_eps} neue Episode(n), {n_langs} neue Sprachfassung(en); "
        f"{plan_jobs(db)} neue(r) Job(s)")


def cmd_run(db, a):
    if not a.dry_run:
        return run(db, a)
    preview = sqlite3.connect(":memory:")
    preview.row_factory = sqlite3.Row
    try:
        db.backup(preview)
        preview.execute("PRAGMA foreign_keys = ON")
        return run(preview, a)
    finally:
        preview.close()


def run(db, a):
    if not a.no_scan:
        scan(db, full=a.full)
    n = plan_jobs(db)
    if n:
        log(f"{n} neue Episode(n) vorgemerkt")
    if not a.no_check:
        check(db, a.dry_run)
    if not (a.dry_run or a.no_media):
        lock = db_lock(0, "media")          # läuft `bs-watch media` gerade, erledigt das dieses
        if lock:
            try:
                postprocess(db)
            finally:
                lock.close()
    if not a.no_queue:
        queue(db, a.dry_run)


def cmd_media(db, a):
    postprocess(db)


def cmd_config(db, a):
    print(json.dumps(CFG, indent=2, ensure_ascii=False))


def main():
    ap = argparse.ArgumentParser(prog="bs-watch", description="Serien auf Burning Series (bs.to) überwachen und über jd-add laden")
    sp = ap.add_subparsers(dest="cmd", required=True)

    x = sp.add_parser("add", help="Serie beobachten (URL oder Slug)")
    x.add_argument("series")
    x.add_argument("--lang", type=parse_langs, help=f"Sprachen in Reihenfolge, z. B. de,de-sub ({', '.join(LANG_LABEL)})")
    g = x.add_mutually_exclusive_group()
    g.add_argument("--backlog", action="store_true", help="auch alle schon vorhandenen Episoden laden")
    g.add_argument("--from", dest="start", type=parse_start, metavar="SxxEyy",
                   help="vorhandene Episoden ab hier laden (Specials nur mit --backlog)")
    x.add_argument("--specials", action="store_true", help="auch Staffel 0 (Specials) beobachten")
    x.add_argument("--handle", help="Kürzel für Dateinamen (Standard: Anfangsbuchstaben des Titels)")
    x.set_defaults(fn=cmd_add)

    x = sp.add_parser("set", help="Einstellungen einer Serie ändern")
    x.add_argument("series")
    x.add_argument("--lang", type=parse_langs)
    x.add_argument("--active", type=int, choices=(0, 1))
    x.add_argument("--specials", type=int, choices=(0, 1))
    x.add_argument("--handle", help="Kürzel für Dateinamen (gilt für künftig verschobene Dateien)")
    x.set_defaults(fn=cmd_set)

    x = sp.add_parser("rm", help="Serie nicht mehr beobachten (inkl. Episoden/Jobs in der Datenbank)")
    x.add_argument("series")
    x.set_defaults(fn=cmd_rm)

    x = sp.add_parser("list", help="beobachtete Serien")
    x.add_argument("--json", action="store_true")
    x.set_defaults(fn=cmd_list)

    x = sp.add_parser("jobs", help="Download-Jobs anzeigen")
    x.add_argument("series", nargs="?")
    x.add_argument("-s", "--state", help="kommagetrennt: new,queued,done,failed,skipped")
    x.add_argument("--json", action="store_true")
    x.set_defaults(fn=cmd_jobs)

    for act, h in (("retry", "Job erneut versuchen"), ("skip", "Job überspringen"), ("done", "Job als erledigt markieren")):
        x = sp.add_parser(act, help=h)
        x.add_argument("ids", nargs="+", type=int)
        x.set_defaults(fn=cmd_mark, action=act)

    x = sp.add_parser("adopt", help="fertigen JDownloader-Link (UUID aus `jdctl dl -s finished --json`) als Datei dieses Jobs übernehmen")
    x.add_argument("id", type=int)
    x.add_argument("link", type=int)
    x.set_defaults(fn=cmd_adopt)

    x = sp.add_parser("reset", help="Episode(n) neu laden (alte Links aus JDownloader entfernen, neu einplanen)")
    x.add_argument("series")
    x.add_argument("episodes", nargs="+", type=parse_code, metavar="SxxEyy")
    x.set_defaults(fn=cmd_reset)

    x = sp.add_parser("sync", help="alle Staffeln einer Serie sofort neu einlesen")
    x.add_argument("series")
    x.set_defaults(fn=cmd_sync)

    x = sp.add_parser("run", help="scannen, Jobs übergeben, Downloads prüfen (Timer)")
    x.add_argument("-n", "--dry-run", action="store_true", help="nichts an JDownloader übergeben, Job-Status unverändert")
    x.add_argument("--full", action="store_true", help="alle Staffeln aller Serien neu einlesen")
    x.add_argument("--no-scan", action="store_true")
    x.add_argument("--no-queue", action="store_true")
    x.add_argument("--no-check", action="store_true")
    x.add_argument("--no-media", action="store_true", help="fertige Dateien nicht verschieben (macht `bs-watch media`)")
    x.set_defaults(fn=cmd_run)

    sp.add_parser("media", help="fertige Dateien in den Medienordner verschieben, sobald Jellyfin frei ist (Timer)"
                  ).set_defaults(fn=cmd_media)

    sp.add_parser("config", help=f"aktive Konfiguration ausgeben ({CONFIG_PATH})").set_defaults(fn=cmd_config)

    a = ap.parse_args()
    if a.cmd == "config":
        return cmd_config(None, a)
    db = db_open()
    if a.cmd == "media":
        # eigene Sperre: Verschieben läuft unabhängig von Downloads und Weboberfläche; schon aktiv → nichts tun
        lock = db_lock(0, "media")
        if not lock:
            return
    else:
        # Timer, Handaufruf und Weboberfläche nicht gleichzeitig; ein Lauf wartet höchstens 5 Minuten
        lock = db_lock(300 if a.cmd == "run" else None)
        if not lock:
            sys.exit("bs-watch läuft bereits")
        if a.cmd == "run":
            _RUN_LOCK[:] = [lock]
    try:
        a.fn(db, a)
    except (FetchError, ValueError) as e:
        sys.exit(str(e))


if __name__ == "__main__":
    main()
