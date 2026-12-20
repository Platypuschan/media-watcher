#!/usr/bin/env python3
"""Verify exact provider snapshots before building the optional combined image."""
import argparse
import hashlib
import json
from pathlib import Path
import re


def verify(root):
    root = Path(root).resolve()
    lock = json.loads((root / 'combined/sources.lock.json').read_text())
    if lock.get('schema') != 1 or set(lock.get('sources', {})) != {'aw', 'bs'}:
        raise ValueError('unsupported combined source lock')
    for provider, info in lock['sources'].items():
        if not re.fullmatch(r'[0-9a-f]{40}', info.get('commit', '')):
            raise ValueError(f'{provider}: exact commit required')
        prefix = root if provider == 'aw' else root / 'combined/vendor/bs-watch'
        if not info.get('files'):
            raise ValueError(f'{provider}: empty file manifest')
        for name, expected in info['files'].items():
            path = prefix / name
            if Path(name).is_absolute() or '..' in Path(name).parts or not path.resolve().is_relative_to(prefix.resolve()):
                raise ValueError(f'{provider}: invalid source path {name}')
            actual = hashlib.sha256(path.read_bytes()).hexdigest()
            if actual != expected:
                raise ValueError(f'{provider}: source hash mismatch: {name}')
    for shared in ('jdctl.py', 'jd-add'):
        if (root / 'jdctl' / shared).read_bytes() != (root / 'combined/vendor/bs-watch/jdctl' / shared).read_bytes():
            raise ValueError(f'shared helper differs: {shared}')
    return lock


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, default=Path(__file__).resolve().parents[1])
    args = parser.parse_args()
    lock = verify(args.root)
    for provider, info in lock['sources'].items():
        print(f'{provider}: {info["commit"]}, {len(info["files"])} files verified')


if __name__ == '__main__':
    main()
