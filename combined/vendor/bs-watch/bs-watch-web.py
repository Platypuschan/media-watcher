#!/usr/bin/env python3
"""bs-watch-web – Weboberfläche für bs-watch (nur Python-Standardbibliothek).

  /                    Status: „Alles aktuell“ oder die noch nicht geladenen Episoden
  /add                 Serie mit allen vorhandenen Episoden (Backlog) aufnehmen
  /series/<slug>       Episoden einer Serie mit Status, „Neu laden“ je Episode, „Serie entfernen“
  /jd/                 Durchreiche zur Web-Oberfläche (noVNC) des JDownloader-Containers, inkl. WebSockets –
                       dessen Port muss nicht veröffentlicht werden

Lesen geht direkt auf die Datenbank. Änderungen (hinzufügen, neu laden, abgleichen, entfernen) laufen
nacheinander in einem Hintergrund-Thread unter derselben Sperre wie `bs-watch run`; die Übergabe an
JDownloader macht weiterhin `bs-watch run` (im Container jede Minute), immer eine Folge nach der anderen.

Umgebung: BS_WEB_HOST (0.0.0.0), BS_WEB_PORT (8080), BS_WEB_USER/BS_WEB_PASSWORD (beide gesetzt = HTTP-Basic-Auth),
BS_JD_WEB (Ziel der Durchreiche, Standard http://jdownloader:5800; https:// ohne Zertifikatsprüfung; leer = aus).
"""
import argparse
import base64
import collections
import hmac
import html
import importlib.machinery
import importlib.util
import itertools
import json
import os
import re
import socket
import sqlite3
import ssl
import subprocess
import sys
import threading
import time
import traceback
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


def _load_bw():
    here = os.path.dirname(os.path.realpath(__file__))
    for name in ("bs-watch.py", "bs-watch"):
        path = os.path.join(here, name)
        if os.path.exists(path):
            loader = importlib.machinery.SourceFileLoader("bs_watch", path)
            spec = importlib.util.spec_from_loader("bs_watch", loader)
            mod = importlib.util.module_from_spec(spec)
            loader.exec_module(mod)
            return mod
    sys.exit(f"bs-watch nicht gefunden (erwartet neben {here})")


bw = _load_bw()
esc = html.escape
JD_WEB = os.environ.get("BS_JD_WEB", "http://jdownloader:5800").strip()
JD_PREFIX = "/jd"
# Live-Aktualisierung (Server-Sent Events): so oft wird eine geöffnete Seite neu berechnet und bei Änderung gesendet
LIVE_INTERVAL = max(1.0, float(os.environ.get("BS_WEB_LIVE_INTERVAL") or 3))

# ---------------------------------------------------------------- Hintergrund-Aktionen


class Worker(threading.Thread):
    """Führt Änderungen nacheinander aus, jeweils unter der Datenbanksperre von bs-watch."""

    def __init__(self):
        super().__init__(daemon=True, name="bs-web-worker")
        self.cv = threading.Condition()
        self.todo = collections.deque()
        self.recent = collections.deque(maxlen=15)   # erledigte Aktionen (neueste zuerst)
        self.current = None
        self.ids = itertools.count(1)

    def submit(self, kind, label, **args):
        act = {"id": next(self.ids), "kind": kind, "label": label, "args": args, "state": "wartet",
               "msg": "", "ts": time.time()}
        with self.cv:
            self.todo.append(act)
            self.cv.notify()
        return act

    def pending(self):
        with self.cv:
            return ([self.current] if self.current else []) + list(self.todo)

    def run(self):
        while True:
            with self.cv:
                while not self.todo:
                    self.cv.wait()
                act = self.current = self.todo.popleft()
            act["state"] = "läuft"
            try:
                act["msg"] = self.execute(act)
                act["state"] = "ok"
            except (bw.FetchError, ValueError) as e:
                act["state"], act["msg"] = "fehler", str(e)
            except Exception as e:            # Oberfläche soll weiterlaufen
                traceback.print_exc()
                act["state"], act["msg"] = "fehler", f"{type(e).__name__}: {e}"
            act["ts"] = time.time()
            print(f"[web] {act['label']}: {act['state']} {act['msg']}", flush=True)
            with self.cv:
                self.current = None
                self.recent.appendleft(act)

    def execute(self, act):
        a = act["args"]
        lock = bw.db_lock()
        db = bw.db_open()
        try:
            if act["kind"] == "add":
                s, n_eps, todo, n_seasons = bw.add_series(db, a["url"], a["langs"], a["specials"], backlog=True,
                                                          handle=a.get("handle"))
                bw.plan_jobs(db)
                act["slug"] = s["slug"]
                return (f"{s['title']}: {n_eps} Episode(n) in {n_seasons} Staffel(n), "
                        f"{todo} zum Laden vorgemerkt, Kürzel {bw.series_handle(s)}")
            if act["kind"] == "reset":
                j = bw.reset_episode(db, a["episode_id"])
                return f"wird neu geladen [{bw.LANG_LABEL.get(j['lang'], j['lang'])}]" if j else \
                    "zurückgesetzt, aber keine gewünschte Sprache verfügbar"
            s = db.execute("SELECT * FROM series WHERE slug = ?", (a["slug"],)).fetchone()
            if not s:
                raise ValueError(f"{a['slug']} wird nicht beobachtet")
            if act["kind"] == "sync":
                n_eps, n_langs = bw.sync_series(db, s)
                return f"{n_eps} neue Episode(n), {n_langs} neue Sprachfassung(en), {bw.plan_jobs(db)} neue(r) Job(s)"
            if act["kind"] == "handle":
                db.execute("UPDATE series SET handle = ? WHERE id = ?", (bw.parse_handle(a["handle"]), s["id"]))
                db.commit()
                return f"Kürzel jetzt {a['handle']} (gilt für künftig verschobene Dateien)"
            if act["kind"] == "remove":
                bw.remove_series(db, s)
                return "entfernt (Downloads in JDownloader bleiben unberührt)"
            raise ValueError(f"unbekannte Aktion {act['kind']}")
        finally:
            db.close()
            lock.close()


WORKER = Worker()

# ---------------------------------------------------------------- Daten


def db_read():
    db = sqlite3.connect(f"file:{bw.CFG['db']}?mode=ro", uri=True, timeout=15)
    db.row_factory = sqlite3.Row
    return db


def series_overview(db):
    return db.execute(
        "SELECT s.*, "
        "(SELECT COUNT(*) FROM episodes e WHERE e.series_id = s.id) AS eps, "
        "(SELECT COUNT(DISTINCT e.id) FROM episodes e JOIN jobs j ON j.episode_id = e.id "
        " WHERE e.series_id = s.id AND j.status = 'done') AS done, "
        "(SELECT COUNT(*) FROM jobs j JOIN episodes e ON e.id = j.episode_id WHERE e.series_id = s.id "
        " AND j.status IN ('new', 'queued', 'failed')) AS open "
        "FROM series s ORDER BY s.title COLLATE NOCASE").fetchall()


def open_jobs(db):
    """Nicht geladene Jobs in der Reihenfolge, in der `bs-watch run` sie übergibt."""
    return db.execute(
        "SELECT j.*, e.season, e.episode, e.title AS ep_title, s.title AS series, s.slug, s.active "
        "FROM jobs j JOIN episodes e ON e.id = j.episode_id JOIN series s ON s.id = e.series_id "
        "WHERE j.status IN ('new', 'queued', 'failed') "
        "ORDER BY j.status = 'failed', j.status != 'queued', s.active = 0, j.next_try > ?, "
        "s.id, e.season = 0, e.season, e.episode", (int(time.time()),)).fetchall()


STATUS_RANK = {"queued": 0, "new": 1, "failed": 2, "done": 3, "skipped": 4}


def episode_rows(db, s):
    prefs = bw.series_langs(s)
    eps = db.execute("SELECT * FROM episodes WHERE series_id = ? ORDER BY season = 0, season, episode",
                     (s["id"],)).fetchall()
    langs, jobs = collections.defaultdict(list), collections.defaultdict(list)
    for r in db.execute("SELECT l.* FROM episode_langs l JOIN episodes e ON e.id = l.episode_id "
                        "WHERE e.series_id = ?", (s["id"],)):
        langs[r["episode_id"]].append(r["lang"])
    for r in db.execute("SELECT j.* FROM jobs j JOIN episodes e ON e.id = j.episode_id WHERE e.series_id = ?",
                        (s["id"],)):
        jobs[r["episode_id"]].append(r)
    out = []
    for e in eps:
        js = sorted(jobs[e["id"]], key=lambda j: STATUS_RANK.get(j["status"], 9))
        have = [l for l in bw.LANG_LABEL if l in langs[e["id"]]]
        out.append({"ep": e, "job": js[0] if js else None, "langs": have,
                    "wanted": any(l in prefs for l in have)})
    return out


def jd_progress(jobs):
    """{job_id: (Anteil 0..1, Geschwindigkeit, Zustand)} für übergebene Jobs; None = JDownloader nicht erreichbar."""
    queued = [j for j in jobs if j["status"] == "queued"]
    if not queued:
        return {}
    try:
        links = bw.jd_links(timeout=10)
    except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired):
        return None
    out = {}
    for j in queued:
        ls = [links[u] for u in json.loads(j["link_uuids"] or "[]") if u in links]
        if not ls:
            continue
        best = max(ls, key=lambda l: ({"finished": 3, "running": 2, "waiting": 1}.get(l.get("state"), 0),
                                      l.get("bytesLoaded") or 0))
        total = best.get("bytesTotal") or 0
        out[j["id"]] = ((best.get("bytesLoaded") or 0) / total if total > 0 else None, best.get("speed"),
                        best.get("state"), best.get("host", ""))
    return out

# ---------------------------------------------------------------- Darstellung


CSS = """
:root{--bg:#f6f7f9;--panel:#fff;--side:#eef0f4;--text:#1d2129;--muted:#5f6673;--line:#dde1e7;--accent:#2f6fde;
--ok:#1e8e4f;--okbg:#e3f5ea;--warn:#a46200;--warnbg:#fdf1dc;--bad:#c4372f;--badbg:#fbe5e3;--info:#2f6fde;--infobg:#e4edfc;
--mute-bg:#eceef1}
@media (prefers-color-scheme:dark){:root{--bg:#15171b;--panel:#1d2025;--side:#191b20;--text:#e6e8eb;--muted:#9aa1ad;
--line:#2d3139;--accent:#6b9cf0;--ok:#5cc98a;--okbg:#17321f;--warn:#e7a948;--warnbg:#382a12;--bad:#f07b72;--badbg:#3d1d1b;
--info:#7ea8f2;--infobg:#1b2a45;--mute-bg:#2a2d33}}
*{box-sizing:border-box}
body{margin:0;font:15px/1.45 system-ui,-apple-system,"Segoe UI",sans-serif;background:var(--bg);color:var(--text)}
a{color:var(--accent);text-decoration:none}a:hover{text-decoration:underline}
.wrap{display:flex;min-height:100vh}
nav{width:270px;flex:none;background:var(--side);border-right:1px solid var(--line);padding:16px 12px;position:sticky;
top:0;height:100vh;overflow-y:auto}
nav .brand{font-weight:700;font-size:17px;padding:4px 8px 12px;display:block;color:var(--text)}
nav .addbtn{display:block;text-align:center;margin:0 4px 14px}
nav h3{font-size:12px;text-transform:uppercase;letter-spacing:.06em;color:var(--muted);margin:10px 8px 6px}
nav ul{list-style:none;margin:0;padding:0}
nav li a{display:flex;justify-content:space-between;gap:8px;padding:6px 8px;border-radius:6px;color:var(--text)}
nav li a:hover{background:var(--mute-bg);text-decoration:none}
nav li a.cur{background:var(--panel);box-shadow:0 0 0 1px var(--line);font-weight:600}
nav .cnt{color:var(--muted);font-size:12px;white-space:nowrap;align-self:center}
nav .cnt.open{color:var(--warn)}
nav ul.links{margin:0 0 6px}
nav .pend{color:var(--muted);font-style:italic;padding:6px 8px}
main{flex:1;min-width:0;padding:24px 28px;max-width:1100px}
h1{font-size:22px;margin:0 0 4px}h2{font-size:17px;margin:26px 0 10px}
.sub{color:var(--muted);margin:0 0 18px}
.card{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:16px 18px;margin:0 0 16px}
.uptodate{display:flex;align-items:center;gap:14px;font-size:18px;font-weight:600;color:var(--ok)}
.uptodate .big{font-size:30px}
table{width:100%;border-collapse:collapse;background:var(--panel);border:1px solid var(--line);border-radius:10px;
overflow:hidden}
th,td{text-align:left;padding:7px 10px;border-bottom:1px solid var(--line);vertical-align:middle}
th{font-size:12px;text-transform:uppercase;letter-spacing:.04em;color:var(--muted);background:var(--side)}
tr:last-child td{border-bottom:none}
td.code{white-space:nowrap;font-variant-numeric:tabular-nums;font-weight:600}
td.act{text-align:right;white-space:nowrap;width:1%}
.muted{color:var(--muted)}.small{font-size:12px}.err{color:var(--bad)}
form.handle input{width:150px;font:inherit;font-size:13px;padding:4px 8px;border-radius:7px;border:1px solid var(--line);
background:var(--bg);color:var(--text)}
.badge{display:inline-block;padding:2px 8px;border-radius:99px;font-size:12px;font-weight:600;white-space:nowrap}
.b-done{background:var(--okbg);color:var(--ok)}.b-queued{background:var(--infobg);color:var(--info)}
.b-new{background:var(--warnbg);color:var(--warn)}.b-failed{background:var(--badbg);color:var(--bad)}
.b-none,.b-ignored,.b-skipped{background:var(--mute-bg);color:var(--muted)}
.bar{height:6px;background:var(--mute-bg);border-radius:3px;overflow:hidden;margin-top:4px;min-width:120px}
.bar>i{display:block;height:100%;background:var(--info)}
button,.btn{font:inherit;font-size:13px;padding:5px 12px;border-radius:7px;border:1px solid var(--line);
background:var(--panel);color:var(--text);cursor:pointer;display:inline-block}
button:hover,.btn:hover{border-color:var(--accent);text-decoration:none}
.primary{background:var(--accent);border-color:var(--accent);color:#fff;font-weight:600}
.primary:hover{filter:brightness(1.08)}
.danger{color:var(--bad)}.danger:hover{border-color:var(--bad)}
form.inline{display:inline;margin:0}
.toolbar{display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin:0 0 16px}
.stats{display:flex;gap:10px;flex-wrap:wrap;margin:0 0 16px}
.stat{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:10px 14px;min-width:110px}
.stat b{display:block;font-size:20px}.stat span{color:var(--muted);font-size:12px}
.msg{padding:8px 12px;border-radius:8px;margin:0 0 8px;font-size:14px}
.msg.ok{background:var(--okbg);color:var(--ok)}.msg.fehler{background:var(--badbg);color:var(--bad)}
.msg.wartet,.msg.läuft{background:var(--infobg);color:var(--info)}
label{display:block;font-weight:600;margin:14px 0 6px}
input[type=text]{width:100%;font:inherit;padding:8px 10px;border-radius:7px;border:1px solid var(--line);
background:var(--bg);color:var(--text)}
.checks label{display:inline-flex;gap:6px;align-items:center;font-weight:400;margin:0 16px 0 0}
.hint{color:var(--muted);font-size:13px;margin-top:4px}
@media (max-width:760px){.wrap{display:block}nav{width:auto;height:auto;position:static;border-right:none;
border-bottom:1px solid var(--line)}main{padding:16px}.hide-s{display:none}}
"""


LIVE_JS = """(function(){
if(!window.EventSource)return;
var es=new EventSource("/events?path="+encodeURIComponent(location.pathname));
es.onmessage=function(ev){
var d=JSON.parse(ev.data);
if(d.gone){es.close();location.href="/";return;}
var a=document.activeElement;
if(a&&a.matches&&a.matches("input,textarea,select"))return;
document.querySelector("nav").innerHTML=d.nav;
document.querySelector("main").innerHTML=d.main;
};
})();"""


def page(title, body, current=None, refresh=None, live=False):
    """refresh: Sekunden für das Neuladen ohne JavaScript; live: Seite über /events aktuell halten."""
    db = db_read()
    try:
        series = series_overview(db)
    finally:
        db.close()
    items = []
    for s in series:
        cnt = f"{s['done']}/{s['eps']}" if not s["open"] else f"{s['open']} offen"
        items.append(f'<li><a href="/series/{esc(s["slug"])}"{" class=cur" if s["slug"] == current else ""}>'
                     f'<span>{esc(s["title"])}{"" if s["active"] else " ⏸"}</span>'
                     f'<span class="cnt{" open" if s["open"] else ""}">{cnt}</span></a></li>')
    for act in WORKER.pending():
        if act["kind"] == "add":
            items.append(f'<li class="pend">{esc(act["label"])} …</li>')
    jd = (f'<ul class="links"><li><a href="{JD_PREFIX}/" target="_blank" rel="noopener">'
          f'<span>JDownloader-Oberfläche</span><span class="cnt">↗</span></a></li></ul>' if JD_WEB else "")
    nav = (f'<nav><a class="brand" href="/">bs-watch</a>'
           f'<a class="btn primary addbtn" href="/add">+ Serie hinzufügen</a>{jd}'
           f'<h3>Beobachtete Serien</h3><ul>{"".join(items) or "<li class=pend>noch keine</li>"}</ul></nav>')
    meta = f'<meta http-equiv="refresh" content="{refresh}">' if refresh else ""
    if live and meta:
        meta = f"<noscript>{meta}</noscript>"
    return (f'<!doctype html><html lang="de"><head><meta charset="utf-8">'
            f'<meta name="viewport" content="width=device-width,initial-scale=1">{meta}'
            f'<title>{esc(title)} – bs-watch</title><style>{CSS}</style></head>'
            f'<body><div class="wrap">{nav}<main>{body}</main></div>'
            f'{"<script>" + LIVE_JS + "</script>" if live else ""}</body></html>')


def badge(cls, text):
    return f'<span class="badge b-{cls}">{esc(text)}</span>'


def fmt_time(ts):
    if not ts:
        return "–"
    return time.strftime("%d.%m. %H:%M" if time.time() - ts > 86400 else "%H:%M", time.localtime(ts))


def fmt_size(n):
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.0f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


def job_badge(j, now=None):
    now = now or time.time()
    if j["status"] == "queued":
        return badge("queued", "lädt")
    if j["status"] == "new":
        return badge("new", f"Neuversuch {fmt_time(j['next_try'])}" if j["next_try"] > now else "wartet")
    return badge(j["status"], {"done": "geladen", "failed": "fehlgeschlagen", "skipped": "übersprungen"}
                 .get(j["status"], j["status"]))


def reset_form(episode_id, label="Neu laden", confirm=None):
    onsubmit = f' onsubmit="return confirm({esc(json.dumps(confirm))})"' if confirm else ""
    return (f'<form class="inline" method="post" action="/episode/{episode_id}/reset"{onsubmit}>'
            f'<button type="submit">{esc(label)}</button></form>')


def queued_confirm(j, e=None):
    e = e or j
    if j["status"] != "queued":
        return None
    return f"{bw.episode_code(e['season'], e['episode'])} neu laden? Der laufende Download wird aus JDownloader entfernt."


def actions_block(kinds=None, slug=None):
    """Hinweise zu laufenden und kürzlich erledigten Aktionen."""
    rows = WORKER.pending() + [a for a in list(WORKER.recent) if time.time() - a["ts"] < 600]
    out = []
    for a in rows:
        if kinds and a["kind"] not in kinds:
            continue
        if slug and a["args"].get("slug") != slug and a.get("slug") != slug:
            continue
        state = {"wartet": "wartet …", "läuft": "läuft …"}.get(a["state"], "")
        out.append(f'<div class="msg {esc(a["state"])}"><b>{esc(a["label"])}</b>'
                   f'{": " + esc(a["msg"]) if a["msg"] else ""} {esc(state)}</div>')
    return "".join(out)


def view_status():
    db = db_read()
    try:
        jobs = open_jobs(db)
        unplanned = db.execute("SELECT COUNT(*) FROM episodes e JOIN series s ON s.id = e.series_id "
                               "WHERE s.active = 1 AND e.ignored = 0 AND NOT EXISTS "
                               "(SELECT 1 FROM jobs j WHERE j.episode_id = e.id)").fetchone()[0]
        n_series = db.execute("SELECT COUNT(*) FROM series").fetchone()[0]
        last_sync = db.execute("SELECT MAX(last_full_sync) FROM series").fetchone()[0]
        done_total = db.execute("SELECT COUNT(*) FROM jobs WHERE status = 'done'").fetchone()[0]
        media_pending = db.execute("SELECT COUNT(*) FROM jobs WHERE status = 'done' AND file IS NOT NULL "
                                   "AND media_file IS NULL AND move_error IS NULL").fetchone()[0]
        media_wait = bw.meta_get(db, "media_wait") if bw.CFG["media_dir"] else None
        move_errors = db.execute(
            "SELECT j.*, e.season, e.episode, s.title AS series, s.slug FROM jobs j "
            "JOIN episodes e ON e.id = j.episode_id JOIN series s ON s.id = e.series_id "
            "WHERE j.status = 'done' AND j.move_error IS NOT NULL ORDER BY s.title, e.season = 0, e.season, e.episode"
        ).fetchall()
    finally:
        db.close()
    prog = jd_progress(jobs)
    now = time.time()
    body = ['<h1>Status</h1>',
            f'<p class="sub">{n_series} Serie(n) beobachtet · letzter vollständiger Abgleich {fmt_time(last_sync)}</p>',
            actions_block()]
    queued = [j for j in jobs if j["status"] == "queued"]
    waiting = [j for j in jobs if j["status"] == "new"]
    failed = [j for j in jobs if j["status"] == "failed"]
    if not jobs:
        body.append('<div class="card uptodate"><span class="big">✔</span><span>Alles aktuell – '
                    'keine offenen Episoden</span></div>')
        if not n_series:
            body.append('<p>Noch keine Serie beobachtet. <a href="/add">Serie hinzufügen</a></p>')
        if unplanned:
            body.append(f'<p class="muted">{unplanned} Episode(n) ohne gewünschte Sprachfassung '
                        f'(werden geladen, sobald sie erscheint).</p>')
    else:
        body.append('<div class="stats">'
                    f'<div class="stat"><b>{len(queued)}</b><span>lädt gerade</span></div>'
                    f'<div class="stat"><b>{len(waiting)}</b><span>in der Warteschlange</span></div>'
                    f'<div class="stat"><b>{len(failed)}</b><span>fehlgeschlagen</span></div>'
                    f'<div class="stat"><b>{done_total}</b><span>geladen insgesamt</span></div></div>')
        if prog is None:
            body.append('<div class="msg fehler">JDownloader ist gerade nicht erreichbar – Fortschritt unbekannt.</div>')
        body.append('<h2>Noch nicht geladen</h2><table><tr><th>Serie</th><th>Folge</th>'
                    '<th class="hide-s">Titel</th><th>Status</th><th></th></tr>')
        limit = 300
        for j in jobs[:limit]:
            detail = ""
            if j["status"] == "queued" and prog:
                p = prog.get(j["id"])
                if p:
                    frac, speed, state, host = p
                    pct = f"{frac * 100:.0f} %" if frac is not None else ""
                    detail = (f'<div class="small muted">{esc(host)} {pct}'
                              f'{" · " + fmt_size(speed) + "/s" if state == "running" and speed else ""}</div>'
                              + (f'<div class="bar"><i style="width:{frac * 100:.1f}%"></i></div>'
                                 if frac is not None else ""))
            elif j["status"] in ("failed", "new") and j["error"]:
                detail = f'<div class="small muted">{esc(j["error"])}</div>'
            paused = "" if j["active"] else ' <span class="small muted">(pausiert)</span>'
            btn = "" if j["status"] == "new" else reset_form(j["episode_id"], confirm=queued_confirm(j))
            body.append(f'<tr><td><a href="/series/{esc(j["slug"])}">{esc(j["series"])}</a>{paused}</td>'
                        f'<td class="code">{bw.episode_code(j["season"], j["episode"])} '
                        f'<span class="small muted">{bw.LANG_LABEL.get(j["lang"], j["lang"])}</span></td>'
                        f'<td class="hide-s">{esc(j["ep_title"] or "")}</td>'
                        f'<td>{job_badge(j, now)}{detail}</td>'
                        f'<td class="act">{btn}</td></tr>')
        body.append("</table>")
        if len(jobs) > limit:
            body.append(f'<p class="muted">… und {len(jobs) - limit} weitere Episode(n) in der Warteschlange.</p>')
    if media_pending and bw.CFG["media_dir"]:
        body.append(f'<div class="msg wartet">{media_pending} fertige Folge(n) warten auf den Medienordner'
                    f'{": " + esc(media_wait) if media_wait else ""}</div>')
    if move_errors:
        body.append('<h2>Verschieben in den Medienordner fehlgeschlagen</h2><p class="sub">Wird bei jedem Lauf '
                    '(jede Minute) erneut versucht.</p><table><tr><th>Serie</th><th>Folge</th><th>Fehler</th></tr>')
        for j in move_errors:
            body.append(f'<tr><td><a href="/series/{esc(j["slug"])}">{esc(j["series"])}</a></td>'
                        f'<td class="code">{bw.episode_code(j["season"], j["episode"])}</td>'
                        f'<td class="small">{esc(j["move_error"])}</td></tr>')
        body.append("</table>")
    busy = bool(queued) or bool(WORKER.pending())
    return page("Status", "".join(body), refresh=15 if busy else 60, live=True)


def view_add(error="", url="", langs=None, specials=False, handle=""):
    langs = langs or bw.CFG["languages"]
    order = list(dict.fromkeys(list(bw.CFG["languages"]) + list(bw.LANG_LABEL)))
    checks = "".join(f'<label><input type="checkbox" name="lang" value="{l}"{" checked" if l in langs else ""}>'
                     f'{bw.LANG_LABEL[l]}</label>' for l in order if l in bw.LANG_LABEL)
    body = (f'<h1>Serie hinzufügen</h1><p class="sub">Die Serie wird mit allen vorhandenen Episoden '
            f'(Backlog) aufgenommen. Die Episoden gehen danach nacheinander an JDownloader – immer erst die nächste, '
            f'wenn die vorige fertig ist. bs.to schützt jeden Hoster-Link mit einem reCAPTCHA: JDownloader braucht '
            f'dafür einen Captcha-Löser (MyJDownloader verbunden oder ein Captcha-Dienst, eingetragen in der '
            f'<a href="{JD_PREFIX}/">JDownloader-Oberfläche</a>).</p>'
            + (f'<div class="msg fehler">{esc(error)}</div>' if error else "") +
            f'<form class="card" method="post" action="/add">'
            f'<label for="url">Adresse oder Slug der Serie</label>'
            f'<input type="text" id="url" name="url" value="{esc(url)}" required autofocus '
            f'placeholder="https://bs.to/serie/…">'
            f'<div class="hint">z. B. https://bs.to/serie/The-Walking-Dead (jeder Spiegel) oder The-Walking-Dead; '
            f'Groß-/Kleinschreibung zählt</div>'
            f'<label for="handle">Kürzel für Dateinamen (optional)</label>'
            f'<input type="text" id="handle" name="handle" value="{esc(handle)}" maxlength="40" '
            f'pattern="[A-Za-z0-9][A-Za-z0-9._-]*" placeholder="Standard: Anfangsbuchstaben des Titels">'
            f'<div class="hint">z. B. „The Exiled Heavy Knight knows how to game the System“ → TEHKkhtgtS; '
            f'Dateien heißen dann TEHKkhtgtS-S01E12-&lt;Titel&gt;.GerDub.mp4</div>'
            f'<label>Sprachen (in dieser Reihenfolge bevorzugt)</label><div class="checks">{checks}</div>'
            f'<div class="hint">Je Episode wird die erste verfügbare dieser Sprachen geladen.</div>'
            f'<label><input type="checkbox" name="specials" value="1"{" checked" if specials else ""}> '
            f'Specials (Staffel 0) mitladen</label>'
            f'<p style="margin-top:18px"><button class="primary" type="submit">Hinzufügen und alles laden</button></p>'
            f'</form>')
    return page("Serie hinzufügen", body)


def view_series(slug):
    db = db_read()
    try:
        s = db.execute("SELECT * FROM series WHERE slug = ?", (slug,)).fetchone()
        if not s:
            return None
        rows = episode_rows(db, s)
    finally:
        db.close()
    prefs = bw.series_langs(s)
    pending_reset = {a["args"].get("episode_id") for a in WORKER.pending() if a["kind"] == "reset"}
    done = sum(1 for r in rows if r["job"] and r["job"]["status"] == "done")
    open_ = sum(1 for r in rows if r["job"] and r["job"]["status"] in ("new", "queued", "failed"))
    nolang = sum(1 for r in rows if not r["job"] and not r["ep"]["ignored"] and not r["wanted"])
    url = bw.site_url(f'/serie/{s["slug"]}')
    body = [f'<h1>{esc(s["title"])}</h1>',
            f'<p class="sub"><a href="{esc(url)}" target="_blank" rel="noopener noreferrer">{esc(url)}</a> · '
            f'Sprachen {", ".join(bw.LANG_LABEL.get(l, l) for l in prefs)}'
            f'{" · mit Specials" if s["specials"] else ""}{"" if s["active"] else " · pausiert"} · '
            f'Abgleich {fmt_time(s["last_full_sync"])}</p>',
            actions_block(slug=slug),
            '<div class="toolbar">'
            f'<form class="inline handle" method="post" action="/series/{esc(slug)}/handle">'
            f'<span class="muted small">Kürzel</span> '
            f'<input type="text" name="handle" value="{esc(bw.series_handle(s))}" maxlength="40" required '
            f'pattern="[A-Za-z0-9][A-Za-z0-9._-]*" title="Buchstaben, Ziffern, . _ -"> '
            f'<button type="submit">Speichern</button></form>'
            f'<form class="inline" method="post" action="/series/{esc(slug)}/sync">'
            f'<button type="submit">Jetzt abgleichen</button></form>'
            f'<form class="inline" method="post" action="/series/{esc(slug)}/remove" onsubmit="return confirm('
            f'{esc(json.dumps(s["title"] + " nicht mehr beobachten? Episoden-Status geht verloren, Dateien und "
                              "JDownloader bleiben unberührt."))})">'
            f'<button class="danger" type="submit">Serie entfernen</button></form></div>',
            '<div class="stats">'
            f'<div class="stat"><b>{len(rows)}</b><span>Episoden</span></div>'
            f'<div class="stat"><b>{done}</b><span>geladen</span></div>'
            f'<div class="stat"><b>{open_}</b><span>offen</span></div>'
            + (f'<div class="stat"><b>{nolang}</b><span>ohne gewünschte Sprache</span></div>' if nolang else "")
            + '</div>']
    if not rows:
        body.append('<p class="muted">Noch keine Episoden eingelesen.</p>')
    season = None
    for r in rows:
        e, j = r["ep"], r["job"]
        if e["season"] != season:
            if season is not None:
                body.append("</table>")
            season = e["season"]
            body.append(f'<h2>{"Specials" if season == 0 else f"Staffel {season}"}</h2><table><tr><th>Folge</th>'
                        f'<th>Titel</th><th class="hide-s">Sprachen</th><th>Status</th><th></th></tr>')
        if e["id"] in pending_reset:
            st, btn = badge("queued", "wird zurückgesetzt …"), ""
        elif j:
            st = job_badge(j)
            if j["status"] in ("failed", "new") and j["error"]:
                st += f'<div class="small muted">{esc(j["error"])}</div>'
            if j["status"] == "done" and j["media_file"]:
                name = os.path.basename(j["media_file"])
                st += f'<div class="small muted" title="{esc(j["media_file"])}">{esc(name)}</div>'
            elif j["status"] == "done" and j["move_error"]:
                st += f'<div class="small err">{esc(j["move_error"])}</div>'
            elif j["status"] == "done" and j["file"] and bw.CFG["media_dir"]:
                st += '<div class="small muted">wartet auf den Medienordner</div>'
            btn = reset_form(e["id"], confirm=queued_confirm(j, e))
        elif e["ignored"]:
            st, btn = badge("ignored", "nicht vorgemerkt"), reset_form(e["id"], "Laden")
        elif not r["wanted"]:
            st, btn = badge("none", "keine gewünschte Sprache"), ""
        else:
            st, btn = badge("new", "wird eingeplant"), ""
        langs = " ".join(f'<span class="small{"" if l in prefs else " muted"}">{bw.LANG_LABEL[l]}</span>'
                         for l in r["langs"])
        body.append(f'<tr><td class="code">{bw.episode_code(e["season"], e["episode"])}</td>'
                    f'<td>{esc(e["title"] or "")}</td><td class="hide-s">{langs}</td><td>{st}</td>'
                    f'<td class="act">{btn}</td></tr>')
    if season is not None:
        body.append("</table>")
    busy = any(r["job"] and r["job"]["status"] == "queued" for r in rows) or bool(WORKER.pending())
    return page(s["title"], "".join(body), current=slug, refresh=20 if busy else 60, live=True)

# ---------------------------------------------------------------- HTTP


LIVE_PARTS = re.compile(r"<nav>(.*?)</nav><main>(.*)</main>", re.S)
LIVE_PATHS = re.compile(r"/|/series/[A-Za-z0-9][A-Za-z0-9-]*")      # Seiten mit Live-Aktualisierung
_live_cache = {}                 # Seitenpfad → (Zeitpunkt, Teile); mehrere offene Tabs teilen sich eine Berechnung
_live_lock = threading.Lock()


def render_live(path):
    """Seite path (passend zu LIVE_PATHS) neu berechnen; None = gibt es nicht (mehr)."""
    return view_status() if path == "/" else view_series(path.split("/")[2])


def live_parts(path):
    """{"nav": …, "main": …} der Seite, höchstens alle LIVE_INTERVAL Sekunden neu berechnet; None = Seite weg."""
    with _live_lock:
        ts, parts = _live_cache.get(path, (0, None))
        if time.time() - ts >= LIVE_INTERVAL:
            html_ = render_live(path)
            m = LIVE_PARTS.search(html_ or "")
            parts = {"nav": m.group(1), "main": m.group(2)} if m else None
            for p in [p for p, (t, _) in _live_cache.items() if time.time() - t > 60]:
                del _live_cache[p]
            _live_cache[path] = (time.time(), parts)
        return parts


class Handler(BaseHTTPRequestHandler):
    server_version = "bs-watch-web"

    def log_message(self, fmt, *args):
        if os.environ.get("BS_WEB_ACCESS_LOG"):
            super().log_message(fmt, *args)

    def authorized(self):
        user, pw = os.environ.get("BS_WEB_USER", ""), os.environ.get("BS_WEB_PASSWORD", "")
        if not (user and pw):
            return True
        h = self.headers.get("Authorization", "")
        if h.startswith("Basic "):
            try:
                u, _, p = base64.b64decode(h[6:]).decode("utf-8").partition(":")
            except ValueError:
                u = p = ""
            if hmac.compare_digest(u.encode(), user.encode()) & hmac.compare_digest(p.encode(), pw.encode()):
                return True
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Basic realm="bs-watch", charset="UTF-8"')
        self.send_header("Content-Length", "0")
        self.end_headers()
        return False

    def send_html(self, text, code=200):
        data = text.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "same-origin")
        self.end_headers()
        self.wfile.write(data)

    def redirect(self, to):
        self.send_response(303)
        self.send_header("Location", to)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def not_found(self):
        self.send_html(page("Nicht gefunden", '<h1>Nicht gefunden</h1><p><a href="/">Zum Status</a></p>'), 404)

    def same_origin(self):
        """Schutz vor fremden Seiten, die Formulare hierher abschicken (CSRF)."""
        src = self.headers.get("Origin") or self.headers.get("Referer")
        if not src:
            return True                   # z. B. curl; Browser schicken bei POST immer Origin
        return urllib.parse.urlsplit(src).netloc == self.headers.get("Host")

    # ------------------------------------------------ Durchreiche zu JDownloader

    def proxy(self):
        """Anfrage roh an die JDownloader-Oberfläche weiterreichen; bei WebSocket-Upgrade beide Richtungen
        durchleiten, bis eine Seite schließt."""
        upgrade = "upgrade" in self.headers.get("Connection", "").lower()
        if (upgrade or self.command not in ("GET", "HEAD")) and not self.same_origin():
            return self.send_html("Anfrage von fremder Seite abgelehnt", 403)
        target = urllib.parse.urlsplit(JD_WEB)
        tls = target.scheme == "https"
        try:
            sock = socket.create_connection((target.hostname, target.port or (443 if tls else 80)), timeout=10)
            if tls:
                ctx = ssl.create_default_context()
                ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE   # internes Netz, selbstsigniert
                sock = ctx.wrap_socket(sock, server_hostname=target.hostname)
        except OSError as e:
            return self.send_html(page("JDownloader", f'<h1>JDownloader-Oberfläche nicht erreichbar</h1>'
                                                      f'<p class="sub">{esc(JD_WEB)}: {esc(str(e))}</p>'), 502)
        sock.settimeout(None if upgrade else 300)
        hop = {"host", "connection", "keep-alive", "proxy-connection", "authorization", "te", "trailer"}
        lines = [f"{self.command} {self.path[len(JD_PREFIX):] or '/'} HTTP/1.1", f"Host: {target.netloc}",
                 "Connection: " + ("Upgrade" if upgrade else "close"),
                 f"X-Forwarded-For: {self.client_address[0]}", "X-Forwarded-Proto: http",
                 f"X-Forwarded-Prefix: {JD_PREFIX}"]
        lines += [f"{k}: {v}" for k, v in self.headers.items()
                  if k.lower() not in hop and not (k.lower() == "upgrade" and not upgrade)]
        self.close_connection = True
        try:
            sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode("latin-1"))
            chunked = "chunked" in self.headers.get("Transfer-Encoding", "").lower()
            if upgrade or chunked:
                threading.Thread(target=_pump, args=(self.rfile.read1, sock), daemon=True).start()
            else:
                n = int(self.headers.get("Content-Length") or 0)
                while n > 0:
                    data = self.rfile.read(min(n, 65536))
                    if not data:
                        break
                    sock.sendall(data)
                    n -= len(data)
            _pump(sock.recv, self.connection)
        except (OSError, ValueError):
            pass
        finally:
            sock.close()

    def jd_request(self):
        """True, wenn die Anfrage zur Durchreiche gehört (und erledigt ist)."""
        if not JD_WEB or not (self.path == JD_PREFIX or self.path.startswith(JD_PREFIX + "/")
                              or self.path.startswith(JD_PREFIX + "?")):
            return False
        if self.authorized():
            if urllib.parse.urlsplit(self.path).path == JD_PREFIX:
                self.redirect(JD_PREFIX + "/")       # relative Pfade der Oberfläche brauchen den Schrägstrich
            else:
                self.proxy()
        return True

    def do_GET(self):
        if self.jd_request() or not self.authorized():
            return
        path = urllib.parse.urlsplit(self.path).path
        try:
            if path == "/":
                return self.send_html(view_status())
            if path == "/add":
                return self.send_html(view_add())
            m = re.fullmatch(r"/series/([A-Za-z0-9][A-Za-z0-9-]*)", path)
            if m:
                html_ = view_series(m.group(1))
                return self.send_html(html_) if html_ else self.not_found()
            if path == "/healthz":
                return self.send_html("ok")
            if path == "/events":
                q = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
                return self.events((q.get("path") or ["/"])[0])
            return self.not_found()
        except sqlite3.Error as e:
            return self.send_html(f'<!doctype html><meta charset="utf-8"><title>bs-watch</title>'
                                  f'<h1>Datenbank nicht lesbar</h1><p>{esc(str(e))}</p>', 503)

    def events(self, path):
        """Server-Sent Events: neuer Seiteninhalt, sobald er sich ändert; sonst regelmäßig ein Kommentar, damit
        Proxys die Verbindung offen halten und ein geschlossener Tab bemerkt wird."""
        if not LIVE_PATHS.fullmatch(path):
            return self.not_found()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        self.close_connection = True
        last = None
        try:
            while True:
                try:
                    parts = live_parts(path)
                except sqlite3.Error:
                    time.sleep(LIVE_INTERVAL)        # Datenbank kurz gesperrt: nächstes Mal wieder
                    continue
                if parts is None:
                    self.wfile.write(b'data: {"gone": true}\n\n')
                    self.wfile.flush()
                    return
                if parts != last:
                    self.wfile.write(b"data: " + json.dumps(parts).encode() + b"\n\n")
                    last = parts
                else:
                    self.wfile.write(b": -\n\n")
                self.wfile.flush()
                time.sleep(LIVE_INTERVAL)
        except (OSError, ValueError):
            return                                   # Tab geschlossen

    def do_other(self):
        if not self.jd_request():
            self.send_html("Methode nicht erlaubt", 405)

    do_HEAD = do_PUT = do_DELETE = do_PATCH = do_OPTIONS = do_other

    def do_POST(self):
        if self.jd_request() or not self.authorized():
            return
        if not self.same_origin():
            return self.send_html("Anfrage von fremder Seite abgelehnt", 403)
        n = int(self.headers.get("Content-Length") or 0)
        form = urllib.parse.parse_qs(self.rfile.read(min(n, 65536)).decode("utf-8", "replace"))
        path = urllib.parse.urlsplit(self.path).path
        if path == "/add":
            url = (form.get("url") or [""])[0].strip()
            langs = [l for l in form.get("lang", []) if l in bw.LANG_LABEL]
            specials = "specials" in form
            handle = (form.get("handle") or [""])[0].strip()
            try:
                slug = bw.parse_slug(url)
                if handle:
                    bw.parse_handle(handle)
            except ValueError as e:
                return self.send_html(view_add(str(e), url, langs, specials, handle), 400)
            if not langs:
                return self.send_html(view_add("Mindestens eine Sprache auswählen", url, langs, specials, handle), 400)
            db = db_read()
            try:
                known = db.execute("SELECT 1 FROM series WHERE slug = ?", (slug,)).fetchone()
            finally:
                db.close()
            if known or any(a["kind"] == "add" and a["args"]["url"] == slug for a in WORKER.pending()):
                return self.send_html(view_add(f"{slug} wird bereits beobachtet", url, langs, specials, handle), 400)
            WORKER.submit("add", f"{slug} hinzufügen", url=slug,
                          langs=None if langs == list(bw.CFG["languages"]) else langs, specials=specials,
                          handle=handle or None)
            return self.redirect("/")
        m = re.fullmatch(r"/series/([A-Za-z0-9][A-Za-z0-9-]*)/handle", path)
        if m:
            handle = (form.get("handle") or [""])[0].strip()
            try:
                bw.parse_handle(handle)
            except ValueError:
                return self.redirect(f"/series/{m.group(1)}")      # Browser prüft das Muster schon
            WORKER.submit("handle", f"{m.group(1)}: Kürzel {handle}", slug=m.group(1), handle=handle)
            return self.redirect(f"/series/{m.group(1)}")
        m = re.fullmatch(r"/series/([A-Za-z0-9][A-Za-z0-9-]*)/(sync|remove)", path)
        if m:
            slug, kind = m.groups()
            WORKER.submit(kind, f"{slug} {'abgleichen' if kind == 'sync' else 'entfernen'}", slug=slug)
            return self.redirect("/" if kind == "remove" else f"/series/{slug}")
        m = re.fullmatch(r"/episode/(\d+)/reset", path)
        if m:
            eid = int(m.group(1))
            db = db_read()
            try:
                e = db.execute("SELECT e.season, e.episode, s.slug, s.title FROM episodes e "
                               "JOIN series s ON s.id = e.series_id WHERE e.id = ?", (eid,)).fetchone()
            finally:
                db.close()
            if not e:
                return self.not_found()
            WORKER.submit("reset", f"{e['title']} {bw.episode_code(e['season'], e['episode'])} neu laden",
                          episode_id=eid, slug=e["slug"])
            back = urllib.parse.urlsplit(self.headers.get("Referer") or "").path
            if not re.fullmatch(r"/|/series/[A-Za-z0-9][A-Za-z0-9-]*", back):
                back = f"/series/{e['slug']}"
            return self.redirect(back)
        return self.not_found()


def _pump(read, sock):
    """Daten von read() nach sock kopieren, bis read() nichts mehr liefert; dann sock zum Schreiben schließen."""
    try:
        while True:
            data = read(65536)
            if not data:
                break
            sock.sendall(data)
    except (OSError, ValueError):
        pass
    finally:
        try:
            sock.shutdown(socket.SHUT_WR)
        except OSError:
            pass


def main():
    ap = argparse.ArgumentParser(prog="bs-watch-web", description="Weboberfläche für bs-watch")
    ap.add_argument("--host", default=os.environ.get("BS_WEB_HOST", "0.0.0.0"))
    ap.add_argument("--port", type=int, default=int(os.environ.get("BS_WEB_PORT", "8080")))
    a = ap.parse_args()
    bw.db_open().close()                  # Datenbank/Schema anlegen, damit Lesezugriffe funktionieren
    WORKER.start()
    srv = ThreadingHTTPServer((a.host, a.port), Handler)
    srv.daemon_threads = True
    auth = "mit Anmeldung" if os.environ.get("BS_WEB_USER") and os.environ.get("BS_WEB_PASSWORD") else "ohne Anmeldung"
    print(f"[web] Weboberfläche auf http://{a.host}:{a.port}/ ({auth})"
          + (f", JDownloader-Oberfläche unter {JD_PREFIX}/ → {JD_WEB}" if JD_WEB else ""), flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
