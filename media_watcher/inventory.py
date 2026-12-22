"""Conservative, read-only library snapshot; no SQL, backend or network imports.

Only an exact media.target-compatible name with complete template identity may
be returned as present. A same-episode alternate (including known other-language
media) blocks: language upgrades/adoption of differently named media are policy
for the caller, not guesses made here. Caller must check database ownership and
invoke this before provider/JDownloader side effects.

Probe all configured canonical extensions, then list only the expected target
parent: inspect at most 2048 entries plus one overflow sentinel. Never recurse,
read video contents, create paths, move media, or modify job/config. Symlink files and intermediate directories are
not adopted (even internal aliases); a configured root alias itself is allowed.
Like any metadata snapshot, this is not an atomic lock against concurrent moves.
"""
import os
import re
import stat
from pathlib import Path
from string import Formatter


def _safe(text):
    return re.sub(r'\s+', ' ', re.sub(r'[\\/:*?"<>|\x00-\x1f]+', ' ', text or '')).strip(' .') or 'unbenannt'


def _fields(job):
    return dict(series=_safe(job['series']),
                handle=_safe(job['handle'] or ''.join(w[0] for w in job['series'].split()).upper()),
                slug=_safe(job['slug']), season=job['season'], episode=job['episode'],
                code=f"S{job['season']:02d}E{job['episode']:02d}",
                title=_safe(job['ep_title'])[:120] if job['ep_title'] else '',
                lang={'de': 'GerDub', 'de-sub': 'GerSub', 'en': 'EngDub', 'en-sub': 'EngSub'}.get(job['lang'], job['lang']))


def _candidate(job, cfg, ext):
    # Mirror media.target's pure rendering, without importing its SQL/HTTP module.
    fields = _fields(job)
    name = cfg['media_name'].format(**fields)
    name = re.sub(r'[-_ ]+(?=\.)|[-_ ]+$', '', re.sub('-{2,}', '-', name))
    parts = [_safe(p) for p in cfg['media_path'].format(**fields).split('/') if p.strip()]
    return Path(cfg['media_dir']).joinpath(*parts, _safe(name) + '.' + ext)


def _norm(text):
    return ''.join(char for char in text.casefold() if char.isalnum())


def _same_episode(name, job):
    match = re.search(r'(?<![a-z0-9])(?:s(\d+)e(\d+)|(\d+)x(\d+))(?![a-z0-9])', name, re.I)
    if not match:
        return False
    numbers = match.group(1, 2) if match[1] else match.group(3, 4)
    return (tuple(map(int, numbers)) == (job['season'], job['episode'])
            and _norm(name[:match.start()]) in {_norm(job['series']), _norm(_fields(job)['handle'])})


def _identity_fields(cfg):
    fields = set()
    for template in (cfg['media_path'], cfg['media_name']):
        for _, field, spec, conversion in Formatter().parse(template):
            if conversion is None and (not spec or
                    (field in {'season', 'episode'} and re.fullmatch(r'(?:0?[1-9][0-9]*)?d?', spec))):
                fields.add(field)
    if 'code' not in fields and {'season','episode'} <= fields:
        tokens=list(Formatter().parse(cfg['media_path']+'/'+cfg['media_name']))
        first=next(i for i,t in enumerate(tokens) if t[1]=='season')
        second=next(i for i,t in enumerate(tokens) if t[1]=='episode')
        lo,hi=sorted((first,second))
        separators=''.join(tokens[i][0] for i in range(lo+1,hi+1))
        if not re.search(r'[^0-9]',separators):
            fields.discard('season')  # 1+11 and 11+1 must not share a positive identity.
    return fields


def lookup_existing(job, cfg):
    """Return {'state': 'missing'}, {'state': 'present', 'path': str}, or
    {'state': 'blocked', 'reason': constant}. No configured root means missing.

    Block reasons: library_unavailable, invalid_layout, unsafe_path,
    canonical_invalid, canonical_conflict, layout_ambiguous, episode_conflict,
    inventory_limit. No raw filesystem errors or media contents are returned.
    """
    if not cfg.get('media_dir'):
        return {'state': 'missing'}
    try:
        extensions = cfg['video_extensions']
        if (not extensions or not isinstance(extensions, (list, tuple))
                or any(not isinstance(ext, str) or not re.fullmatch(r'[A-Za-z0-9]+', ext) for ext in extensions)):
            return {'state': 'blocked', 'reason': 'invalid_layout'}
        if not all(isinstance(cfg[key], str) for key in ('media_name', 'media_path')):
            return {'state': 'blocked', 'reason': 'invalid_layout'}
        return _lookup_existing(job, cfg)
    except (KeyError, ValueError, TypeError, IndexError, AttributeError):
        return {'state': 'blocked', 'reason': 'invalid_layout'}
    except OSError:
        return {'state': 'blocked', 'reason': 'library_unavailable'}


def _lookup_existing(job, cfg):
    root = Path(cfg['media_dir'])
    try:
        mode = root.stat().st_mode
        if not (stat.S_ISDIR(mode) and mode & 0o444 and mode & 0o111
                and os.access(root, os.R_OK | os.X_OK)):
            return {'state': 'blocked', 'reason': 'library_unavailable'}
    except OSError:
        return {'state': 'blocked', 'reason': 'library_unavailable'}
    rendered = cfg['media_path'].format(**_fields(job))
    if Path(rendered).is_absolute() or '..' in rendered.split('/'):
        return {'state': 'blocked', 'reason': 'unsafe_path'}
    found = []
    for ext in dict.fromkeys(cfg['video_extensions']):
        path = _candidate(job, cfg, ext)
        if not path.resolve().is_relative_to(root.resolve()):
            return {'state': 'blocked', 'reason': 'unsafe_path'}
        directory = root
        for component in path.relative_to(root).parts[:-1]:
            directory /= component
            try:
                mode = directory.lstat().st_mode
            except FileNotFoundError:
                break
            except OSError:
                return {'state': 'blocked', 'reason': 'library_unavailable'}
            if not (stat.S_ISDIR(mode) and mode & 0o444 and mode & 0o111
                    and os.access(directory, os.R_OK | os.X_OK)):
                return {'state': 'blocked', 'reason': 'library_unavailable'}
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        except OSError:
            return {'state': 'blocked', 'reason': 'canonical_invalid'}
        if not stat.S_ISREG(info.st_mode) or info.st_size <= 0:
            return {'state': 'blocked', 'reason': 'canonical_invalid'}
        found.append(path)
    try:
        with os.scandir(path.parent) as entries:
            for index, entry in enumerate(entries):
                if index >= 2048:
                    return {'state': 'blocked', 'reason': 'inventory_limit'}
                if (Path(entry.name).suffix.lstrip('.').lower() in cfg['video_extensions']
                        and Path(entry.path) not in found and _same_episode(Path(entry.name).stem, job)):
                    return {'state': 'blocked', 'reason': 'episode_conflict'}
    except FileNotFoundError:
        pass
    except OSError:
        return {'state': 'blocked', 'reason': 'library_unavailable'}
    if len(found) > 1:
        return {'state': 'blocked', 'reason': 'canonical_conflict'}
    if found:
        fields = _identity_fields(cfg)
        fields -= {key for key in ('series', 'slug') if not _norm(job[key] or '')}
        if not (fields & {'series', 'handle', 'slug'} and 'lang' in fields and job['lang']
                and ('code' in fields or {'season', 'episode'} <= fields)):
            return {'state': 'blocked', 'reason': 'layout_ambiguous'}
        return {'state': 'present', 'path': str(found[0])}
    return {'state': 'missing'}
