"""Video-only adoption and crash-recoverable media/Jellyfin processing."""
import errno
import json
import os
import re
import shutil
import urllib.error
import urllib.request
from . import db


def safe(text):
    return re.sub(r'\s+',' ',re.sub(r'[\\/:*?"<>|\x00-\x1f]+',' ',text or '')).strip(' .') or 'unbenannt'


def pick_video(links,cfg):
    videos = [l for l in links if os.path.splitext(l.get('name') or '')[1].lstrip('.').lower() in cfg['video_extensions']]
    return max(videos,key=lambda l:l.get('bytesTotal') or 0) if videos else None


def completed_path(link):
    """A finished API flag alone is not proof of an available media file."""
    name = link.get('name') or ''
    if link.get('saveTo'):
        if not name or os.path.basename(name) != name: return None
        path = os.path.join(link['saveTo'], name)
    else:
        path = link.get('file')
    try:
        return path if path and os.path.isfile(path) and os.path.getsize(path)>0 else None
    except OSError:
        return None


def episode_matches(j, link):
    """Opaque hoster names are allowed; explicit episode numbers must not disagree."""
    code = r'(?<![a-z0-9])(?:s(\d{1,4})e(\d{1,4})|(\d{1,4})x(\d{1,4}))(?!\d)'
    pairs = {(int(a or c),int(b or d)) for a,b,c,d in re.findall(code,link.get('name') or '',re.I)}
    return not pairs or pairs=={(j['season'],j['episode'])}


def manual_match(j,l,cfg):
    """Unowned history needs exact series/episode and explicit language evidence."""
    if not pick_video([l],cfg): return False
    if l.get('package') and l['package']==j['package']: return True
    if j['season']==0: return False
    compact = lambda s:re.sub('[^a-z0-9]+','',(s or '').lower())
    identities = {compact(j['series'])}
    if len(compact(j.get('handle')))>=4: identities.add(compact(j['handle']))
    code = rf"(?<![a-z0-9])(?:s0*{j['season']}e0*{j['episode']}|0*{j['season']}x0*{j['episode']})(?![0-9])"
    fields = [l.get('name') or '',l.get('package') or '']
    same_episode = any(compact(text[:match.start()]) in identities
                       for text in fields for match in re.finditer(code,text,re.I))
    if not same_episode: return False
    # Do not silently adopt a subtitle/different-language or unlabelled file.
    words = ' '+re.sub('[^a-z0-9]+',' ',' '.join(fields).lower()).strip()+' '
    labels = {'de':('gerdub','german dubbed','german dub'),
              'de-sub':('gersub','german subbed','german sub'),
              'en':('engdub','english dubbed','english dub'),
              'en-sub':('engsub','english subbed','english sub')}
    detected = {lang for lang,values in labels.items() if any(' '+v+' ' in words for v in values)}
    return detected=={j['lang']}


def target(j,cfg,ext):
    fields = dict(series=safe(j['series']),handle=safe(j['handle'] or ''.join(w[0] for w in j['series'].split()).upper()),
                  slug=safe(j['slug']),season=j['season'],episode=j['episode'],code=f"S{j['season']:02d}E{j['episode']:02d}",
                  title=safe(j['ep_title'])[:120] if j['ep_title'] else '',lang={'de':'GerDub','de-sub':'GerSub','en':'EngDub','en-sub':'EngSub'}.get(j['lang'],j['lang']))
    name = cfg['media_name'].format(**fields)
    name = re.sub(r'[-_ ]+(?=\.)|[-_ ]+$','',re.sub('-{2,}','-',name))
    sub = [safe(p) for p in cfg['media_path'].format(**fields).split('/') if p.strip()]
    return os.path.join(cfg['media_dir'],*sub,safe(name)+ext)


def move_file(src,dst):
    os.makedirs(os.path.dirname(dst),exist_ok=True)
    if os.path.exists(dst) and os.path.realpath(src)!=os.path.realpath(dst):
        raise OSError('Target exists; refusing to overwrite media')
    try: os.replace(src,dst)
    except OSError as exc:
        if exc.errno!=errno.EXDEV: raise
        tmp = os.path.join(os.path.dirname(dst),'.'+os.path.basename(dst)+'.mw-part')
        try:
            with open(src,'rb') as source, open(tmp,'wb') as out:
                shutil.copyfileobj(source,out); out.flush(); os.fsync(out.fileno())
            os.replace(tmp,dst)
            os.unlink(src)
        finally:
            if os.path.exists(tmp): os.unlink(tmp)


def sidecars(src,dst):
    folder = os.path.dirname(src); stem = os.path.splitext(os.path.basename(src))[0]
    for name in sorted(os.listdir(folder)) if os.path.isdir(folder) else []:
        base,ext = os.path.splitext(name)
        if ext.lower() in ('.srt','.ass','.ssa','.vtt','.sub') and (base==stem or base.startswith(stem+'.')):
            move_file(os.path.join(folder,name),os.path.splitext(dst)[0]+base[len(stem):]+ext)


def request(cfg,path,body=None):
    req = urllib.request.Request(cfg['jellyfin_url'].rstrip('/')+path,
        data=json.dumps(body).encode() if body is not None else None,
        headers={'Content-Type':'application/json','Authorization':f'MediaBrowser Token="{cfg["jellyfin_api_key"]}"'})
    try:
        with urllib.request.urlopen(req,timeout=15) as response:
            data = response.read(4*1024*1024)
    except urllib.error.HTTPError as error:
        error.close()
        raise OSError('Jellyfin HTTP request failed') from None
    return json.loads(data) if data else None


def mapped(path,cfg):
    root = os.path.normpath(cfg['media_dir'] or '')
    if cfg.get('jellyfin_media_dir') and (path==root or path.startswith(root+'/')):
        return cfg['jellyfin_media_dir'].rstrip('/')+path[len(root):]
    return path


def busy(cfg):
    for task in request(cfg,'/ScheduledTasks?isHidden=false') or []:
        if task.get('Key')=='RefreshLibrary' and task.get('State') not in (None,'Idle'): return True
    root = mapped(cfg['media_dir'],cfg).rstrip('/')
    for lib in request(cfg,'/Library/VirtualFolders') or []:
        if lib.get('RefreshStatus') in ('Active','Queued') and any(root==p.rstrip('/') or root.startswith(p.rstrip('/')+'/') or p.rstrip('/').startswith(root+'/') for p in lib.get('Locations',[])): return True
    return False


def notify(paths,cfg):
    libraries = request(cfg,'/Library/VirtualFolders') or []
    groups = {}
    for path in paths:
        p = mapped(path,cfg)
        lib,loc = next(((l,loc.rstrip('/')) for l in libraries for loc in l.get('Locations',[]) if p.startswith(loc.rstrip('/')+'/')),(None,None))
        key = lib.get('ItemId') if lib else None
        groups.setdefault(key,(lib,loc,[]))[2].append(p)
    for key,(lib,loc,items) in groups.items():
        if key:
            known = {i.get('Path','').rstrip('/') for i in (request(cfg,f'/Items?ParentId={key}&Recursive=true&IncludeItemTypes=Series&Fields=Path') or {}).get('Items',[])}
            roots = {loc+'/'+p[len(loc)+1:].split('/')[0] for p in items if '/' in p[len(loc)+1:]}
            if roots-known:
                request(cfg,f'/Items/{key}/Refresh?Recursive=true&MetadataRefreshMode=Default&ImageRefreshMode=Default&ReplaceAllMetadata=false&ReplaceAllImages=false',{})
                continue
        request(cfg,'/Library/Media/Updated',{'Updates':[{'Path':p,'UpdateType':'Created'} for p in items]})


def process(app):
    cfgs = app.get_settings(False)['providers']
    for provider,cfg in cfgs.items():
        if not cfg.get('media_dir'): continue
        on = bool(cfg.get('jellyfin_url') and cfg.get('jellyfin_api_key'))
        key = provider+':jellyfin_notified'; waitkey = provider+':media_wait_since'
        with app.connection() as c:
            meta = {r[0]:r[1] for r in c.execute('SELECT key,value FROM meta')}
        now = int(app.clock())
        if on:
            if now-float(meta.get(key) or 0)<cfg['jellyfin_settle_seconds']: continue
            try: waiting = busy(cfg)
            except Exception: waiting = True
            if waiting:
                since = float(meta.get(waitkey) or now)
                with app.connection() as c, db.transaction(c): c.execute('INSERT OR IGNORE INTO meta VALUES(?,?)',(waitkey,str(now)))
                if not cfg['jellyfin_max_wait_minutes'] or now-since<cfg['jellyfin_max_wait_minutes']*60: continue
        with app.connection() as c, db.transaction(c): c.execute('DELETE FROM meta WHERE key=?',(waitkey,))
        for j in app.list_jobs(provider,'done'):
            if not j['file'] or j['media_file']: continue
            source = j['file']
            try:
                if os.path.splitext(source)[1].lstrip('.').lower() not in cfg['video_extensions']:
                    folder = os.path.dirname(source)
                    videos = [os.path.join(folder,n) for n in os.listdir(folder) if os.path.splitext(n)[1].lstrip('.').lower() in cfg['video_extensions']]
                    if len(videos)!=1: continue
                    source = videos[0]
                dst = target(j,cfg,os.path.splitext(source)[1])
                with app._activity('moving',provider_id=provider,job_id=j['id'],series_title=j['series'],season=j['season'],episode=j['episode'],lang=j['lang']):
                    if os.path.exists(source): sidecars(source,dst); move_file(source,dst)
                    elif not os.path.isfile(dst): raise OSError('Source media missing')
                with app.connection() as c, db.transaction(c):
                    changed = c.execute('UPDATE jobs SET file=?,media_file=?,move_error=NULL WHERE id=? AND status=\'done\' AND file=? AND media_file IS NULL',(source,dst,j['id'],j['file'])).rowcount
                    if changed and on: c.execute('INSERT OR IGNORE INTO jellyfin_pending VALUES(?)',(dst,))
            except (OSError,ValueError,KeyError,IndexError):
                with app.connection() as c, db.transaction(c): c.execute("UPDATE jobs SET move_error='Media move failed; inspect paths and permissions' WHERE id=?",(j['id'],))
        if on:
            root = os.path.normpath(cfg['media_dir'])
            with app.connection() as c: paths = [r[0] for r in c.execute('SELECT path FROM jellyfin_pending') if r[0]==root or r[0].startswith(root+'/')]
            if not paths: continue
            try:
                with app._activity('notifying',provider_id=provider): notify(paths,cfg)
            except Exception: pass
            else:
                with app.connection() as c, db.transaction(c): c.executemany('DELETE FROM jellyfin_pending WHERE path=?',[(p,) for p in paths])
            with app.connection() as c, db.transaction(c): c.execute('INSERT OR REPLACE INTO meta VALUES(?,?)',(key,str(now)))
