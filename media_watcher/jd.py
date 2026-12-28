"""Bounded stdlib client for JDownloader's deprecated local HTTP API.

Interface used by services and test transports: snapshot(), add(urls,package,token,
download_dir=None), set_enabled(uuids,enabled), remove(uuids), start().
An add timeout is deliberately ambiguous; the service persists its token first.
Optional: controller_state() (global RUNNING/PAUSE/STOPPED/IDLE; raise when unknown),
remove_links(links) (list-aware removal). add() raises NotSent only for a connection refused
before addLinks was delivered (definitive); every later failure stays ambiguous.
"""
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # A redirect can occur after a mutating API request was applied. Never
        # let a refused redirect hop masquerade as an unsent original request.
        return None


class ApiError(RuntimeError):
    pass


class ConnectionRefused(ApiError):
    """TCP connect was refused: the request never reached JDownloader."""


class NotSent(ApiError):
    """Definitive: the addLinks request was never delivered, so no token exists."""


def auxiliary(link):
    return os.path.splitext(link.get('name') or '')[1].lower() in {'.srt','.ass','.ssa','.vtt','.sub','.nfo','.jpg','.png','.txt'}


class JDClient:
    def __init__(self, base_url, timeout=15, collect_timeout=30, poll_interval=0.5, host_order=None):
        self.base_url = base_url.rstrip('/')
        self.host_order = list(host_order or [])
        self.timeout = max(0.1,min(float(timeout),30))
        self.collect_timeout = max(0.1,min(float(collect_timeout),120))
        self.poll_interval = max(0.01,float(poll_interval))
        self.opener = urllib.request.build_opener(_NoRedirect())

    def api(self,path,*params):
        query = '&'.join(urllib.parse.quote(json.dumps(p,separators=(',',':')),safe='') for p in params)
        url = self.base_url+'/'+path+('?' + query if query else '')
        try:
            with self.opener.open(url,timeout=self.timeout) as response:
                body = response.read(8*1024*1024+1)
                if len(body)>8*1024*1024: raise ApiError('JD response too large')
            value = json.loads(body) if body else None
        except urllib.error.HTTPError as error:
            error.close()
            raise ApiError('JDownloader HTTP request failed') from None
        except (OSError,ValueError,urllib.error.URLError) as error:
            if isinstance(getattr(error,'reason',error),ConnectionRefusedError): raise ConnectionRefused('JDownloader connection refused') from None
            # Never include URL, external body, or credentials in surfaced errors.
            raise ApiError('JDownloader request failed') from None
        if isinstance(value,dict) and 'data' in value: return value['data']
        if isinstance(value,dict) and 'type' in value and 'src' in value: raise ApiError('JDownloader API rejected request')
        return value

    def _links(self,grabber=False):
        prefix = 'linkgrabberv2' if grabber else 'downloadsV2'
        packages = self.api(prefix+'/queryPackages',{k:True for k in ('saveTo','comment','name','childCount')}) or []
        raw = self.api(prefix+'/queryLinks',{k:True for k in ('bytesLoaded','bytesTotal','enabled','finished','running','skipped','status','url','host','speed','eta','extractionStatus','comment','packageUUID')}) or []
        if not isinstance(raw,list) or not isinstance(packages,list): raise ApiError('Invalid JD snapshot')
        byid = {p['uuid']:p for p in packages}
        links = []
        for item in raw:
            l = dict(item); pkg = byid.get(l.get('packageUUID'),{})
            # Both native queryLinks endpoints omit requested false booleans.
            # Preserve explicit true/false; missing enabled is disabled, not busy.
            for field in ('enabled','finished','running','skipped'):
                if field in l and type(l[field]) is not bool:
                    raise ApiError('Invalid JD boolean flag')
            l.setdefault('enabled',False)
            l['package'] = pkg.get('name',l.get('package'))
            l['saveTo'] = l.get('saveTo') or pkg.get('saveTo')
            l['comment'] = l.get('comment') or pkg.get('comment')
            l['_grabber'] = grabber
            links.append(l)
        return links

    def snapshot(self):
        # Includes linkgrabber tokens so a crash after addLinks is recoverable.
        return self._links()+self._links(True)

    def add(self,urls,package,token,download_dir=None):
        opts = {'links':'\n'.join(urls),'packageName':package,'comment':token,'autostart':False}
        if download_dir: opts['destinationFolder']=download_dir
        try: self.api('linkgrabberv2/addLinks',opts)
        except ConnectionRefused: raise NotSent('JDownloader refused the connection before addLinks was sent') from None
        end = time.monotonic()+self.collect_timeout
        while time.monotonic()<end:
            collecting = self.api('linkgrabberv2/isCollecting')
            found = [l for l in self._links(True) if token in str(l.get('package') or '') or token in str(l.get('comment') or '')]
            if found and not collecting:
                return self.activate(found)
            time.sleep(self.poll_interval)
        raise ApiError('JD link collection incomplete; token reconciliation required')

    def activate(self,links):
        """Idempotently push an observed token from linkgrabber after restart."""
        order = [h.lower() for h in self.host_order]
        def rank(link):
            host = (link.get('host') or '').lower()
            return (auxiliary(link), {'ONLINE':0,'OFFLINE':2}.get(link.get('availability'),1),
                    next((i for i,h in enumerate(order) if h in host),len(order)))
        grabbed = sorted((l for l in links if l.get('_grabber')),key=rank)
        if not grabbed: return links
        ids = [l['uuid'] for l in grabbed]
        enabled = [ids[0]]+[l['uuid'] for l in grabbed[1:] if auxiliary(l)]
        self.api('linkgrabberv2/setEnabled',False,ids,[])
        self.api('linkgrabberv2/setEnabled',True,enabled,[])
        self.api('linkgrabberv2/moveToDownloadlist',ids,[])
        self.start()
        for l in grabbed: l['enabled']=l['uuid'] in enabled; l['_grabber']=False
        return grabbed+[l for l in links if l not in grabbed]

    def park(self,links):
        """Move late linkgrabber arrivals to the download list without starting them: fallback mirrors.
        Subtitles and other side files stay enabled, like in activate()."""
        ids = [l['uuid'] for l in links]
        self.api('linkgrabberv2/setEnabled',False,ids,[])
        side = [l['uuid'] for l in links if auxiliary(l)]
        if side: self.api('linkgrabberv2/setEnabled',True,side,[])
        self.api('linkgrabberv2/moveToDownloadlist',ids,[])

    def set_enabled(self,uuids,enabled):
        return self.api('downloadsV2/setEnabled',bool(enabled),list(uuids),[])

    def remove(self,uuids):
        return self.api('downloadsV2/removeLinks',list(uuids),[])

    def remove_links(self,links):
        """Remove observed links from the list they were observed in (linkgrabber vs downloads)."""
        grabber = [l['uuid'] for l in links if l.get('_grabber')]
        downloads = [l['uuid'] for l in links if not l.get('_grabber')]
        if grabber: self.api('linkgrabberv2/removeLinks',grabber,[])
        if downloads: self.remove(downloads)

    def controller_state(self):
        """Global download controller state: RUNNING, PAUSE, STOPPED, IDLE, ...; raises when unknown."""
        state = self.api('downloadcontroller/getCurrentState')
        if not isinstance(state,str) or not state: raise ApiError('Unknown JD controller state')
        return state.upper()

    def start(self):
        return self.api('downloadcontroller/start')


HTTPClient = JDClient
