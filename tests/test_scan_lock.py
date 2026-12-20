"""Langer Scan gibt die Datenbanksperre zwischen den Serien frei."""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(__file__))
from test_regressions import WATCHER, PREFIX, load_module  # noqa: E402


class ScanYieldsLockTest(unittest.TestCase):
    def test_others_get_the_lock_between_series(self):
        with tempfile.TemporaryDirectory() as d:
            m = load_module(WATCHER, 'watch_yield', {PREFIX + '_WATCH_CONFIG': os.devnull})
            m.CFG.update(db=str(Path(d) / 'w.db'))
            lock = m.db_lock(0)
            m._RUN_LOCK[:] = [lock]
            got = []
            real_sleep = m.time.sleep

            def peek(sec):                        # in der Freigabe-Pause: bekommt ein anderer Prozess die Sperre?
                other = m.db_lock(0)
                got.append(bool(other))
                if other:
                    other.close()
                real_sleep(0)
            with patch.object(m.time, 'sleep', peek):
                m.yield_db_lock()
            self.assertEqual(got, [True])
            self.assertIsNone(m.db_lock(0))       # danach hält der Lauf sie wieder
            m._RUN_LOCK[0].close()
            m._RUN_LOCK[:] = []


if __name__ == '__main__':
    unittest.main()
