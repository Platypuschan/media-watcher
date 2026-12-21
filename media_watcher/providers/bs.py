"""BS website parsing adapter."""
import re
import html
from .http import FetchError, HTTPFetcher
import urllib.parse

SITE_LANG = {"de": "de", "des": "de-sub", "jps": "en-sub", "en": "en"}

def _text(fragment):
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", fragment or ""))).strip()

EP_URL_RE = re.compile(r"(?:^|/)serie/([A-Za-z0-9-]+)/(\d+)/(\d+)(-[^/?#\"]*)?(?:/([a-z]+)(?:/([^/?#\"]+))?)?/?$")

def parse_episode_url(url):
    """→ {slug, season, episode, path, lang, site_lang, hoster} oder None.

    path = Episode ohne Sprache („/serie/X/1/1-Titel“); lang = eigener Code (None ohne Sprachteil)."""
    m = EP_URL_RE.search(html.unescape(url or ""))
    if not m:
        return None
    slug, season, episode, rest, site_lang, hoster = m.groups()
    return {"slug": slug, "season": int(season), "episode": int(episode),
            "path": f"/serie/{slug}/{season}/{episode}{rest or ''}",
            "lang": SITE_LANG.get(site_lang, site_lang) if site_lang else None, "site_lang": site_lang,
            "hoster": urllib.parse.unquote(hoster) if hoster else None}

def parse_season_page(text, slug):
    """Serien-/Staffelseite (immer genau eine Staffel in einer Sprache) →
    {title, seasons: [n], season, site_langs: [kürzel], site_lang: kürzel|None, episodes: [...]}.

    Fehlt die angefragte Sprache, zeigt bs.to eine andere – maßgeblich sind die Sprachteile der Hoster-Links."""
    if 'id="sp_left"' not in text:
        raise FetchError(f"{slug}: keine Serienseite (Serie existiert nicht?)")
    m = re.search(r'<div id="sp_left">\s*<h2>(.*?)(?:<small>(.*?)</small>)?\s*</h2>', text, re.S)
    title = _text(m.group(1)) if m else slug
    seasons = sorted({int(n) for n in re.findall(r'<li class="s(\d+)[^"]*">\s*<a href="/?serie/' + re.escape(slug)
                                                 + r'/\d+', text)})
    sel = re.search(r'<select class="series-language">(.*?)</select>', text, re.S)
    options = re.findall(r'<option value="([a-z]+)"([^>]*)>', sel.group(1)) if sel else []
    site_langs = [v for v, _ in options]
    site_lang = next((v for v, attrs in options if "selected" in attrs), site_langs[0] if site_langs else None)
    episodes = []
    table = re.search(r'<table class="episodes">(.*?)</table>', text, re.S)
    for row in re.findall(r"<tr[^>]*>(.*?)</tr>", table.group(1) if table else "", re.S):
        hrefs = [parse_episode_url(h) for h in re.findall(r'href="([^"]+)"', row)]
        hrefs = [h for h in hrefs if h and h["slug"] == slug]
        if not hrefs:
            continue
        first = hrefs[0]
        t = re.search(r"<strong>(.*?)</strong>", row, re.S)
        ep_title = _text(t.group(1)) if t else ""
        if not ep_title:
            a = re.search(r'title="([^"]*)"', row)
            ep_title = _text(a.group(1)) if a else ""
        langs = {}
        for h in hrefs:
            if h["hoster"] and h["lang"]:
                langs.setdefault(h["lang"], f"{h['path']}/{h['site_lang']}")
        episodes.append({"season": first["season"], "episode": first["episode"], "path": first["path"],
                         "title": ep_title, "langs": langs})
    season = episodes[0]["season"] if episodes else None
    return {"title": title, "seasons": seasons, "season": season, "site_langs": site_langs, "site_lang": site_lang,
            "episodes": episodes}

def parse_episode_page(text):
    """Episodenseite (eine Sprache) → [{lang, hoster, path}] in Seitenreihenfolge."""
    if 'class="hoster-player deactivated"' in text:
        return []
    m = re.search(r'<ul class="hoster-tabs top">(.*?)</ul>', text, re.S)
    links, seen = [], set()
    for href in re.findall(r'href="([^"]+)"', m.group(1) if m else ""):
        info = parse_episode_url(href)
        if info and info["hoster"] and info["lang"]:
            path = f"{info['path']}/{info['site_lang']}/{urllib.parse.quote(info['hoster'])}"
            if path not in seen:
                seen.add(path)
                links.append({"lang": info["lang"], "hoster": info["hoster"], "path": path})
    return links

class BSProvider:
    id = 'bs'

    def __init__(self, settings=None, fetcher=None):
        self.settings = {"base_url": "https://burningseries.ac", "request_delay": 1.5}
        self.settings.update(settings or {})
        self.fetcher = fetcher if fetcher is not None else HTTPFetcher(self.settings)

    def normalize_series(self, value):
        value = value or ""
        match = re.search('(?:^|/)serie/([^/?#]+)', value)
        slug = match.group(1) if match else value.strip().strip("/")
        if not re.fullmatch('[A-Za-z0-9][A-Za-z0-9-]*', slug):
            raise ValueError(f"invalid series slug: {value}")
        return slug

    def get_links(self, episode, lang):
        path = episode.get("language_path")
        if not path:
            code = next((code for code, internal in SITE_LANG.items() if internal == lang), None)
            if code is None:
                return []
            path = episode["url"].rstrip("/") + "/" + code
        links = [link for link in parse_episode_page(self.fetcher(path)) if link["lang"] == lang]
        order = [host.lower() for host in self.settings.get("host_order", [])]
        links.sort(key=lambda link: order.index(link["hoster"].lower()) if link["hoster"].lower() in order else len(order))
        # Hoster page is handed to JD; never open its captcha/security-token gate.
        return [{"url": urllib.parse.urljoin(self.settings.get("base_url", "https://burningseries.ac").rstrip("/") + "/", link["path"].lstrip("/")),
                 "hoster": link["hoster"], "lang": lang} for link in links]

    def get_series(self, slug, languages):
        """Merge default + requested language pages; trust hoster hrefs, not selection.

        Return integer seasons and all observed episodes, including unavailable
        rows and specials. Filtering extras/jobs is the application's concern.
        """
        slug = self.normalize_series(slug)
        first = parse_season_page(self.fetcher(f"/serie/{slug}"), slug)
        seasons = first["seasons"] or ([first["season"]] if first["season"] is not None else [])
        wanted = {code for code, lang in SITE_LANG.items() if lang in languages}
        episodes = {}
        for season in seasons:
            page = first if first["season"] == season else parse_season_page(self.fetcher(f"/serie/{slug}/{season}"), slug)
            pages = [page]
            for code in page["site_langs"]:
                if code != page["site_lang"] and code in wanted:
                    pages.append(parse_season_page(self.fetcher(f"/serie/{slug}/{season}/{code}"), slug))
            for pg in pages:
                for e in pg["episodes"]:
                    if e["season"] != season:
                        continue
                    key = e["season"], e["episode"]
                    item = episodes.setdefault(key, {
                        "url": e["path"], "season": e["season"], "episode": e["episode"],
                        "title": e["title"], "kind": "special" if season == 0 else "episode", "languages": {}})
                    if e["title"] and (pg["site_lang"] == "de" or not item["title"]):
                        item.update(title=e["title"], url=e["path"])
                    item["languages"].update(e["langs"])
        return {"slug": slug, "title": first["title"], "seasons": seasons,
                "episodes": [episodes[key] for key in sorted(episodes)]}
