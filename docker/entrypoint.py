#!/usr/bin/env python3
"""Startprozess des aw-watch-Containers.

Legt beim ersten Start /config/jdctl.json und /config/aw-watch.json an, wartet, bis die JDownloader-API antwortet,
und führt dann zwei Schleifen aus:
  - `jdctl watch` alle JDCTL_WATCH_INTERVAL Sekunden (Failover zwischen Hostern, Standard 60)
  - `aw-watch run --no-scan` alle AW_QUEUE_INTERVAL Sekunden (Standard 60): fertige Folgen abhaken und die
    nächste übergeben, sobald die vorige abgeschlossen ist; alle AW_SCAN_INTERVAL Sekunden (Standard 21600 = 6 h)
    stattdessen ein vollständiger `aw-watch run` mit Scan der Seite. 0 = aus.
Unabhängig davon und ohne auf JDownloader zu warten: `aw-watch media` alle AW_MEDIA_INTERVAL Sekunden (Standard 15,
0 = im `aw-watch run` wie bisher) verschiebt fertige Folgen in den Medienordner, sobald Jellyfin frei ist.
Die Weboberfläche (`aw-watch-web`, Port AW_WEB_PORT, Standard 8080, 0 = aus) startet sofort, schon vor JDownloader.
Jeder Lauf ist ein eigener Prozess; ein Fehler beendet nur diesen Lauf, nicht den Container.
"""
import json
import os
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

JDCTL_CONFIG = os.environ.get("JDCTL_CONFIG", "/config/jdctl.json")
AW_WATCH_CONFIG = os.environ.get("AW_WATCH_CONFIG", "/config/aw-watch.json")
DATA_DIR = os.environ.get("AW_DATA_DIR", "/data")
HEARTBEAT = os.path.join(os.environ.get("TMPDIR", "/tmp"), "aw-watch.heartbeat")
STOP = threading.Event()
RUNNING = {}


def log(msg):
    print(f"[entrypoint] {msg}", flush=True)


def heartbeat():
    try:
        with open(HEARTBEAT, "w") as f:
            f.write(str(int(time.time())))
    except OSError:
        pass


def default_config(cmd, env_var):
    """Standardkonfiguration des Werkzeugs (`<cmd> config` ohne Konfigurationsdatei)."""
    env = dict(os.environ, **{env_var: os.devnull})
    return json.loads(subprocess.run([cmd, "config"], env=env, check=True, capture_output=True, text=True).stdout)


def ensure_config(path, overrides, defaults_from=None):
    """Konfigurationsdatei anlegen, falls sie fehlt.

    defaults_from=(cmd, env_var): alle Standardwerte mit hineinschreiben; sonst nur `overrides`, damit spätere
    Änderungen der Standardwerte im Image wirksam werden (`aw-watch config` zeigt die wirksamen Werte)."""
    if os.path.exists(path):
        return
    cfg = default_config(*defaults_from) if defaults_from else {}
    cfg.update(overrides)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(cfg, f, indent=2, ensure_ascii=False)
        f.write("\n")
    os.replace(tmp, path)
    log(f"{path} angelegt")


def check_writable(path):
    os.makedirs(path, exist_ok=True)
    if not os.access(path, os.W_OK):
        sys.exit(f"[entrypoint] {path} ist für UID {os.getuid()} nicht beschreibbar – Besitzer des Datasets prüfen "
                 f"(TrueNAS: apps, 568)")


def jd_api():
    try:
        with open(JDCTL_CONFIG) as f:
            return json.load(f).get("api") or "http://jdownloader:3128"
    except (OSError, ValueError):
        return os.environ.get("JD_API", "http://jdownloader:3128")


def jd_reachable(api, timeout=5):
    try:
        with urllib.request.urlopen(api.rstrip("/") + "/jd/version", timeout=timeout) as r:
            return r.status == 200
    except (urllib.error.URLError, OSError, ValueError):
        return False


def wait_for_jd(api, poll=5, report=60):
    """Blockiert, bis die API antwortet (oder der Container gestoppt wird). Liefert True, wenn erreichbar."""
    started = last_report = time.time()
    log(f"warte auf JDownloader ({api}) …")
    while not STOP.is_set():
        if jd_reachable(api):
            log(f"JDownloader erreichbar nach {int(time.time() - started)} s")
            return True
        heartbeat()                      # Warten ist kein Hänger – Healthcheck bleibt grün
        if time.time() - last_report >= report:
            log(f"JDownloader noch nicht erreichbar ({int(time.time() - started)} s) – warte weiter")
            last_report = time.time()
        STOP.wait(poll)
    return False


def intervals(env=os.environ):
    """(queue_iv, scan_iv) aus der Umgebung. AW_WATCH_INTERVAL (frühere Variable) gilt als Scan-Abstand."""
    queue_iv = int(env.get("AW_QUEUE_INTERVAL", "60"))
    if "AW_SCAN_INTERVAL" in env:
        scan_iv = int(env["AW_SCAN_INTERVAL"])
    elif "AW_WATCH_INTERVAL" in env:
        scan_iv = int(env["AW_WATCH_INTERVAL"])
        if scan_iv == 0:                 # bisher: 0 = aw-watch ganz aus
            queue_iv = 0
    else:
        scan_iv = 21600
    return queue_iv, scan_iv


def queue_cmd(media_loop=False):
    """Prüfen/Übergeben im kurzen Takt – nie mit Scan, damit ein langer Scan Downloads nicht aufhält."""
    return ["aw-watch", "run", "--no-scan"] + (["--no-media"] if media_loop else [])


def scan_cmd():
    """Scan der Seite als eigene Schleife: gibt die Datenbanksperre zwischen den Serien frei."""
    return ["aw-watch", "run", "--no-check", "--no-queue", "--no-media"]


def loop(name, argv, interval, timeout):
    while not STOP.is_set():
        started = time.time()
        cmd = argv() if callable(argv) else argv
        try:
            p = subprocess.Popen(cmd)
            RUNNING[name] = p
            try:
                rc = p.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                p.kill()
                rc = p.wait()
                log(f"{name}: nach {timeout} s abgebrochen")
            if rc not in (0, None) and not STOP.is_set():
                log(f"{name}: Exit-Code {rc}")
        except OSError as e:
            log(f"{name}: {e}")
        finally:
            RUNNING.pop(name, None)
        heartbeat()
        STOP.wait(max(1, interval - (time.time() - started)))


def stop(signum, _frame):
    log(f"Signal {signum} – beende")
    STOP.set()
    for p in list(RUNNING.values()):
        try:
            p.terminate()
        except OSError:
            pass


def main():
    check_writable(os.path.dirname(JDCTL_CONFIG) or ".")
    check_writable(DATA_DIR)
    ensure_config(JDCTL_CONFIG, {"api": os.environ.get("JD_API", "http://jdownloader:3128")},
                  defaults_from=("jdctl", "JDCTL_CONFIG"))
    ensure_config(AW_WATCH_CONFIG, {"db": os.path.join(DATA_DIR, "aw-watch.db")})

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    watch_iv = int(os.environ.get("JDCTL_WATCH_INTERVAL", "60"))
    queue_iv, scan_iv = intervals()
    media_iv = int(os.environ.get("AW_MEDIA_INTERVAL", "15")) if queue_iv > 0 else 0
    log(f"jdctl watch alle {watch_iv} s; aw-watch: " +
        (f"Prüfen/Übergeben alle {queue_iv} s, Scan der Seite " + (f"alle {scan_iv} s" if scan_iv > 0 else "aus")
         + (f", Medienordner alle {media_iv} s" if media_iv > 0 else "") if queue_iv > 0 else "aus"))
    threads = []

    def start(*args):
        threads.append(threading.Thread(target=loop, args=args))
        threads[-1].start()

    if int(os.environ.get("AW_WEB_PORT", "8080")) > 0:
        start("aw-watch-web", ["aw-watch-web"], 10, None)     # Dauerprozess, nach einem Absturz neu gestartet
    if media_iv > 0:
        # Verschieben braucht JDownloader nicht; ein langer Kopiervorgang darf dauern
        start("aw-watch media", ["aw-watch", "media"], media_iv, 7200)
    if wait_for_jd(jd_api()):
        start("jdctl watch", ["jdctl", "watch"], watch_iv, 300)
        if queue_iv > 0:
            start("aw-watch run", queue_cmd(media_iv > 0), queue_iv, 3600)
            if scan_iv > 0:
                start("aw-watch scan", scan_cmd(), scan_iv, 4 * 3600)
    while any(t.is_alive() for t in threads):
        for t in threads:
            t.join(timeout=1)


if __name__ == "__main__":
    main()
