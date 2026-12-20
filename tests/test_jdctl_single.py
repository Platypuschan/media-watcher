"""Offline-Test für den jdctl-Patch (`--single-episode` = plan_package(single=True)).

jdctl.py wird über JDCTL_PY gesucht, sonst unter jdctl/ im Repo; fehlt es, wird der Test übersprungen.
Aufruf: python3 -m unittest discover -s tests
"""
import importlib.util
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
CANDIDATES = [os.environ.get("JDCTL_PY", ""), os.path.join(HERE, "..", "jdctl", "jdctl.py")]
JDCTL = next((p for p in CANDIDATES if p and os.path.isfile(p)), None)


def load_jdctl():
    from importlib.machinery import SourceFileLoader
    loader = SourceFileLoader("jdctl_under_test", JDCTL)
    spec = importlib.util.spec_from_loader("jdctl_under_test", loader)
    j = importlib.util.module_from_spec(spec)
    # keine echte /etc/jdctl.json einlesen
    saved = sys.argv, os.environ.get("JDCTL_CONFIG")
    sys.argv, os.environ["JDCTL_CONFIG"] = ["x"], os.devnull
    try:
        loader.exec_module(j)
    finally:
        sys.argv = saved[0]
        if saved[1] is None:
            os.environ.pop("JDCTL_CONFIG")
        else:
            os.environ["JDCTL_CONFIG"] = saved[1]
    return j


def L(uuid, name, host="a.com", size=100):
    return dict(uuid=uuid, name=name, host=host, bytesTotal=size, url=f"https://{host}/{uuid}",
                availability="ONLINE", enabled=True)


@unittest.skipUnless(JDCTL, "jdctl.py nicht gefunden (JDCTL_PY setzen)")
class SingleEpisodeTest(unittest.TestCase):
    def test_single_episode(self):
        j = load_jdctl()
        if "single" not in j.plan_package.__code__.co_varnames:
            self.skipTest(f"{JDCTL} ist nicht gepatcht")
        # Hoster liefern unterschiedliche Dateinamen für dieselbe Episode
        links = [
            L(1, "Ranma S03E01.mp4", host="voe.sx", size=300),
            L(2, "ranma_ep1_1080.mp4", host="dood.to", size=500),
            L(3, "vcvvvcxoq94s", host="filemoon.sx"),          # vor dem Linkcheck ohne Endung
            L(4, "subs.srt", host="voe.sx"),
        ]
        ids = lambda xs: sorted(x["uuid"] for x in xs)
        self.assertGreater(len(j.plan_package(links)["enable"]), 1, "ohne Patch mehrere Gruppen")
        p = j.plan_package(links, single=True)
        self.assertEqual(ids(p["enable"]), [2, 4])     # größte Datei + Nicht-Video bleibt aktiv
        self.assertEqual(ids(p["disable"]), [1, 3])
        self.assertEqual([g["key"] for g in p["groups"]], [""])
        j.CFG["host_order"] = ["voe"]
        self.assertEqual(j.plan_package(links, single=True)["groups"][0]["links"][0]["uuid"], 1)


if __name__ == "__main__":
    unittest.main()


@unittest.skipUnless(JDCTL, "jdctl.py nicht gefunden (JDCTL_PY setzen)")
class MergePackagesTest(unittest.TestCase):
    """JDownloader legt die Links einer Episode trotz packageName in mehrere Pakete (VOE: Punkte statt Leerzeichen)."""

    def setUp(self):
        self.j = load_jdctl()
        if not hasattr(self.j, "merge_packages"):
            self.skipTest(f"{JDCTL} kennt merge_packages nicht")
        self.calls = []
        self.pkgs = [{"uuid": 10, "name": "This.title.is.great", "childCount": 1},
                     {"uuid": 20, "name": "Serie - S01E01 [DE]", "childCount": 2}]
        self.links = {10: [L(11, "This.title.is.great.mp4", "voe.sx")],
                      20: [L(21, "This title is great.mp4", "dood.to"), L(22, "x", "filemoon.sx")]}
        self.j.api = lambda path, *p: self.calls.append((path,) + p)
        self.j.lg_links = lambda ids=None: [l for i in (ids or self.links) for l in self.links.get(i, [])]
        self.j.lg_packages = lambda: self.pkgs

    def test_merge_into_named_package(self):
        out = self.j.merge_packages(self.pkgs, "Serie - S01E01 [DE]")
        self.assertEqual([p["uuid"] for p in out], [20])
        self.assertEqual(self.calls, [("linkgrabberv2/moveLinks", [11], 22, 20)])    # hinter den letzten Link

    def test_merge_renames_largest_when_name_missing(self):
        self.pkgs[1]["name"] = "This title is great"
        out = self.j.merge_packages(self.pkgs, "Serie - S01E01 [DE]")
        self.assertEqual(out[0]["name"], "Serie - S01E01 [DE]")
        self.assertEqual(self.calls, [("linkgrabberv2/moveLinks", [11], 22, 20),
                                      ("linkgrabberv2/renamePackage", 20, "Serie - S01E01 [DE]")])

    def test_wait_linkcheck_rereads_packages(self):
        state = {"n": 0}
        pkgs_late = self.pkgs + [{"uuid": 30, "name": "spät", "childCount": 1}]

        def lg_packages():
            state["n"] += 1
            return self.pkgs if state["n"] == 1 else pkgs_late
        self.links[10][0]["availability"] = "UNKNOWN"          # erster Durchlauf: noch nicht geprüft

        def lg_links(ids=None):
            res = [l for i in ids for l in self.links.get(i, [])]
            if state["n"] > 1:
                self.links[10][0]["availability"] = "ONLINE"
            return res
        self.j.lg_packages, self.j.lg_links = lg_packages, lg_links
        new = self.j.wait_linkcheck({99}, wait=5, poll=0)
        self.assertEqual([p["uuid"] for p in new], [10, 20, 30])   # später entstandenes Paket mit erfasst
        self.assertEqual([p["uuid"] for p in self.j.wait_linkcheck({10, 20, 30, 99}, wait=0)], [])
