#!/usr/bin/env python3
"""jdctl – lokale Steuerung für JDownloader 2 über die lokale API (127.0.0.1:3128).

Anzeigen/Filtern von Downloads und Linksammler, Bearbeiten, und "push":
Dubletten entfernen, pro Episode die bevorzugte Sprachversion aktivieren,
Alternativen deaktiviert ("pausiert") mitnehmen. `jdctl watch` schaltet bei
Fehlern automatisch auf die nächste Alternative um.
"""
import argparse
import contextlib
import fcntl
import functools
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

CONFIG_PATH = os.environ.get("JDCTL_CONFIG", "/etc/jdctl.json")
STATE_PATH = os.environ.get("JDCTL_STATE", "/var/lib/jdctl/state.json")

DEFAULT_CONFIG = {
    "api": "http://127.0.0.1:3128",
    # Reihenfolge der Sprachen; nicht aufgeführte landen ganz hinten
    "language_order": ["de", "de-sub", "en", "en-sub", "unknown", "other"],
    # bevorzugte Hoster (Teilstring), zuerst genannt = bevorzugt
    "host_order": [],
    "video_extensions": ["mkv", "mp4", "avi", "m4v", "mov", "wmv", "webm", "flv", "ts", "mpg", "mpeg"],
    # gleiche Datei (Name+Größe) auf anderem Hoster ebenfalls entfernen statt als Fallback behalten
    "dedupe_mirrors": False,
    # Offline-Links beim Push entfernen
    "remove_offline": False,
    # nach dem Push Downloads starten
    "autostart": True,
    # `lg add`: höchstens so lange (Sekunden) auf den Linkcheck der neuen Links warten – JDownloader sortiert
    # Links dabei noch in andere Pakete um
    "linkcheck_wait": 60,
    # Pakete im Linksammler automatisch pushen (über `jdctl watch` / Timer)
    "autopush": False,
    "autopush_settle_seconds": 60,
    # nach erfolgreichem Download die deaktivierten Alternativen entfernen
    "cleanup_fallbacks": False,
    # Umschalten, wenn der aktive Download so lange keinen Fortschritt hat (0 = aus)
    "stall_minutes": 3,
    # Umschalten auf die nächste Alternative, wenn der aktive Link so lange (Minuten) nicht fertig wird – auch wenn
    # JDownloader ihn immer wieder neu versucht (Abbruch, kurze Pause, Neustart: weder Fehlerstatus noch Stillstand)
    "max_link_minutes": 120,
    # Hosterprobleme („Connection problems“, „Hoster problem“ …): hält der Status so lange (Minuten) ohne neue Bytes an,
    # wird auf die nächste Alternative umgeschaltet bzw. die Folge als fehlgeschlagen gemeldet (0 = aus)
    "problem_minutes": 1,
    "problem_pattern": r"problem|temporar|try again|retry|too many|limit reached|timeout|timed out|unreachable",
    # Mehrere Watcher an einem JDownloader: gemeinsame Sperrdatei (auf einem von allen Watchern gemounteten Ordner)
    # serialisiert `lg add`; Umgebung JDCTL_SHARED_LOCK überschreibt. Leer = keine Sperre.
    "shared_lock": "",
    # so lange (Sekunden) auf die Sperre warten, dann Exit 75 („belegt“), ohne etwas hinzuzufügen
    "shared_lock_wait": 30,
    # höchstens ein Download gleichzeitig über alle Watcher: `lg add --single-episode` fügt nur hinzu, wenn kein
    # Link der Downloadliste läuft/wartet, sonst Exit 75; Umgebung JDCTL_SINGLE_ACTIVE=1 schaltet ein
    "single_active": False,
    "fail_pattern": r"not found|offline|plugin (defect|out of date)|defekt|nicht gefunden|nicht verfügbar"
                    r"|failed|fehlgeschlagen|fatal|crc|checksum|hash|abgelehnt|unavailable|unknown error",
}

LANG_LABEL = {"de": "DE", "de-sub": "DE-Sub", "en": "EN", "en-sub": "EN-Sub", "unknown": "?", "other": "andere"}

# ---------------------------------------------------------------- Konfiguration / Zustand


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
    if os.environ.get("JDCTL_SHARED_LOCK"):
        cfg["shared_lock"] = os.environ["JDCTL_SHARED_LOCK"]
    if os.environ.get("JDCTL_SINGLE_ACTIVE", "").lower() in ("1", "true", "yes", "on"):
        cfg["single_active"] = True
    return cfg


CFG = load_config()


_state_mutex = threading.RLock()
_state_local = threading.local()


@contextlib.contextmanager
def state_lock():
    """Prozessübergreifende Sperre für den gesamten Lese-/Änderungs-/Schreibvorgang.

    watch_once kann push aufrufen (autopush), daher innerhalb desselben Threads reentrant.
    Die separate Sperrdatei bleibt beim atomaren Austausch der Zustandsdatei bestehen.
    """
    with _state_mutex:
        if getattr(_state_local, "locked", False):
            yield
            return
        os.makedirs(os.path.dirname(os.path.abspath(STATE_PATH)), exist_ok=True)
        with open(STATE_PATH + ".lock", "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            _state_local.locked = True
            try:
                yield
            finally:
                _state_local.locked = False
                fcntl.flock(lock, fcntl.LOCK_UN)


def serialized_state(fn):
    @functools.wraps(fn)
    def wrapped(*args, **kwargs):
        with state_lock():
            return fn(*args, **kwargs)
    return wrapped


def load_state():
    try:
        with open(STATE_PATH) as f:
            st = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        st = {}
    st.setdefault("groups", [])
    st.setdefault("lg_seen", {})
    return st


def save_state(st):
    os.makedirs(os.path.dirname(os.path.abspath(STATE_PATH)), exist_ok=True)
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w") as f:
        json.dump(st, f, indent=1)
    os.replace(tmp, STATE_PATH)

# ---------------------------------------------------------------- API


class ApiError(Exception):
    pass


def api(path, *params):
    q = "&".join(urllib.parse.quote(json.dumps(p, separators=(",", ":"))) for p in params)
    url = CFG["api"].rstrip("/") + "/" + path + ("?" + q if q else "")
    try:
        with urllib.request.urlopen(url, timeout=30) as r:
            body = r.read()
    except urllib.error.HTTPError as e:
        raise ApiError(f"{path}: HTTP {e.code} {e.read()[:300].decode(errors='replace')}")
    except urllib.error.URLError as e:
        raise ApiError(f"JDownloader-API nicht erreichbar ({CFG['api']}): {e.reason}")
    if not body:
        return None
    res = json.loads(body)
    if isinstance(res, dict) and "data" in res:
        return res["data"]
    if isinstance(res, dict) and "type" in res and "src" in res:
        raise ApiError(f"{path}: {res}")
    return res


DL_LINK_FIELDS = {k: True for k in ("bytesLoaded", "bytesTotal", "enabled", "finished", "running", "skipped", "status",
                                     "url", "host", "speed", "eta", "extractionStatus", "comment")}
DL_PKG_FIELDS = {k: True for k in ("bytesLoaded", "bytesTotal", "childCount", "enabled", "finished", "running",
                                    "saveTo", "speed", "eta", "status", "hosts")}
LG_LINK_FIELDS = {k: True for k in ("bytesTotal", "enabled", "host", "url", "availability", "status", "comment")}
LG_PKG_FIELDS = {k: True for k in ("bytesTotal", "childCount", "enabled", "hosts", "saveTo", "comment")}


def dl_links(pkg_ids=None):
    q = dict(DL_LINK_FIELDS, **({"packageUUIDs": pkg_ids} if pkg_ids else {}))
    return api("downloadsV2/queryLinks", q) or []


def dl_packages():
    return api("downloadsV2/queryPackages", DL_PKG_FIELDS) or []


def lg_links(pkg_ids=None):
    q = dict(LG_LINK_FIELDS, **({"packageUUIDs": pkg_ids} if pkg_ids else {}))
    return api("linkgrabberv2/queryLinks", q) or []


def lg_packages():
    return api("linkgrabberv2/queryPackages", LG_PKG_FIELDS) or []

# ---------------------------------------------------------------- Sprache / Gruppierung


def _norm(text):
    return " " + re.sub(r"[^a-z0-9]+", " ", text.lower()).strip() + " "


_SUB = r"(sub|subs|subbed|subtitled|untertitel|untertitelt|omu)"
LANG_PATTERNS = [
    ("de-sub", [rf" (german|ger|deutsch|de) ?{_SUB} ", r" gersub ", rf" {_SUB} (german|ger|deutsch) ", r" omu "]),
    ("de", [r" (german|deutsch|ger) ", r"(?<!web) dl ", r" de dub ", r" ger dub "]),
    ("en-sub", [rf" (english|eng|en) ?{_SUB} ", r" engsub ", rf" {_SUB} (english|eng) ", rf" {_SUB} "]),
    ("en", [r" (english|eng) ", r" en dub ", r" dubbed "]),
    ("other", [r" (french|fr|vostfr|spanish|esp|spa|italian|ita|russian|rus|japanese|jap|jpn|polish|pl|turkish|tur"
               r"|portuguese|por|dutch|nl|korean|kor|chinese|chi) "]),
]
_BRACKET_LANG = [("de", r"[\[(]de[\])]"), ("en", r"[\[(]en[\])]")]


def detect_lang(*texts):
    raw = " ".join(t for t in texts if t)
    n = _norm(raw)
    for lang, pats in LANG_PATTERNS:
        if any(re.search(p, n) for p in pats):
            return lang
    for lang, p in _BRACKET_LANG:
        if re.search(p, raw.lower()):
            return lang
    return "unknown"


def episode_key(name):
    n = name.lower()
    for p in (r"s(\d{1,3})[ ._-]?e(\d{1,4})", r"(?<!\d)(\d{1,2})x(\d{1,3})(?!\d)"):
        m = re.search(p, n)
        if m:
            return f"S{int(m.group(1)):02d}E{int(m.group(2)):02d}"
    m = re.search(r"(?:episode|folge|ep)[ ._-]?(\d{1,4})", n)
    if m:
        return f"E{int(m.group(1)):02d}"
    return ""


def is_video(name):
    return name.rsplit(".", 1)[-1].lower() in CFG["video_extensions"] if "." in name else False


def lang_rank(lang):
    order = CFG["language_order"]
    return order.index(lang) if lang in order else len(order)


def host_rank(host):
    for i, h in enumerate(CFG["host_order"]):
        if h.lower() in (host or "").lower():
            return i
    return len(CFG["host_order"])


AVAIL_RANK = {"ONLINE": 0, "UNKNOWN": 1, "TEMP_UNKNOWN": 1, "OFFLINE": 9}


def link_lang(l):
    return detect_lang(l.get("name", ""), l.get("comment", ""))


def candidate_key(l):
    return (lang_rank(link_lang(l)), AVAIL_RANK.get(l.get("availability"), 1), host_rank(l.get("host")),
            -(l.get("bytesTotal") or 0), l.get("name", ""))


def plan_package(links, single=False):
    """Plan für ein Linksammler-Paket: Dubletten, aktive Links, Fallback-Gruppen.

    single=True: alle Videodateien des Pakets gelten als dieselbe Episode (eine Gruppe).
    """
    remove, seen_url, seen_file = [], {}, {}
    keep, user_off = [], []
    for l in sorted(links, key=lambda l: (AVAIL_RANK.get(l.get("availability"), 1), host_rank(l.get("host")))):
        url = (l.get("url") or "").rstrip("/")
        fkey = (l.get("name", "").lower(), l.get("bytesTotal") or 0)
        if url and url in seen_url:
            remove.append((l, "gleiche URL"))
            continue
        if fkey[1] and fkey in seen_file and (CFG["dedupe_mirrors"] or seen_file[fkey].get("host") == l.get("host")):
            remove.append((l, "gleiche Datei"))
            continue
        if CFG["remove_offline"] and l.get("availability") == "OFFLINE":
            remove.append((l, "offline"))
            continue
        seen_url[url] = l
        seen_file.setdefault(fkey, l)
        # im Linksammler von Hand deaktivierte Links bleiben aus und sind kein Fallback
        (keep if l.get("enabled") else user_off).append(l)

    groups = {}
    for l in keep:
        if single:
            # Hoster-Links tragen vor dem Linkcheck oft noch keine Dateiendung
            if is_video(l.get("name", "")) or not re.search(r"\.[A-Za-z0-9]{2,4}$", l.get("name", "")):
                groups.setdefault("", []).append(l)
        elif is_video(l.get("name", "")):
            groups.setdefault(episode_key(l["name"]), []).append(l)
    enable, disable, fallback_groups = [], [], []
    for key, members in sorted(groups.items()):
        members.sort(key=candidate_key)
        enable.append(members[0])
        disable.extend(members[1:])
        if len(members) > 1:
            fallback_groups.append({"key": key, "links": members})
    grouped = {id(l) for m in groups.values() for l in m}
    enable.extend(l for l in keep if id(l) not in grouped)
    return {"remove": remove, "enable": enable, "disable": disable, "groups": fallback_groups, "off": user_off}

# ---------------------------------------------------------------- Ausgabe-Helfer


def hsize(n):
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f}{unit}" if unit == "B" else f"{n:.1f}{unit}"
        n /= 1024


def heta(s):
    if not s or s < 0:
        return ""
    h, r = divmod(int(s), 3600)
    m, s = divmod(r, 60)
    return f"{h}h{m:02d}m" if h else f"{m}m{s:02d}s"


def fail_re():
    return re.compile(CFG["fail_pattern"], re.I)


def dl_state(l):
    if l.get("finished"):
        return "finished"
    if l.get("running"):
        return "running"
    if l.get("skipped") or fail_re().search(l.get("status") or ""):
        return "failed"
    if not l.get("enabled"):
        return "disabled"
    return "waiting"


STATE_ICON = {"finished": "✔", "running": "▶", "failed": "✗", "disabled": "⏸", "waiting": "·"}


def roles_from_state(st):
    roles = {}
    for g in st["groups"]:
        for i, u in enumerate(g["links"]):
            roles[u["uuid"]] = "aktiv" if u["uuid"] == g.get("active") else (
                "fehlgeschl." if u["uuid"] in g.get("tried", []) else "Fallback")
    return roles


def resolve_ids(given, items, what):
    """Erlaubt volle IDs oder eindeutige Endziffern (mind. 4)."""
    ids = [i["uuid"] for i in items]
    out = []
    for g in given:
        g = str(g)
        hits = [i for i in ids if str(i) == g] or ([i for i in ids if str(i).endswith(g)] if len(g) >= 4 else [])
        if len(hits) != 1:
            sys.exit(f"{what}-ID '{g}' {'nicht gefunden' if not hits else 'nicht eindeutig'}")
        out.append(hits[0])
    return out


def compile_or_none(p):
    return re.compile(p, re.I) if p else None

# ---------------------------------------------------------------- Befehle: Status / Steuerung


def cmd_status(a):
    print(f"JDownloader Version {api('jd/version')}, Downloadcontroller: {api('downloadcontroller/getCurrentState')}")
    dp, dlinks = dl_packages(), dl_links()
    cnt = {}
    for l in dlinks:
        cnt[dl_state(l)] = cnt.get(dl_state(l), 0) + 1
    print(f"Downloads: {len(dp)} Pakete, {len(dlinks)} Links – " +
          ", ".join(f"{k}: {v}" for k, v in sorted(cnt.items())))
    lp = lg_packages()
    print(f"Linksammler: {len(lp)} Pakete, {sum(p.get('childCount', 0) for p in lp)} Links"
          f"{' (sammelt noch)' if api('linkgrabberv2/isCollecting') else ''}")
    print(f"Überwachte Fallback-Gruppen: {len(load_state()['groups'])}")


def cmd_control(a):
    path = {"start": "downloadcontroller/start", "stop": "downloadcontroller/stop"}.get(a.cmd)
    if path:
        api(path)
    else:
        api("downloadcontroller/pause", a.cmd == "pause")
    print(f"Downloadcontroller: {api('downloadcontroller/getCurrentState')}")

# ---------------------------------------------------------------- Befehle: Downloads


def cmd_dl_list(a):
    states = set(a.state.split(",")) if a.state and a.state != "all" else None
    if states and "unfinished" in states:
        states |= {"running", "failed", "disabled", "waiting"}
    rp, rn, rh = compile_or_none(a.pkg), compile_or_none(a.name), compile_or_none(a.host)
    st = load_state()
    roles = roles_from_state(st)
    pkgs = [p for p in dl_packages() if not rp or rp.search(p.get("name", ""))]
    # Validate exhaustion against the current API snapshot, including other packages:
    # a manually re-enabled fallback must not be discarded because of stale state.
    links = dl_links() if pkgs else []
    by_uuid = {l["uuid"]: l for l in links}
    exhausted = set()
    for g in st["groups"]:
        present = [by_uuid[u["uuid"]] for u in g["links"] if u["uuid"] in by_uuid]
        if g.get("exhausted") and g.get("exhausted_by_error") and g.get("active") is None and present and all(
                l["uuid"] in g.get("tried", []) and not l.get("enabled")
                and not l.get("running") and not l.get("finished") for l in present):
            exhausted.update(l["uuid"] for l in present)
    pkg_ids = {p["uuid"] for p in pkgs}
    sel = [l for l in links
           if l.get("packageUUID") in pkg_ids and (not states or dl_state(l) in states)
           and (not rn or rn.search(l.get("name", "")))
           and (not rh or rh.search(l.get("host", "")))
           and (not a.lang or link_lang(l) == a.lang)]
    if a.json:
        save_to = {p["uuid"]: p.get("saveTo") for p in pkgs}
        pkg_name = {p["uuid"]: p.get("name") for p in pkgs}
        print(json.dumps([dict(l, state=dl_state(l), lang=link_lang(l), role=roles.get(l["uuid"]),
                               failover_exhausted=l["uuid"] in exhausted,
                               saveTo=save_to.get(l.get("packageUUID")),
                               package=pkg_name.get(l.get("packageUUID"))) for l in sel],
                         indent=1, ensure_ascii=False))
        return
    by_pkg = {}
    for l in sel:
        by_pkg.setdefault(l["packageUUID"], []).append(l)
    for p in pkgs:
        pl = by_pkg.get(p["uuid"])
        if not pl:
            continue
        all_l = [l for l in links if l["packageUUID"] == p["uuid"]]
        done = sum(1 for l in all_l if l.get("finished"))
        prog = 100 * (p.get("bytesLoaded") or 0) / p["bytesTotal"] if p.get("bytesTotal") else 0
        print(f"[{p['uuid']}] {p.get('name')}  {done}/{len(all_l)} fertig  {prog:.0f}%  "
              f"{hsize(p.get('bytesTotal'))}"
              + (f"  {hsize(p.get('speed'))}/s  ETA {heta(p.get('eta'))}" if p.get("running") else ""))
        if a.packages:
            continue
        for l in pl:
            st = dl_state(l)
            lp = 100 * (l.get("bytesLoaded") or 0) / l["bytesTotal"] if l.get("bytesTotal") else 0
            role = roles.get(l["uuid"])
            print(f"   {STATE_ICON[st]} {l['uuid']}  {l.get('name')}  [{LANG_LABEL[link_lang(l)]}] "
                  f"{l.get('host', '')}  {hsize(l.get('bytesTotal'))}  {lp:.0f}%"
                  + (f"  {hsize(l.get('speed'))}/s" if l.get("running") else "")
                  + (f"  – {l['status']}" if l.get("status") else "")
                  + (f"  <{role}>" if role else ""))


def _dl_targets(a):
    if a.package:
        return [], resolve_ids(a.ids, dl_packages(), "Paket")
    return resolve_ids(a.ids, dl_links(), "Link"), []


def cmd_dl_action(a):
    links, pkgs = _dl_targets(a)
    if a.action in ("enable", "disable"):
        api("downloadsV2/setEnabled", a.action == "enable", links, pkgs)
    elif a.action == "rm":
        api("downloadsV2/removeLinks", links, pkgs)
    elif a.action == "reset":
        api("downloadsV2/resetLinks", links, pkgs)
    elif a.action == "force":
        api("downloadsV2/forceDownload", links, pkgs)
    print(f"{a.action}: {len(links)} Link(s), {len(pkgs)} Paket(e)")

# ---------------------------------------------------------------- Befehle: Linksammler


def cmd_lg_list(a):
    rp, rn = compile_or_none(a.pkg), compile_or_none(a.name)
    pkgs = [p for p in lg_packages() if not rp or rp.search(p.get("name", ""))]
    links = lg_links([p["uuid"] for p in pkgs]) if pkgs else []
    out = []
    for p in pkgs:
        pl = [l for l in links if l["packageUUID"] == p["uuid"]]
        plan = plan_package(pl)
        mark = {id(l): "★" for l in plan["enable"]}
        mark.update({id(l): "⏸" for l in plan["disable"]})
        mark.update({id(l): "✗" for l, _ in plan["remove"]})
        mark.update({id(l): "–" for l in plan["off"]})
        why = {id(l): r for l, r in plan["remove"]}
        shown = [l for l in pl if not rn or rn.search(l.get("name", ""))]
        if not shown:
            continue
        if a.json:
            out.append(dict(p, links=[dict(l, lang=link_lang(l), plan={"★": "download", "⏸": "fallback", "✗": "remove", "–": "off"}
                                           .get(mark.get(id(l)), "")) for l in shown]))
            continue
        print(f"[{p['uuid']}] {p.get('name')}  {len(pl)} Links  {hsize(p.get('bytesTotal'))}  → {p.get('saveTo', '')}")
        for l in sorted(shown, key=lambda l: (episode_key(l.get("name", "")), candidate_key(l))):
            print(f"   {mark.get(id(l), ' ')} {l['uuid']}  {'' if l.get('enabled') else '(aus) '}{l.get('name')}  "
                  f"[{LANG_LABEL[link_lang(l)]}] {l.get('host', '')}  {hsize(l.get('bytesTotal'))}  "
                  f"{l.get('availability', '')}" + (f"  – {why[id(l)]}" if id(l) in why else ""))
    if a.json:
        print(json.dumps(out, indent=1, ensure_ascii=False))
    else:
        print("Legende: ★ wird geladen  ⏸ Fallback (deaktiviert)  ✗ wird entfernt (Dublette/offline)  – von Hand deaktiviert")


def cmd_lg_add(a):
    # --json: Meldungen nach stderr, auf stdout nur das Ergebnis (für Skripte wie aw-watch)
    with contextlib.redirect_stdout(sys.stderr) if a.json else contextlib.nullcontext():
        result = lg_add(a)
    if a.json:
        print(json.dumps({"packages": result}, ensure_ascii=False))


EXIT_BUSY = 75          # EX_TEMPFAIL: JDownloader gerade belegt – später erneut versuchen, nichts wurde hinzugefügt

_shared_local = threading.local()


class Busy(Exception):
    """Ein anderer Watcher übergibt gerade oder lädt noch: der Aufrufer soll später erneut anfragen."""


@contextlib.contextmanager
def shared_lock():
    """Sperre über alle Watcher am selben JDownloader (Datei auf gemeinsamem Ordner), reentrant je Thread.

    Hält `lg add` vom Schnappschuss des Linksammlers bis zum Push zusammen, damit kein Watcher das Paket des
    anderen als eigenes übernimmt. Nicht frei innerhalb von `shared_lock_wait` Sekunden → Busy."""
    path = CFG.get("shared_lock")
    if not path or getattr(_shared_local, "held", False):
        yield
        return
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "a") as lock:
        deadline = time.time() + CFG["shared_lock_wait"]
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.time() >= deadline:
                    raise Busy("ein anderer Watcher übergibt gerade Links an JDownloader")
                time.sleep(0.5)
        _shared_local.held = True
        try:
            yield
        finally:
            _shared_local.held = False
            fcntl.flock(lock, fcntl.LOCK_UN)


def busy_downloads():
    """Links der Downloadliste, die gerade laufen oder auf ihren Start warten (alle Watcher und von Hand)."""
    return [l for l in dl_links() if dl_state(l) in ("running", "waiting")]


def lg_add(a):
    with shared_lock():
        if CFG["single_active"] and a.single_episode:
            busy = busy_downloads()
            if busy:
                raise Busy(f"{len(busy)} Download(s) laufen oder warten (single_active)")
        return _lg_add(a)


def _lg_add(a):
    q = {"links": "\n".join(a.urls), "autostart": False}
    if a.pkg:
        q["packageName"] = a.pkg
    if a.dir:
        q["destinationFolder"] = a.dir
    before = {p["uuid"] for p in lg_packages()}
    api("linkgrabberv2/addLinks", q)
    print(f"{len(a.urls)} Link(s) zum Linksammler hinzugefügt")
    if not (a.push or a.json):
        return []
    print("Warte auf Linksammler …")
    time.sleep(3)
    while api("linkgrabberv2/isCollecting"):
        time.sleep(2)
    time.sleep(2)
    new = wait_linkcheck(before)
    if (a.pkg or a.single_episode) and len(new) > 1:
        new = merge_packages(new, a.pkg)
    if a.push:
        return push([p["uuid"] for p in new], dry_run=False, start=True, single=a.single_episode)
    return [{"uuid": p["uuid"], "name": p.get("name"), "links": [_link_info(l) for l in lg_links([p["uuid"]])]}
            for p in new]


def wait_linkcheck(before, wait=None, poll=2):
    """Neue Linksammler-Pakete, sobald alle ihre Links geprüft sind (höchstens `linkcheck_wait` Sekunden).

    JDownloader legt Links nach dem Prüfen ggf. in andere Pakete um, darum werden die Pakete danach neu gelesen."""
    deadline = time.time() + (CFG["linkcheck_wait"] if wait is None else wait)
    while True:
        new = [p for p in lg_packages() if p["uuid"] not in before]
        links = lg_links([p["uuid"] for p in new]) if new else []
        pending = [l for l in links if l.get("availability") in (None, "UNKNOWN")]
        if not pending or time.time() >= deadline:
            if pending:
                print(f"Linkcheck nach {CFG['linkcheck_wait']} s noch offen für {len(pending)} Link(s) – fahre fort")
            return new
        time.sleep(poll)


def merge_packages(pkgs, name=None):
    """Alle Links mehrerer Linksammler-Pakete in eines legen (eine Episode = ein Paket).

    JDownloader teilt die Links einer Episode nach Dateinamen auf, z. B. „Titel.der.Folge“ (VOE) und
    „Titel der Folge“ – trotz packageName. Ziel ist das Paket mit dem gewünschten Namen, sonst das größte;
    es behält seinen Zielordner und bekommt den gewünschten Namen."""
    target = next((p for p in pkgs if name and p.get("name") == name), None) or \
        max(pkgs, key=lambda p: p.get("childCount") or 0)
    others = [p for p in pkgs if p["uuid"] != target["uuid"]]
    moving = lg_links([p["uuid"] for p in others])
    if moving:
        tl = lg_links([target["uuid"]])
        api("linkgrabberv2/moveLinks", [l["uuid"] for l in moving], tl[-1]["uuid"] if tl else -1, target["uuid"])
    if name and target.get("name") != name:
        api("linkgrabberv2/renamePackage", target["uuid"], name)
        target = dict(target, name=name)
    print(f"{len(pkgs)} Pakete zu „{target.get('name')}“ zusammengeführt ({len(moving)} Link(s) verschoben)")
    return [target]


def _link_info(l, enabled=None):
    info = {k: l.get(k) for k in ("uuid", "name", "host", "url")}
    info["enabled"] = bool(l.get("enabled")) if enabled is None else enabled
    return info


def _lg_targets(a):
    if a.package:
        return [], resolve_ids(a.ids, lg_packages(), "Paket")
    return resolve_ids(a.ids, lg_links(), "Link"), []


def cmd_lg_action(a):
    if a.action == "clear":
        api("linkgrabberv2/clearList")
        print("Linksammler geleert")
        return
    if a.action == "rename":
        pid = resolve_ids([a.id], lg_packages(), "Paket")[0]
        api("linkgrabberv2/renamePackage", pid, a.name)
        print("umbenannt")
        return
    if a.action == "dir":
        pids = resolve_ids(a.ids, lg_packages(), "Paket")
        api("linkgrabberv2/setDownloadDirectory", a.path, pids)
        print(f"Zielordner für {len(pids)} Paket(e) gesetzt")
        return
    links, pkgs = _lg_targets(a)
    if a.action in ("enable", "disable"):
        api("linkgrabberv2/setEnabled", a.action == "enable", links, pkgs)
    elif a.action == "rm":
        api("linkgrabberv2/removeLinks", links, pkgs)
    print(f"{a.action}: {len(links)} Link(s), {len(pkgs)} Paket(e)")


@serialized_state
def push(pkg_ids, dry_run, start, single=False):
    """Pakete pushen; liefert je Paket die verbliebenen Links (UUIDs bleiben in der Downloadliste gleich)."""
    pkgs = lg_packages()
    if pkg_ids is not None:
        pkgs = [p for p in pkgs if p["uuid"] in pkg_ids]
    if not pkgs:
        print("Keine Pakete im Linksammler.")
        return []
    st = load_state()
    result = []
    for p in pkgs:
        pl = lg_links([p["uuid"]])
        plan = plan_package(pl, single)
        print(f"[{p['uuid']}] {p.get('name')}: {len(plan['enable'])} laden, {len(plan['disable'])} Fallback, "
              f"{len(plan['remove'])} entfernen")
        for g in plan["groups"]:
            print(f"   {g['key'] or '(Paket)'}: " + " > ".join(
                f"{l['name']} [{LANG_LABEL[link_lang(l)]}]" for l in g["links"]))
        removed = {l["uuid"] for l, _ in plan["remove"]}
        disabled = {l["uuid"] for l in plan["disable"]} | {l["uuid"] for l in plan["off"]}
        result.append({"uuid": p["uuid"], "name": p.get("name"),
                       "links": [_link_info(l, l["uuid"] not in disabled) for l in pl if l["uuid"] not in removed]})
        if dry_run:
            continue
        if plan["remove"]:
            api("linkgrabberv2/removeLinks", [l["uuid"] for l, _ in plan["remove"]], [])
        if plan["disable"]:
            api("linkgrabberv2/setEnabled", False, [l["uuid"] for l in plan["disable"]], [])
        if plan["enable"]:
            api("linkgrabberv2/setEnabled", True, [l["uuid"] for l in plan["enable"]], [])
        api("linkgrabberv2/moveToDownloadlist", [], [p["uuid"]])
        for g in plan["groups"]:
            st["groups"].append({
                "package": p.get("name"), "key": g["key"], "created": int(time.time()),
                "links": [{"uuid": l["uuid"], "name": l["name"], "url": l.get("url"), "lang": link_lang(l)}
                          for l in g["links"]],
                "active": g["links"][0]["uuid"], "tried": [], "progress": None,
            })
        st["lg_seen"].pop(str(p["uuid"]), None)
    if not dry_run:
        save_state(st)
        if start and CFG["autostart"]:
            api("downloadcontroller/start")
    return result


def cmd_lg_push(a):
    ids = None if a.all or not a.ids else resolve_ids(a.ids, lg_packages(), "Paket")
    if not a.all and not a.ids:
        sys.exit("Paket-IDs angeben oder --all")
    with shared_lock():
        push(ids, dry_run=a.dry_run, start=not a.no_start, single=a.single_episode)

# ---------------------------------------------------------------- Überwachung / Failover


def problem_stuck(g, active, now):
    """Meldet JDownloader ein Hosterproblem und kommen danach `problem_minutes` lang keine neuen Bytes dazu (auch
    wenn der Status zwischen den Neuversuchen wechselt), gilt der Link als fehlgeschlagen. Neue Bytes oder ein
    anderer Link setzen die Uhr zurück."""
    minutes = CFG["problem_minutes"]
    if not minutes:
        return False
    loaded = active.get("bytesLoaded") or 0
    prob = g.get("problem")
    if prob and (prob[0] != active["uuid"] or loaded > prob[1]):
        prob = None
    if not prob:
        g["problem"] = [active["uuid"], loaded, now] if re.search(
            CFG["problem_pattern"], active.get("status") or "", re.I) else None
        return False
    g["problem"] = prob
    return now - prob[2] > minutes * 60


@serialized_state
def watch_once(verbose=False):
    st = load_state()
    now = time.time()
    links = {l["uuid"]: l for l in dl_links()}
    ctrl_running = "RUNNING" in str(api("downloadcontroller/getCurrentState"))
    stall = CFG["stall_minutes"] * 60
    max_link = CFG["max_link_minutes"] * 60
    keep = []
    for g in st["groups"]:
        label = f"{g['package']} {g['key']}".strip()
        present = [u for u in g["links"] if u["uuid"] in links]
        if not present:
            print(f"{label}: nicht mehr in der Downloadliste – Gruppe beendet")
            continue
        if any(links[u["uuid"]].get("finished") for u in present):
            done = next(u for u in present if links[u["uuid"]].get("finished"))
            print(f"{label}: fertig ({done['name']})")
            if CFG["cleanup_fallbacks"]:
                rest = [u["uuid"] for u in present if not links[u["uuid"]].get("finished")]
                if rest:
                    api("downloadsV2/removeLinks", rest, [])
                    print(f"{label}: {len(rest)} Fallback(s) entfernt")
            continue
        active = links.get(g.get("active"))
        if active is None or not active.get("enabled"):
            # aktiver Link entfernt oder vom Nutzer deaktiviert: nur eingreifen, wenn gar nichts aktiv ist
            if any(links[u["uuid"]].get("enabled") for u in present):
                g["active"], g["since"] = next(u["uuid"] for u in present if links[u["uuid"]].get("enabled")), now
                g["exhausted"], g["exhausted_by_error"] = False, False
                keep.append(g)
                continue
            failed, reason = True, "kein aktiver Link"
        else:
            failed, reason = False, ""
            if active.get("skipped"):
                failed, reason = True, "übersprungen"
            elif fail_re().search(active.get("status") or ""):
                failed, reason = True, active.get("status")
            elif problem_stuck(g, active, now):
                failed, reason = True, f"Hosterproblem seit {CFG['problem_minutes']} min ({active.get('status')})"
            elif max_link and now - (g.get("since") or g.get("created") or now) > max_link:
                failed, reason = True, f"nicht fertig nach {CFG['max_link_minutes']} min (Wiederholschleife?)"
            elif stall and ctrl_running:
                loaded = active.get("bytesLoaded") or 0
                prog = g.get("progress")
                # running=True also covers connection attempts. Only a new byte
                # high-water mark is progress, not restarting or resetting bytes.
                if not prog or prog[0] != active["uuid"] or loaded > prog[1]:
                    g["progress"] = [active["uuid"], loaded, now]
                elif now - prog[2] > stall:
                    failed, reason = True, f"kein Fortschritt seit {CFG['stall_minutes']} min"
            else:
                g["progress"] = None
        if failed:
            confirmed_failure = active is not None and bool(active.get("enabled"))
            if g.get("active") and g["active"] not in g["tried"]:
                g["tried"].append(g["active"])
            if active is not None and active.get("enabled"):
                api("downloadsV2/setEnabled", False, [active["uuid"]], [])
            nxt = next((u for u in present if u["uuid"] not in g["tried"]), None)
            if nxt is None:
                if not g.get("exhausted"):
                    g["exhausted_by_error"] = confirmed_failure
                    print(f"{label}: {reason} – keine Alternative mehr übrig")
                g["exhausted"] = True
                g["active"] = None
            else:
                api("downloadsV2/setEnabled", True, [nxt["uuid"]], [])
                g["active"], g["progress"], g["since"], g["problem"] = nxt["uuid"], None, now, None
                g["exhausted"], g["exhausted_by_error"] = False, False
                print(f"{label}: {reason} – wechsle zu {nxt['name']} [{LANG_LABEL.get(nxt['lang'], '?')}]")
                # JDownloader hält den Controller an, wenn nichts mehr aktiv ist
                if CFG["autostart"] and not ctrl_running:
                    api("downloadcontroller/start")
                    ctrl_running = True
        elif verbose:
            print(f"{label}: läuft ({links[g['active']].get('name')})")
        keep.append(g)
    st["groups"] = keep

    if CFG["autopush"]:
        if not api("linkgrabberv2/isCollecting"):
            current = {str(p["uuid"]): p for p in lg_packages()}
            seen = {k: v for k, v in st["lg_seen"].items() if k in current}
            ready = []
            for k, p in current.items():
                sig = [p.get("childCount"), p.get("bytesTotal")]
                if k not in seen or seen[k][0] != sig:
                    seen[k] = [sig, now]
                elif now - seen[k][1] >= CFG["autopush_settle_seconds"]:
                    ready.append(p["uuid"])
            st["lg_seen"] = seen
            save_state(st)
            if ready:
                with shared_lock():
                    push(ready, dry_run=False, start=True)
                return
    save_state(st)


def cmd_watch(a):
    if a.loop:
        while True:
            try:
                watch_once(a.verbose)
            except ApiError as e:
                print(e, file=sys.stderr)
            time.sleep(a.loop)
    watch_once(a.verbose)


def cmd_groups(a):
    st = load_state()
    if not st["groups"]:
        print("Keine überwachten Fallback-Gruppen.")
    for g in st["groups"]:
        print(f"{g['package']} {g['key']}".strip() + (" (erschöpft)" if g.get("exhausted") else ""))
        for u in g["links"]:
            m = "▶" if u["uuid"] == g.get("active") else ("✗" if u["uuid"] in g.get("tried", []) else "⏸")
            print(f"   {m} {u['uuid']}  {u['name']} [{LANG_LABEL.get(u['lang'], '?')}]")

def cmd_config(a):
    print(json.dumps(CFG, indent=1, ensure_ascii=False))

# ---------------------------------------------------------------- CLI


def main():
    ap = argparse.ArgumentParser(prog="jdctl", description="Lokale Steuerung für JDownloader 2")
    sp = ap.add_subparsers(dest="cmd", required=True)

    sp.add_parser("status", help="Überblick").set_defaults(fn=cmd_status)
    for c, h in (("start", "starten"), ("stop", "stoppen"), ("pause", "pausieren"), ("resume", "fortsetzen")):
        sp.add_parser(c, help=f"Downloads {h}").set_defaults(fn=cmd_control)

    states = "finished,running,failed,disabled,waiting,unfinished,all"
    d = sp.add_parser("dl", help="Downloadliste anzeigen/bearbeiten")
    dsp = d.add_subparsers(dest="action")
    dl_list = dsp.add_parser("ls", help="anzeigen (Standard)")
    for p in (d, dl_list):
        p.add_argument("-s", "--state", help=f"Filter, kommagetrennt: {states}")
        p.add_argument("--pkg", help="Regex auf Paketname")
        p.add_argument("--name", help="Regex auf Dateiname")
        p.add_argument("--host", help="Regex auf Hoster")
        p.add_argument("--lang", choices=list(LANG_LABEL), help="Sprache laut Dateiname")
        p.add_argument("-P", "--packages", action="store_true", help="nur Paketzeilen")
        p.add_argument("--json", action="store_true")
        p.set_defaults(fn=cmd_dl_list)
    for act, h in (("enable", "aktivieren"), ("disable", "deaktivieren"), ("rm", "entfernen"),
                   ("reset", "zurücksetzen"), ("force", "sofort starten")):
        x = dsp.add_parser(act, help=h)
        x.add_argument("-p", "--package", action="store_true", help="IDs sind Paket-IDs")
        x.add_argument("ids", nargs="+")
        x.set_defaults(fn=cmd_dl_action)

    g = sp.add_parser("lg", help="Linksammler anzeigen/bearbeiten")
    gsp = g.add_subparsers(dest="action")
    lg_list = gsp.add_parser("ls", help="anzeigen inkl. Plan (Standard)")
    for p in (g, lg_list):
        p.add_argument("--pkg", help="Regex auf Paketname")
        p.add_argument("--name", help="Regex auf Dateiname")
        p.add_argument("--json", action="store_true")
        p.set_defaults(fn=cmd_lg_list)
    x = gsp.add_parser("add", help="Links hinzufügen")
    x.add_argument("urls", nargs="+")
    x.add_argument("--pkg", help="Paketname")
    x.add_argument("--dir", help="Zielordner")
    x.add_argument("--push", action="store_true", help="nach dem Sammeln sofort pushen")
    x.add_argument("--single-episode", action="store_true", help="beim Push: ganzes Paket = eine Episode")
    x.add_argument("--json", action="store_true", help="neue Pakete/Links als JSON auf stdout (Meldungen auf stderr)")
    x.set_defaults(fn=cmd_lg_add)
    for act, h in (("enable", "aktivieren"), ("disable", "deaktivieren"), ("rm", "entfernen")):
        x = gsp.add_parser(act, help=h)
        x.add_argument("-p", "--package", action="store_true", help="IDs sind Paket-IDs")
        x.add_argument("ids", nargs="+")
        x.set_defaults(fn=cmd_lg_action)
    x = gsp.add_parser("rename", help="Paket umbenennen")
    x.add_argument("id")
    x.add_argument("name")
    x.set_defaults(fn=cmd_lg_action)
    x = gsp.add_parser("dir", help="Zielordner von Paketen setzen")
    x.add_argument("path")
    x.add_argument("ids", nargs="+")
    x.set_defaults(fn=cmd_lg_action)
    gsp.add_parser("clear", help="Linksammler leeren").set_defaults(fn=cmd_lg_action)
    x = gsp.add_parser("push", help="Dubletten filtern, Sprache wählen, in Downloads verschieben")
    x.add_argument("ids", nargs="*", help="Paket-IDs")
    x.add_argument("--all", action="store_true")
    x.add_argument("-n", "--dry-run", action="store_true", help="nur anzeigen")
    x.add_argument("--no-start", action="store_true", help="Downloads nicht starten")
    x.add_argument("--single-episode", action="store_true", help="ganzes Paket = eine Episode")
    x.set_defaults(fn=cmd_lg_push)

    w = sp.add_parser("watch", help="Failover prüfen (und ggf. autopush)")
    w.add_argument("--loop", type=int, metavar="SEK", help="dauerhaft alle SEK Sekunden")
    w.add_argument("-v", "--verbose", action="store_true")
    w.set_defaults(fn=cmd_watch)
    sp.add_parser("groups", help="überwachte Fallback-Gruppen").set_defaults(fn=cmd_groups)
    sp.add_parser("config", help=f"aktive Konfiguration ausgeben ({CONFIG_PATH})").set_defaults(fn=cmd_config)

    a = ap.parse_args()
    try:
        a.fn(a)
    except ApiError as e:
        sys.exit(str(e))
    except Busy as e:
        print(f"belegt: {e}", file=sys.stderr)
        sys.exit(EXIT_BUSY)


if __name__ == "__main__":
    main()
