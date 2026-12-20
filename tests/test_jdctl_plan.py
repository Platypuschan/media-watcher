"""Offline-Test der jdctl-Planungslogik (plan_package). Aufruf: python3 -m unittest discover -s tests"""
import unittest

from test_jdctl_single import JDCTL, load_jdctl


def L(uuid, name, host="a.com", size=100, url=None, avail="ONLINE", enabled=True):
    return dict(uuid=uuid, name=name, host=host, bytesTotal=size, url=url or f"https://{host}/{uuid}", availability=avail, enabled=enabled)


@unittest.skipUnless(JDCTL, "jdctl.py nicht gefunden (JDCTL_PY setzen)")
class PlanPackageTest(unittest.TestCase):
    def test_plan_package(self):
        j = load_jdctl()
        links = [
          L(1, "Serie.S01E01.English.mkv"),
          L(2, "Serie.S01E01.German.mkv", host="b.com"),
          L(3, "Serie.S01E01.German.mkv", host="b.com"),              # gleiche Datei, gleicher Hoster -> Dublette
          L(4, "Serie.S01E01.German.mkv", host="c.com"),              # Mirror auf anderem Hoster -> Fallback
          L(5, "Serie.S01E01.German.Sub.mkv", avail="OFFLINE"),
          L(6, "Serie.S01E01.English.Sub.mkv", url="https://a.com/1"), # gleiche URL wie 1 -> Dublette
          L(7, "Serie.S01E02.French.mkv"),
          L(8, "Serie.S01E02.mkv", enabled=False),                    # von Hand aus
          L(9, "cover.jpg"),
        ]
        p = j.plan_package(links)
        ids = lambda xs: sorted(x["uuid"] for x in xs)
        assert ids(l for l, _ in p["remove"]) == [3, 6], p["remove"]
        assert ids(p["enable"]) == [2, 7, 9], ids(p["enable"])
        assert ids(p["disable"]) == [1, 4, 5], ids(p["disable"])
        assert ids(p["off"]) == [8]
        g = {x["key"]: [l["uuid"] for l in x["links"]] for x in p["groups"]}
        assert g == {"S01E01": [2, 4, 5, 1]}, g        # DE (b), DE-Mirror (c), DE-Sub (offline), EN
        j.CFG["dedupe_mirrors"] = True; j.CFG["host_order"] = ["c.com"]
        p = j.plan_package(links)
        assert ids(l for l, _ in p["remove"]) == [2, 3, 6] and p["groups"][0]["links"][0]["uuid"] == 4


if __name__ == "__main__":
    unittest.main()
