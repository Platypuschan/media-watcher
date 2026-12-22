"""Local read-only inventory contract; no backend or NAS fixtures."""
import copy
import importlib.util
import os
import tempfile
import unittest
from pathlib import Path


class InventoryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.job = dict(series='The Last O.G.', handle='LastOG', slug='The-Last-O-G',
                        season=3, episode=9, ep_title='Der Schlüssel zum Glück', lang='de')
        self.cfg = dict(media_dir=str(self.root), media_path='{series}/Season {season:02d}',
                        media_name='{handle}-{code}-{title}.{lang}', video_extensions=['mp4', 'mkv'])

    def lookup(self):
        from media_watcher.inventory import lookup_existing
        return lookup_existing(self.job, self.cfg)

    def canonical(self, ext='.mp4'):
        from media_watcher.media import target
        return Path(target(self.job, self.cfg, ext))

    def put(self, path, data=b'video'):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def test_present_canonical_german_video(self):
        path = self.put(self.canonical())
        self.assertIn('GerDub.mp4', path.name)
        self.assertEqual(self.lookup(), {'state': 'present', 'path': str(path)})

    def test_download_only_without_library_root(self):
        self.cfg['media_dir'] = None
        self.assertEqual(self.lookup(), {'state': 'missing'})

    def test_fresh_episode_is_missing(self):
        self.assertEqual(self.lookup(), {'state': 'missing'})

    def test_unavailable_root_blocks(self):
        missing = self.root / 'offline'
        regular = self.put(self.root / 'not-a-directory')
        unreadable = self.root / 'unreadable'
        unreadable.mkdir(mode=0o000)
        self.addCleanup(unreadable.chmod, 0o700)
        for root in (missing, regular, unreadable):
            with self.subTest(root=root.name):
                self.cfg['media_dir'] = str(root)
                self.assertEqual(self.lookup(), {'state': 'blocked', 'reason': 'library_unavailable'})

    def test_multiple_canonical_formats_block(self):
        self.put(self.canonical('.mp4'))
        self.put(self.canonical('.mkv'))
        self.assertEqual(self.lookup(), {'state': 'blocked', 'reason': 'canonical_conflict'})

    def test_invalid_canonical_candidate_blocks(self):
        for kind in ('empty', 'directory', 'broken-symlink', 'valid-plus-empty'):
            with self.subTest(kind=kind):
                self.cfg['media_dir'] = str(self.root / kind)
                Path(self.cfg['media_dir']).mkdir()
                path = self.canonical()
                path.parent.mkdir(parents=True)
                if kind == 'directory':
                    path.mkdir()
                elif kind == 'broken-symlink':
                    path.symlink_to(path.parent / 'absent')
                else:
                    path.write_bytes(b'')
                    if kind == 'valid-plus-empty':
                        self.put(self.canonical('.mkv'))
                self.assertEqual(self.lookup(), {'state': 'blocked', 'reason': 'canonical_invalid'})

    def test_existing_template_without_identity_blocks(self):
        layouts = [('{series}/Season {season:02d}', '{handle}-{code}-{title}'),
                   ('{series}', '{handle}-{title}.{lang}'),
                   ('Season {season:02d}', '{code}-{title}.{lang}'),
                   ('{series}', '{handle}-{season}-{title}.{lang}'),
                   ('{series}', '{handle}-{episode}-{title}.{lang}'),
                   ('{series}', '{handle}-{code}-lang.{title}')]
        for index, (folder, name) in enumerate(layouts):
            with self.subTest(layout=(folder, name)):
                root = self.root / str(index)
                root.mkdir()
                self.cfg.update(media_dir=str(root), media_path=folder, media_name=name)
                self.put(self.canonical())
                self.assertEqual(self.lookup(), {'state': 'blocked', 'reason': 'layout_ambiguous'})

    def test_unsafe_template_paths_block(self):
        for template in ('../{series}', '/{series}', '{series}/../Season {season:02d}'):
            with self.subTest(template=template):
                self.cfg['media_path'] = template
                self.assertEqual(self.lookup(), {'state': 'blocked', 'reason': 'unsafe_path'})

    def test_symlink_directory_escape_blocks(self):
        library = self.root / 'library'
        library.mkdir()
        outside = self.root / 'outside'
        outside.mkdir()
        self.cfg['media_dir'] = str(library)
        (library / 'The Last O.G').symlink_to(outside, target_is_directory=True)
        self.put(self.canonical())
        self.assertEqual(self.lookup(), {'state': 'blocked', 'reason': 'unsafe_path'})

    def test_alternate_title_same_episode_blocks(self):
        path = self.canonical().parent / 'LastOG-S03E09-Anderer Titel.GerDub.mp4'
        self.put(path)
        self.assertEqual(self.lookup(), {'state': 'blocked', 'reason': 'episode_conflict'})

    def test_alternate_3x9_unknown_language_blocks(self):
        self.put(self.canonical().parent / 'the.last.o.g.-3x9-1080p.mp4')
        self.assertEqual(self.lookup(), {'state': 'blocked', 'reason': 'episode_conflict'})

    def test_inaccessible_or_broken_parent_blocks(self):
        for kind in ('unreadable', 'broken-symlink', 'symlink-loop'):
            with self.subTest(kind=kind):
                library = self.root / kind
                library.mkdir()
                self.cfg['media_dir'] = str(library)
                parent = library / 'The Last O.G'
                if kind == 'unreadable':
                    parent.mkdir(mode=0o000)
                    self.addCleanup(parent.chmod, 0o700)
                elif kind == 'broken-symlink':
                    parent.symlink_to(library / 'absent', target_is_directory=True)
                else:
                    parent.symlink_to(parent, target_is_directory=True)
                self.assertEqual(self.lookup(), {'state': 'blocked', 'reason': 'library_unavailable'})

    def test_directory_probe_is_bounded(self):
        folder = self.canonical().parent
        folder.mkdir(parents=True)
        for index in range(2049):
            (folder / f'unrelated-{index}.txt').touch()
        self.assertEqual(self.lookup(), {'state': 'blocked', 'reason': 'inventory_limit'})

    def test_lossy_identity_format_blocks_existing_file(self):
        for index, name in enumerate(('{handle}-{code}.{lang:.0}',
                                      '{handle:.0}-{code}.{lang}',
                                      '{handle}-{season:.0f}-{episode:.0f}.{lang}',
                                      '{handle}-{code:.1}.{lang}')):
            with self.subTest(name=name):
                library = self.root / str(index)
                library.mkdir()
                self.cfg.update(media_dir=str(library), media_path='', media_name=name)
                self.put(self.canonical())
                self.assertEqual(self.lookup(), {'state': 'blocked', 'reason': 'layout_ambiguous'})

    def test_duplicate_extension_is_one_candidate(self):
        path = self.put(self.canonical())
        self.cfg['video_extensions'] = ['mp4', 'mp4']
        self.assertEqual(self.lookup(), {'state': 'present', 'path': str(path)})

    def test_foreign_series_or_inexact_episode_does_not_block_flat_library(self):
        names = ('The.Last.Man.On.Earth.S03E09.GerDub.mp4', 'The.Office.S03E09.mp4',
                 'The-S03E09.mp4', 'Last-S03E09.mp4', 'LastOGExtra-S03E09.mp4',
                 'LastOG-S04E09.mp4', 'LastOG-S03E08.mp4', 'LastOG-S03E090.mp4',
                 'LastOG-S03E09a.mp4', 'LastOG-13x9.mp4', 'LastOGS03E09.mp4')
        for index, name in enumerate(names):
            with self.subTest(name=name):
                library = self.root / str(index)
                library.mkdir()
                self.cfg.update(media_dir=str(library), media_path='')
                self.put(library / name)
                self.assertEqual(self.lookup(), {'state': 'missing'})

    def test_alternate_identity_normalizes_case_and_punctuation(self):
        names = ('THE.LAST.O.G.-s03e09-new-title.GerDub.mp4',
                 'Last.OG-03X09.mp4', 'LastOG-S03E09.mp4',
                 'LastOG-S03E09-1080p.EngDub.mp4')
        for index, name in enumerate(names):
            with self.subTest(name=name):
                library = self.root / str(index)
                library.mkdir()
                self.cfg.update(media_dir=str(library), media_path='')
                self.put(library / name)
                self.assertEqual(self.lookup(), {'state': 'blocked', 'reason': 'episode_conflict'})

    def test_canonical_with_alternate_or_multiple_alternates_blocks(self):
        path = self.put(self.canonical())
        first = self.put(path.parent / 'LastOG-S03E09.mp4')
        self.assertEqual(self.lookup(), {'state': 'blocked', 'reason': 'episode_conflict'})
        path.unlink()
        self.put(first.parent / 'LastOG-3x9-English.EngDub.mkv')
        self.assertEqual(self.lookup(), {'state': 'blocked', 'reason': 'episode_conflict'})

    def test_lookup_is_read_only_and_lists_only_expected_directory(self):
        from unittest.mock import patch
        path = self.put(self.canonical())
        foreign = self.put(self.root / 'The Office' / 'LastOG-S03E09.mp4')
        before = {p: (p.read_bytes(), p.stat().st_mtime_ns, p.stat().st_ino) for p in (path, foreign)}
        job, cfg = copy.deepcopy(self.job), copy.deepcopy(self.cfg)
        with patch('media_watcher.inventory.os.scandir', wraps=os.scandir) as listing:
            self.assertEqual(self.lookup(), {'state': 'present', 'path': str(path)})
            self.assertEqual([call.args[0] for call in listing.call_args_list], [path.parent])
        self.assertEqual(self.job, job)
        self.assertEqual(self.cfg, cfg)
        self.assertEqual(before, {p: (p.read_bytes(), p.stat().st_mtime_ns, p.stat().st_ino) for p in (path, foreign)})
        path.unlink()
        self.assertEqual(self.lookup(), {'state': 'missing'})
        self.assertFalse(path.exists())

    def test_complete_identity_can_be_split_across_templates(self):
        self.cfg.update(media_path='{slug}/{lang}/Season {season:02d}', media_name='{episode:02d}-{title}')
        path = self.put(self.canonical('.mkv'))
        self.assertEqual(self.lookup(), {'state': 'present', 'path': str(path)})

    def test_invalid_configuration_blocks_without_raising(self):
        changes = ({'media_name': '{'}, {'media_name': '{unknown}'},
                   {'media_path': None}, {'video_extensions': []},
                   {'video_extensions': ['../mp4']})
        original = self.cfg
        for change in changes:
            with self.subTest(change=change):
                self.cfg = dict(original, **change)
                try:
                    result = self.lookup()
                except (KeyError, ValueError, TypeError, AttributeError, UnboundLocalError) as error:
                    result = {'exception': type(error).__name__}
                self.assertEqual(result, {'state': 'blocked', 'reason': 'invalid_layout'})

    def test_empty_language_is_not_positive_identity(self):
        self.job['lang'] = ''
        self.put(self.canonical())
        self.assertEqual(self.lookup(), {'state': 'blocked', 'reason': 'layout_ambiguous'})

    def test_empty_series_or_slug_does_not_encode_identity(self):
        original = dict(self.job)
        for index, field in enumerate(('series', 'slug')):
            with self.subTest(field=field):
                self.job = dict(original, **{field: ''})
                library = self.root / str(index)
                library.mkdir()
                self.cfg.update(media_dir=str(library), media_path='{' + field + '}',
                                media_name='{code}.{lang}')
                self.put(self.canonical())
                self.assertEqual(self.lookup(), {'state': 'blocked', 'reason': 'layout_ambiguous'})

    def test_adjacent_variable_episode_numbers_do_not_prove_identity(self):
        self.cfg.update(media_path='{series}',media_name='{season}{episode}.{lang}')
        self.job.update(season=1,episode=11)
        path=self.put(self.canonical())
        other=dict(self.job,season=11,episode=1)
        from media_watcher.media import target
        self.assertEqual(str(path),target(other,self.cfg,'.mp4'))
        self.assertEqual(self.lookup(),{'state':'blocked','reason':'layout_ambiguous'})

    def test_api_exists(self):
        self.assertIsNotNone(importlib.util.find_spec('media_watcher.inventory'))
