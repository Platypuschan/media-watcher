"""One validated configuration with explicit administrator override tracking."""
import copy
import json
import math
import os

PROVIDER_DEFAULTS = dict(languages=['de','de-sub'], host_order=[], request_delay=1.5,
    media_dir=None, retry_minutes=120, max_attempts=3, max_rounds=4, defer_hours=48,
    max_job_minutes=240, problem_minutes=1, stall_minutes=3, max_link_minutes=120,
    failed_grace_minutes=20, video_extensions=['mkv','mp4','avi','m4v','mov','wmv','webm','flv','ts','mpg','mpeg'],
    download_dir=None, hosters_per_try=0, upgrade_language=False, resolve_redirects=True,
    media_path='{series}/Season {season:02d}', media_name='{handle}-{code}-{title}.{lang}',
    jellyfin_url=None, jellyfin_api_key=None, jellyfin_media_dir=None,
    jellyfin_settle_seconds=90, jellyfin_max_wait_minutes=30)
DEFAULTS = dict(db='/data/media-watcher.db', jd_api='http://jdownloader:3128', jd_web='http://jdownloader:5800',
    host='0.0.0.0',port=8080,web_user='',web_password='',web_api_key='',queue_interval=15,scan_interval=21600,
    media_interval=15,runtime_dir='/run/media-watcher', queue_task_timeout_seconds=600,
    scan_task_timeout_seconds=21600, media_task_timeout_seconds=21600)
PROVIDER_KEYS = set(PROVIDER_DEFAULTS) | {'base_url','user_agent'}
GLOBAL_KEYS = {'jd_api','jd_web','web_user','web_password','web_api_key','queue_interval','scan_interval','media_interval',
               'jellyfin_url','jellyfin_api_key','jellyfin_media_dir','jellyfin_settle_seconds','jellyfin_max_wait_minutes'}
SECRETS = {'web_password','web_api_key','jellyfin_api_key','password','api_key','token'}


def check_api_key(key):
    """Empty means disabled. A set key must be long and header-safe; a leftover placeholder must not work."""
    if key and (len(key) < 32 or not all('!' <= ch <= '~' for ch in key)):
        raise ValueError('MW_API_KEY must be at least 32 printable ASCII characters without spaces')


def validate(values, provider=False, administrative=True):
    allowed = PROVIDER_KEYS if provider else (GLOBAL_KEYS if administrative else set(DEFAULTS))
    if not isinstance(values, dict) or set(values) - allowed:
        raise ValueError('Unknown or forbidden configuration setting')
    for key, value in values.items():
        if key in {'languages','host_order','video_extensions'}:
            if not isinstance(value, list) or not all(isinstance(v,str) and v for v in value):
                raise ValueError('Expected a string list')
            if key == 'languages' and (not value or set(value)-{'de','de-sub','en','en-sub'}):
                raise ValueError('Unsupported language')
        elif key.endswith(('minutes','hours','seconds','interval')) or key in {'request_delay','max_attempts','max_rounds','hosters_per_try','port'}:
            if isinstance(value,bool) or not isinstance(value,(int,float)) or not math.isfinite(value) or value < 0:
                raise ValueError('Expected finite nonnegative numeric setting')
            if key in {'max_attempts','max_rounds','hosters_per_try','port'} and not isinstance(value,int):
                raise ValueError('Expected integer setting')
            if (key in {'max_attempts','max_rounds','port'} or key.endswith('_task_timeout_seconds')) and value <= 0:
                raise ValueError('Expected positive numeric setting')
        elif key in {'upgrade_language','resolve_redirects'}:
            if not isinstance(value,bool):
                raise ValueError('Expected boolean setting')
        elif value is not None and not isinstance(value,str):
            raise ValueError('Expected text setting')


def load(env=None):
    env = os.environ if env is None else env
    cfg = copy.deepcopy(DEFAULTS)
    cfg['providers'] = {p: dict(copy.deepcopy(PROVIDER_DEFAULTS),base_url=url) for p,url in [('aw','https://aniworld.to'),('bs','https://burningseries.ac')]}
    cfg['providers']['bs'].update(languages=['de'],max_attempts=4,retry_minutes=30)
    explicit = {'global':[], 'aw':[], 'bs':[]}
    try:
        with open(env.get('MW_CONFIG','/config/media-watcher.json')) as f:
            data = json.load(f)
    except FileNotFoundError:
        data = {}
    if not isinstance(data,dict) or set(data)-set(DEFAULTS)-{'providers'}:
        raise ValueError('Invalid main configuration')
    base = {k:v for k,v in data.items() if k != 'providers'}
    validate(base,administrative=False)
    cfg.update(base)
    explicit['global'].extend(base)
    for provider, values in data.get('providers',{}).items():
        if provider not in cfg['providers']:
            raise ValueError('Unknown provider')
        validate(values,provider=True)
        cfg['providers'][provider].update(values)
        explicit[provider].extend(values)
    mapping = {'DB':'db','JD_API':'jd_api','JD_WEB':'jd_web','WEB_HOST':'host','WEB_PORT':'port','WEB_USER':'web_user','WEB_PASSWORD':'web_password','API_KEY':'web_api_key','QUEUE_INTERVAL':'queue_interval','SCAN_INTERVAL':'scan_interval','MEDIA_INTERVAL':'media_interval','RUNTIME_DIR':'runtime_dir'}
    for suffix,key in mapping.items():
        if 'MW_'+suffix in env:
            value = env['MW_'+suffix]
            cfg[key] = int(value) if isinstance(DEFAULTS[key],int) else value
            explicit['global'].append(key)
    if 'MW_WEB_UI' in env:
        if env['MW_WEB_UI'].strip().lower() not in ('0','1','true','false','yes','no','on','off'):
            raise ValueError('MW_WEB_UI must be a boolean')
        cfg['web_ui'] = env['MW_WEB_UI'].strip().lower() in ('1','true','yes','on')
    else:
        cfg['web_ui'] = True
    for p in ('aw','bs'):
        if 'MW_'+p.upper()+'_MEDIA_DIR' in env:
            cfg['providers'][p]['media_dir'] = env['MW_'+p.upper()+'_MEDIA_DIR']
            explicit[p].append('media_dir')
    validate({k:v for k,v in cfg.items() if k in DEFAULTS},administrative=False)
    if bool(cfg['web_user']) != bool(cfg['web_password']):
        raise ValueError('Both web credentials are required')
    check_api_key(cfg['web_api_key'])
    cfg['_explicit'] = explicit
    return cfg


def redact(value):
    if isinstance(value,dict):
        return {k: ('***' if k in SECRETS and v else redact(v)) for k,v in value.items() if not k.startswith('_')}
    if isinstance(value,list):
        return [redact(v) for v in value]
    return value
