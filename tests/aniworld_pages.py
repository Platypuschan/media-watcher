"""Seitenbausteine im Aufbau von aniworld.to nach dem Relaunch (Stand Dezember 2026), für die Offline-Tests.
Die Vorlagen in tests/fixtures/ stammen von den echten Seiten; hier werden kleine Seiten zusammengesetzt."""

CHIPS = {"de": ("dub", "german"), "de-sub": ("sub", "german"), "en-sub": ("sub", "english"), "en": ("dub", "english")}


def chip(lang):
    kind, flag = CHIPS[lang]
    return (f'<span class="lang-chip lang-chip--{kind}"><svg class="watch-language small" width="44" height="32">'
            f'<use href="#icon-flag-{flag}"></use></svg><span class="lang-chip__txt">{kind.upper()}</span></span>')


def row(slug, season, episode, de="", en="", langs=()):
    url = f"/anime/{slug}/staffel-{season}/episode-{episode}"
    return (f'<tr class="episode-row  " onclick="window.location=\'{url}\'">'
            f'<th scope="row" class="episode-number-cell">{episode}</th>'
            f'<td class="fw-medium episode-title-cell"><strong class="d-block episode-title-ger" title="{de}"> {de} </strong>'
            f'<span class="text-white-50 episode-title-eng" title="{en}"> {en} </span></td>'
            f'<td class="episode-watch-cell"><img src="/storage/providers/voe.svg" alt="VOE"></td>'
            f'<td class="text-end episode-language-cell"><span class="lang-chips">{"".join(chip(l) for l in langs)}</span></td></tr>')


def series_page(slug, title, seasons, rows):
    nav = "".join(f'<li class="nav-item"><a href="/anime/{slug}/staffel-{n}" class="alphabet-link nav-link" '
                  f'data-season-pill="{n}"> {n} </a></li>' for n in seasons)
    other = '<a href="/anime/andere/staffel-9">x</a><a href="/anime/andere">y</a>'
    return (f'<h1 class="series-hero__title fw-bold">\n  {title}\n </h1><nav id="season-nav"><ul>{nav}</ul></nav>{other}'
            f'<section class="episode-section"><table class="table episode-table"><tbody>{"".join(rows)}</tbody></table></section>')


TRACK = {"de": "de", "de-sub": "ja+de", "en-sub": "ja+en", "en": "en"}


def episode_page(links):
    """links: [(lang, hoster, play_url)]"""
    return "<ul class=\"dropdown-menu hb-menu\">" + "".join(
        f'<li class="hb-host-li" data-track-key="{TRACK[lang]}"><button type="button" class="link-box dropdown-item" '
        f'data-link-id="1" data-play-url="{url}" data-auto-embed="1" data-provider-name="{host}" '
        f'data-language-label="x" data-track-key="{TRACK[lang]}" data-language-id="1"></button></li>'
        for lang, host, url in links) + "</ul>"


LABEL = {"de": ("dub", "Deutsch · Synchron"), "de-sub": ("sub", "Deutsch · Untertitel"),
         "en-sub": ("sub", "Englisch · Untertitel"), "en": ("dub", "Englisch · Synchron")}


def new_episodes(entries):
    """entries: [(slug, season, episode, lang)]"""
    out = ""
    for slug, season, episode, lang in entries:
        kind, label = LABEL[lang]
        out += (f'<tr data-kind="{kind}"><td>05.12.2026 03:47</td><td><a href="/anime/{slug}/staffel-{season}/episode-{episode}"'
                f' class="text-white">Titel</a></td><td>S{season:02d}</td><td>E{episode:02d}</td>'
                f'<td><span class="track-lang-compact" role="group" aria-label="{label}"></span></td></tr>')
    return f'<table class="table new-episodes-table"><tbody>{out}</tbody></table>'
