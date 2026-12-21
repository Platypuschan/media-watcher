"""AW website parsing adapter."""
import re
import html
from .http import FetchError, HTTPFetcher
import urllib.parse

TRACK_LANG = {"de": "de", "ja+de": "de-sub", "ja+en": "en-sub", "en": "en"}

def parse_episode_page(text):
    """Episodenseite → [{lang, hoster, redirect}] in Seitenreihenfolge."""
    links = []
    for btn in re.findall(r"<button[^>]*data-play-url=[^>]*>", text):
        url = re.search(r'data-play-url="([^"]+)"', btn)
        key = re.search(r'data-track-key="([^"]+)"', btn)
        host = re.search(r'data-provider-name="([^"]*)"', btn)
        lang = TRACK_LANG.get(key.group(1)) if key else None
        if url and lang:
            links.append({"lang": lang, "hoster": html.unescape(host.group(1)) if host else "",
                          "redirect": html.unescape(url.group(1))})
    return links

CHIP_LANG = {("dub", "german"): "de", ("sub", "german"): "de-sub", ("sub", "english"): "en-sub", ("dub", "english"): "en"}

def _text(fragment):
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", fragment or ""))).strip()

def _flag_langs(fragment):
    """Sprachcodes aus den Sprach-Chips der Episodenliste (DUB/SUB + Flagge)."""
    langs = []
    for chip in re.findall(r'<span class="lang-chip lang-chip--(dub|sub)">(.*?)</span>\s*</span>', fragment, re.S):
        kind, body = chip
        flag = re.search(r'#icon-flag-([a-z-]+)', body)
        lang = CHIP_LANG.get((kind, flag.group(1) if flag else ""))
        if lang and lang not in langs:
            langs.append(lang)
    return langs

EP_URL_RE = re.compile(r"/anime/(?:stream/)?([a-z0-9-]+)/(?:staffel-(\d+)/episode-(\d+)|filme/film-(\d+))")

def episode_url(slug, season, episode):
    return f"/anime/{slug}/staffel-{season}/episode-{episode}"

def parse_episode_url(url):
    """→ (slug, staffel, folge, staffel_pfad) oder None. Filme = Staffel 0 (alt: …/filme/film-N)."""
    m = EP_URL_RE.search(url)
    if not m:
        return None
    if m.group(4):
        return m.group(1), 0, int(m.group(4)), "staffel-0"
    return m.group(1), int(m.group(2)), int(m.group(3)), f"staffel-{m.group(2)}"

def parse_series_page(text, slug):
    """Serien-/Staffelseite → {title, seasons: [pfade], episodes: [...]}. Staffel 0 = Filme."""
    m = re.search(r'<h1[^>]*class="[^"]*series-hero__title[^"]*"[^>]*>(.*?)</h1>', text, re.S)
    if not m or not _text(m.group(1)):
        raise FetchError(f"{slug}: keine Serienseite (Serie existiert nicht oder Seitenaufbau geändert?)")
    seasons = []
    for p in re.findall(r'href="/anime/' + re.escape(slug) + r'/(staffel-\d+)"', text):
        if p not in seasons:
            seasons.append(p)
    seasons.sort(key=lambda p: int(p.split("-")[1]))
    episodes = []
    for row in re.findall(r'<tr\s[^>]*class="[^"]*episode-row[^"]*".*?</tr>', text, re.S):
        href = re.search(r"window\.location='(/anime/[^']+)'", row)
        info = parse_episode_url(href.group(1)) if href else None
        if not info or info[0] != slug:
            continue
        de = re.search(r'class="[^"]*episode-title-ger[^"]*"[^>]*>(.*?)</strong>', row, re.S)
        en = re.search(r'class="[^"]*episode-title-eng[^"]*"[^>]*>(.*?)</span>', row, re.S)
        title = _text(de.group(1)) if de and _text(de.group(1)) else _text(en.group(1) if en else "")
        episodes.append({"aw_id": None, "url": episode_url(slug, info[1], info[2]), "season": info[1],
                         "episode": info[2], "title": title, "langs": _flag_langs(row)})
    return {"title": _text(m.group(1)), "seasons": seasons, "episodes": episodes}

class AWProvider:
    id = 'aw'

    def __init__(self, settings=None, fetcher=None):
        """fetcher(path) returns HTML; optional resolve_redirect(path) returns URL/None.

        A supplied fetcher without a resolver always retains the source redirect
        for JD; it never silently performs live network requests.
        """
        self.settings = {"base_url": "https://aniworld.to", "request_delay": 1.5}
        self.settings.update(settings or {})
        self.fetcher = fetcher if fetcher is not None else HTTPFetcher(self.settings)

    def normalize_series(self, value):
        value = value or ""
        match = re.search('/anime/(?:stream/)?([^/?#]+)', value)
        slug = match.group(1) if match else value.strip("/")
        if not re.fullmatch('[a-z0-9][a-z0-9-]*', slug):
            raise ValueError(f"invalid series slug: {value}")
        return slug

    def get_links(self, episode, lang):
        links = [link for link in parse_episode_page(self.fetcher(episode["url"])) if link["lang"] == lang]
        order = [host.lower() for host in self.settings.get("host_order", [])]
        links.sort(key=lambda link: order.index(link["hoster"].lower()) if link["hoster"].lower() in order else len(order))
        result = []
        resolver = getattr(self.fetcher, "resolve_redirect", None)
        for link in links:
            target = resolver(link["redirect"]) if resolver and self.settings.get("resolve_redirects", True) else None
            result.append({"url": target or urllib.parse.urljoin(self.settings.get("base_url", "https://aniworld.to"), link["redirect"]),
                           "hoster": link["hoster"], "lang": lang})
        return result

    def get_series(self, slug, languages):
        """Return integer seasons and every observed episode/track, including films.

        AW lists all track chips together; languages is intentionally not an
        availability filter. The shared application chooses desired jobs.
        """
        slug = self.normalize_series(slug)
        first = parse_series_page(self.fetcher(f"/anime/{slug}"), slug)
        pages = [first]
        represented = {e["season"] for e in first["episodes"]}
        seasons = sorted(represented | {int(p.split("-")[1]) for p in first["seasons"]})
        for season in seasons:
            if season not in represented:
                pages.append(parse_series_page(self.fetcher(f"/anime/{slug}/staffel-{season}"), slug))
        episodes = {}
        for page in pages:
            for e in page["episodes"]:
                key = e["season"], e["episode"]
                item = episodes.setdefault(key, {
                    "url": e["url"], "season": e["season"], "episode": e["episode"],
                    "title": e["title"], "kind": "movie" if e["season"] == 0 else "episode",
                    "languages": {}, "source_id": e["aw_id"]})
                item["languages"].update({lang: e["url"] for lang in e["langs"]})
        return {"slug": slug, "title": first["title"], "seasons": seasons,
                "episodes": [episodes[key] for key in sorted(episodes)]}
