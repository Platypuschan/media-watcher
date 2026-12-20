"""Testseiten im Aufbau der echten bs.to-Seiten (Stand Oktober 2026, Spiegel burningseries.ac).

Links auf bs.to sind relativ („serie/…“ ohne führenden Schrägstrich); jede Staffelseite zeigt genau eine
Sprache, die Sprachauswahl listet nur die Sprachen dieser Staffel.
"""
import html

LANG_NAME = {"de": "Deutsch", "des": "Deutsch Sub", "jps": "English Sub", "en": "English"}


def season_page(slug, title, season, seasons, langs, rows):
    """rows: [(folge, titel, {kürzel: [hoster, …]})] – leeres dict = Folge ohne Stream (Zeile „disabled“)."""
    selected = langs[0] if langs else None
    options = "".join(f'<option value="{l}"{" selected" if l == selected else ""}>{LANG_NAME[l]}</option>'
                      for l in langs)
    language = (f'<strong>Sprachen</strong>\n<select class="series-language">{options}</select>' if langs else "")
    season_li = "".join(f'<li class="s{n}{" active" if n == season else ""}"><a href="serie/{slug}/{n}/'
                        f'{selected or ""}">{"Specials" if n == 0 else n}</a></li>' for n in seasons)
    trs = []
    for no, ep_title, hosters in rows:
        ep_slug = f"{no}-" + "-".join(ep_title.split())
        lang = next(iter(hosters), None)
        base = f"serie/{slug}/{season}/{ep_slug}" + (f"/{lang}" if lang else "")
        links = "".join(f'<a href="serie/{slug}/{season}/{ep_slug}/{l}/{h}" title="{h}"><i class="hoster {h}"></i></a>'
                        for l, hs in hosters.items() for h in hs)
        t = html.escape(ep_title)
        trs.append(f'<tr class="{"" if hosters else " disabled"}">\n<td><a href="{base}" title="{t}">{no}</a></td>\n'
                   f'<td><a href="{base}" title="{t}"><strong>{t}</strong></a></td>\n<td>{links}</td>\n</tr>')
    small = "Specials" if season == 0 else f"Staffel {season}"
    return f"""<html><head><meta name="security_token" content="abc" /></head><body>
<section class="serie"><div id="sp_left">
	<h2>
		{html.escape(title)}
		<small>{small}</small>
	</h2><p>Beschreibung</p></div>
<div class="selectors"><div class="language">{language}</div>
<div class="seasons"><strong>Staffeln</strong><div class="frame" id="seasons"><ul class="clearfix">{season_li}</ul>
</div></div></div>
<script>series.init (1, 1, '');</script>
<table class="episodes">{"".join(trs)}</table></section></body></html>"""


def episode_page(slug, season, ep_slug, lang, hosters):
    active = ' class="active"'
    tabs = "".join(f'<li{active if i == 0 else ""}><a href="serie/{slug}/{season}/{ep_slug}/{lang}/{h}">'
                   f'<i class="hoster {h}"></i>{h}</a></li>' for i, h in enumerate(hosters))
    player = ('<div class="hoster-player" data-lid="1"><h2>Hier klicken</h2></div>' if hosters else
              '<div class="hoster-player deactivated"><h3>Für diese Episode existiert kein Stream</h3></div>')
    return (f'<section class="serie"><div id="sp_left"><h2>X <small>Staffel {season}</small></h2></div>'
            f'<ul class="hoster-tabs top">{tabs}</ul>{player}<ul class="hoster-tabs bottom">{tabs}</ul></section>')


def home_page(entries):
    """entries: [(slug, staffel, ep_slug, kürzel)]"""
    lis = "".join(f'<li><a href="serie/{slug}/{season}/{ep}/{lang}" title="x" class="title">x</a>'
                  f'<div class="info">S{season:02d} E01<i class="flag flag-{lang}"></i></div></li>'
                  for slug, season, ep, lang in entries)
    return (f'<section id="newest_episodes"><header><h3>Neueste Episoden</h3></header><div><ul>{lis}</ul></div>'
            f'</section><section id="newest_series"><a href="serie/Andere-Serie">x</a></section>')


NOT_FOUND = '<section><h2>Alle Serien</h2><p>Serie nicht gefunden!</p></section>'
