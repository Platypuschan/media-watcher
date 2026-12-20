#!/usr/bin/env python3
"""Fail-fast process-group supervisor for the two unmodified entrypoints."""
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time


def build_contexts(env):
    runtime = Path(env.get('WATCH_RUNTIME_DIR', '/run/aw-bs-watch'))
    contexts = {}
    for name, port in (('aw', '8080'), ('bs', '8081')):
        prefix = name.upper()
        if env.get(prefix + '_ENABLED', '1') not in ('0', '1'):
            raise ValueError(prefix + '_ENABLED must be 0 or 1')
        if env.get(prefix + '_ENABLED', '1') == '0':
            continue
        foreign_prefix = 'BS_' if name == 'aw' else 'AW_'
        child = {key: value for key, value in env.items()
                 if not key.startswith((foreign_prefix, 'MYJDOWNLOADER_'))}
        child.update({
            prefix + '_WATCH_CONFIG': env.get(prefix + '_WATCH_CONFIG', f'/config/{name}/{name}-watch.json'),
            prefix + '_DATA_DIR': env.get(prefix + '_DATA_DIR', f'/data/{name}'),
            prefix + '_WEB_PORT': env.get(prefix + '_WEB_PORT', port),
            'JDCTL_CONFIG': env.get(prefix + '_JDCTL_CONFIG', f'/config/{name}/jdctl.json'),
            'JDCTL_STATE': env.get(prefix + '_JDCTL_STATE', f'/data/{name}/jdctl-state.json'),
            'JDCTL_SHARED_LOCK': env.get('JDCTL_SHARED_LOCK', '/output/.jdctl.lock'),
            'JDCTL_SINGLE_ACTIVE': '1',
            'TMPDIR': str(runtime / name),
        })
        contexts[name] = {'env': child, 'heartbeat': str(runtime / name / (name + '-watch.heartbeat'))}
    if not contexts:
        raise ValueError('at least one provider must be enabled')
    reserved = [(runtime / 'status.json').resolve(), (runtime / 'status.tmp').resolve()]
    reserved.extend((runtime / name / (name + '-watch.heartbeat')).resolve() for name in ('aw', 'bs'))
    seen_paths = list(reserved)
    ports = set()
    data_dirs = set()
    for name, context in contexts.items():
        child = context['env']
        prefix = name.upper()
        port = int(child[prefix + '_WEB_PORT'])
        if not 0 <= port <= 65535 or (port and port in ports):
            raise ValueError('invalid or colliding web ports')
        if port:
            ports.add(port)
        data = Path(child[prefix + '_DATA_DIR']).resolve()
        if data in data_dirs:
            raise ValueError('provider data directories must differ')
        data_dirs.add(data)
        lock = Path(child['JDCTL_SHARED_LOCK']).resolve()
        for path in reserved:
            if lock == path or (lock.exists() and path.exists() and os.path.samefile(lock, path)):
                raise ValueError('shared lock must not use a reserved runtime file')
        for key in (prefix + '_JDCTL_SHARED_LOCK',):
            if key in env and Path(env[key]).resolve() != lock:
                raise ValueError('provider lock overrides must use the shared lock')
        config = Path(child[prefix + '_WATCH_CONFIG'])
        db = str(data / (name + '-watch.db'))
        if config.exists():
            with config.open() as stream:
                saved = json.load(stream)
            if not isinstance(saved, dict):
                raise ValueError('watch config must be a JSON object')
            db = saved.get('db', f'/var/lib/{name}-watch/{name}-watch.db')
        for key in (prefix + '_DATA_DIR', prefix + '_WATCH_CONFIG', 'JDCTL_CONFIG', 'JDCTL_STATE', 'JDCTL_SHARED_LOCK', 'TMPDIR'):
            if not child[key] or not Path(child[key]).is_absolute():
                raise ValueError(key + ' must be a nonempty absolute path')
        if not isinstance(db, str) or not db:
            raise ValueError('db must be a nonempty path string')
        paths = [config, Path(child['JDCTL_CONFIG']), Path(child['JDCTL_STATE']), Path(db)]
        for path in paths:
            resolved = path.resolve()
            if resolved == lock:
                raise ValueError('shared lock must not overwrite provider files')
            for previous in seen_paths:
                if resolved == previous or (resolved.exists() and previous.exists() and os.path.samefile(resolved, previous)):
                    raise ValueError('config, state and database paths must be distinct')
            seen_paths.append(resolved)
    return contexts


def process_identity(pid):
    """Linux start ticks protect health checks against recycled PIDs."""
    fields = Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()
    if fields[0] == 'Z':
        raise ValueError('process is a zombie')
    return fields[19]


def write_status(path, status):
    status['updated_at'] = time.time()
    temporary = path.with_suffix('.tmp')
    with temporary.open('w') as stream:
        json.dump(status, stream)
        stream.write('\n')
    temporary.replace(path)


def stop_groups(processes, grace):
    # Never filter by Popen.poll(): a departed leader can leave live descendants.
    for sig in (signal.SIGTERM, signal.SIGKILL):
        for process in processes.values():
            try:
                os.killpg(process.pid, sig)
            except ProcessLookupError:
                pass
        if sig == signal.SIGTERM:
            deadline = time.monotonic() + grace
            while time.monotonic() < deadline:
                for process in processes.values():
                    process.poll()
                time.sleep(min(.05, max(0, deadline - time.monotonic())))
    for process in processes.values():
        process.wait(timeout=5)


def run(env=None, commands=None):
    env = dict(os.environ if env is None else env)
    contexts = build_contexts(env)
    grace = float(env.get('WATCH_STOP_GRACE', '10'))
    if not 0 <= grace <= 60:
        raise ValueError('WATCH_STOP_GRACE must be between 0 and 60 seconds')
    runtime = Path(env.get('WATCH_RUNTIME_DIR', '/run/aw-bs-watch'))
    runtime.mkdir(parents=True, exist_ok=True)
    status_path = runtime / 'status.json'
    processes = {}
    stopped = False

    def on_signal(_signum, _frame):
        nonlocal stopped
        stopped = True

    previous = {sig: signal.signal(sig, on_signal) for sig in (signal.SIGTERM, signal.SIGINT)}
    status = {'version': 1, 'supervisor_pid': os.getpid(),
              'supervisor_start_ticks': process_identity(os.getpid()),
              'started_at': time.time(), 'state': 'starting', 'providers': {}}
    result = 1
    try:
        for name, context in contexts.items():
            if stopped:
                break
            child = context['env']
            prefix = name.upper()
            for directory in (child['TMPDIR'], child[prefix + '_DATA_DIR'],
                              str(Path(child[prefix + '_WATCH_CONFIG']).parent),
                              str(Path(child['JDCTL_CONFIG']).parent),
                              str(Path(child['JDCTL_STATE']).parent),
                              str(Path(child['JDCTL_SHARED_LOCK']).parent)):
                Path(directory).mkdir(parents=True, exist_ok=True)
            heartbeat = Path(context['heartbeat'])
            heartbeat.unlink(missing_ok=True)
            started = time.time()
            command = commands[name] if commands is not None else ['/usr/local/bin/' + name + '-watch-entrypoint']
            process = subprocess.Popen(command, env=child, start_new_session=True)
            processes[name] = process
            status['providers'][name] = {'pid': process.pid, 'start_ticks': process_identity(process.pid),
                                         'started_at': started, 'heartbeat': str(heartbeat),
                                         'heartbeat_max_age': 600 if name == 'aw' else 1200}
        status['state'] = 'running'
        while not stopped:
            failed = [name for name, process in processes.items() if process.poll() is not None]
            if failed:
                status['failed_providers'] = failed
                break
            write_status(status_path, status)
            time.sleep(.1)
        result = 0 if stopped else 1
    finally:
        status['state'] = 'stopping'
        try:
            write_status(status_path, status)
        finally:
            try:
                stop_groups(processes, grace)
            finally:
                status['state'] = 'stopped'
                write_status(status_path, status)
                for sig, handler in previous.items():
                    signal.signal(sig, handler)
    return result


def main():
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args()
    try:
        return run()
    except (OSError, ValueError, TypeError, subprocess.SubprocessError) as error:
        print(f'[watch-supervisor] {error}', file=sys.stderr, flush=True)
        return 1


if __name__ == '__main__':
    sys.exit(main())
