#!/usr/bin/env python3
"""Run on the NethServer 8 node as root: route https://<organizr-host>/jd to media-watcher's JDownloader proxy.

Usage: ns8-jd-route.py <organizr-host> <media-watcher-url> <lan-cidr> [--remove]
  e.g. ns8-jd-route.py organizr.example.org http://10.0.0.5:8080 10.0.0.0/24

Traefik asks Organizr whether the visitor is logged in (forwardAuth, group 1 = admins/co-admins) and only then
adds the media-watcher API key. Nothing else needs a password.

The route shares its host name with Organizr. It is therefore created
- as an automatic route (user_created false): the cluster-admin UI then offers no "Delete". Deleting there would
  purge the Let's Encrypt certificate of the whole host, Organizr included;
- without its own certificate request: Traefik serves the certificate of the Organizr route, and switching
  certificates on this route can never purge it.
NethServer restores only manual routes from backups, so run this script again after a restore or a move.
"""
import getpass
import json
import subprocess
import sys

NAME = 'media-watcher-jd'


def api(module, action, data):
    out = subprocess.run(['api-cli', 'run', action, '--agent', 'module/' + module, '--data', json.dumps(data)],
                         check=True, capture_output=True, text=True).stdout
    return json.loads(out) if out.strip() else None


def find_organizr(host):
    """Return (traefik module, organizr route) for the host."""
    for number in range(1, 10):
        module = 'traefik%d' % number
        try:
            routes = api(module, 'list-routes', {'expand_list': True})
        except (subprocess.CalledProcessError, ValueError):
            continue
        for route in routes or []:
            if route.get('host') == host and not route.get('path'):
                return module, route
    sys.exit('Keine Traefik-Route für %s gefunden. Nichts geändert.' % host)


def main():
    args = [a for a in sys.argv[1:] if a != '--remove']
    if len(args) != 3:
        sys.exit('Aufruf: ns8-jd-route.py <organizr-host> <media-watcher-url> <lan-netz> [--remove]')
    host, backend, lan = args
    module, organizr = find_organizr(host)
    if '--remove' in sys.argv:
        api(module, 'delete-route', {'instance': NAME})
        print('Route entfernt.')
        return
    key = getpass.getpass('MW_API_KEY aus dem media-watcher-Stack (Eingabe bleibt unsichtbar): ').strip()
    if len(key) < 32 or any(not '!' <= c <= '~' for c in key):
        sys.exit('Der Key muss mindestens 32 Zeichen ohne Leerzeichen haben. Nichts geändert.')
    auth = organizr['url'].rstrip('/') + '/api/v2/auth?group=1'
    try:
        # Start clean (an older manual flag would survive set-route). No certificate cleanup: see above.
        api(module, 'delete-route', {'instance': NAME})
        api(module, 'set-route', {
            'instance': NAME, 'url': backend, 'host': host, 'path': '/jd', 'user_created': False,
            'lets_encrypt': False, 'http2https': organizr.get('http2https', True),
            'ip_allowlist': [lan], 'forward_auth': {'address': auth},
            'headers': {'request': {'Authorization': 'Bearer ' + key}},
        })
        stored = api(module, 'get-route', {'instance': NAME}) or {}
    except subprocess.CalledProcessError:
        stored = {}
    # Fail closed: a route that injects the key without the Organizr check must never stay active.
    if (stored.get('forward_auth') or {}).get('address') != auth:
        try:
            api(module, 'delete-route', {'instance': NAME})
        except subprocess.CalledProcessError:
            sys.exit('FEHLER: Route ohne Anmeldeprüfung möglich und nicht löschbar. Unter "HTTP-Routen" %s löschen!' % NAME)
        sys.exit('set-route mit forward_auth nicht möglich (Traefik-Modul zu alt?). Route entfernt.')
    print('Route aktiv: https://%s/jd/ (Anmeldung über Organizr).' % host)


if __name__ == '__main__':
    main()
