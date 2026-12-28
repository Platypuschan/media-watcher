"""deploy/ns8-jd-route.py against a fake api-cli: it must never leave a key-injecting route without auth."""
import importlib.util
import unittest
from pathlib import Path
from unittest import mock

PATH = Path(__file__).resolve().parents[1] / 'deploy' / 'ns8-jd-route.py'


@unittest.skipUnless(PATH.exists(), 'deploy scripts are not part of the image build context')
class RouteScriptTest(unittest.TestCase):
    def run_script(self, keeps_auth):
        spec = importlib.util.spec_from_file_location('ns8_jd_route', PATH)
        script = importlib.util.module_from_spec(spec); spec.loader.exec_module(script)
        calls, state = [], {}

        def api(module, action, data):
            calls.append(action)
            if action == 'list-routes':
                return [{'instance': 'organizr1', 'host': 'organizr.example.org', 'url': 'http://127.0.0.1:20001', 'lets_encrypt': True}]
            if action == 'set-route':
                state.update(data)
                if not keeps_auth:
                    state.pop('forward_auth')
            return state if action == 'get-route' else None

        with mock.patch.object(script, 'api', api), mock.patch('getpass.getpass', return_value='k' * 40), \
                mock.patch.object(script.sys, 'argv', ['x', 'organizr.example.org', 'http://10.0.0.5:8080', '10.0.0.0/24']), mock.patch('builtins.print'):
            try:
                script.main(); failed = False
            except SystemExit:
                failed = True
        return calls, state, failed

    def test_route_requires_organizr_login_and_lan(self):
        calls, state, failed = self.run_script(True)
        self.assertFalse(failed)
        self.assertEqual(calls, ['list-routes', 'delete-route', 'set-route', 'get-route'])
        # Shared host: never deletable in the UI and never owner of the certificate.
        self.assertEqual((state['user_created'], state['lets_encrypt']), (False, False))
        self.assertNotIn('lets_encrypt_cleanup', state)
        self.assertEqual(state['forward_auth']['address'], 'http://127.0.0.1:20001/api/v2/auth?group=1')
        self.assertEqual((state['path'], state['ip_allowlist']), ('/jd', ['10.0.0.0/24']))

    def test_route_without_auth_is_removed(self):
        calls, _, failed = self.run_script(False)
        self.assertTrue(failed)
        self.assertEqual(calls[-1], 'delete-route')


if __name__ == '__main__':
    unittest.main()
