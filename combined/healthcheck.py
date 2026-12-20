#!/usr/bin/env python3
"""Check every enabled provider, not JDownloader availability."""
import json
import math
import os
from pathlib import Path
import sys
import time


def require(condition, message):
    if not condition:
        raise ValueError(message)


def identity_matches(pid, expected):
    require(isinstance(pid, int) and pid > 0, 'invalid process PID')
    try:
        fields = Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()
    except OSError as error:
        raise ValueError('process not alive') from error
    require(fields[0] != 'Z' and fields[19] == expected, 'dead or recycled process PID')


def check(env=None, now=None):
    env = os.environ if env is None else env
    supplied_now = now
    clock_started = time.monotonic()
    runtime = Path(env.get('WATCH_RUNTIME_DIR', '/run/aw-bs-watch'))
    with (runtime / 'status.json').open() as stream:
        status = json.load(stream)
    now = time.time() if supplied_now is None else supplied_now
    enabled = set()
    for name in ('aw', 'bs'):
        flag = env.get(name.upper() + '_ENABLED', '1')
        require(flag in ('0', '1'), 'enabled flag must be 0 or 1')
        if flag == '1':
            enabled.add(name)
    require(bool(enabled), 'no enabled providers')
    require(status['version'] == 1 and status['state'] == 'running', 'supervisor not running')
    require(set(status['providers']) == enabled, 'enabled provider set mismatch')
    require(0 <= now - status['updated_at'] <= 10, 'supervisor status stale or future-dated')
    require(0 <= now - status['started_at'], 'supervisor startup in future')
    identity_matches(status['supervisor_pid'], status['supervisor_start_ticks'])
    grace = float(env.get('WATCH_STARTUP_GRACE', '30'))
    require(math.isfinite(grace) and 0 <= grace <= 60, 'startup grace must be 0..60 seconds')
    for name in sorted(enabled):
        provider = status['providers'][name]
        identity_matches(provider['pid'], provider['start_ticks'])
        require(status['started_at'] <= provider['started_at'] <= now, name + ': invalid startup time')
        path = runtime / name / (name + '-watch.heartbeat')
        require(str(path) == provider['heartbeat'], name + ': unexpected heartbeat path')
        max_age = 600 if name == 'aw' else 1200
        require(provider['heartbeat_max_age'] == max_age, name + ': unexpected heartbeat limit')
        try:
            # Entrypoints truncate then write, without atomic rename. Retry only
            # an empty in-flight write, bounded to 100ms; corruption stays fatal.
            for attempt in range(6):
                stat = path.stat()
                text = path.read_text().strip()
                if text or attempt == 5:
                    stamp = int(text)
                    break
                time.sleep(.02)
        except FileNotFoundError:
            require(now - provider['started_at'] <= grace, name + ': heartbeat missing after startup grace')
            continue
        current = time.time() if supplied_now is None else now + time.monotonic() - clock_started
        require(provider['started_at'] <= stat.st_mtime <= current, name + ': heartbeat predates this service')
        require(int(provider['started_at']) <= stamp <= current, name + ': invalid heartbeat timestamp')
        require(current - stamp <= max_age and current - stat.st_mtime <= max_age, name + ': heartbeat stale')


def main():
    try:
        check()
    except (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError) as error:
        print(f'[watch-healthcheck] {error}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
