import io
import unittest
import urllib.error
from unittest import mock

from agent_hub_host import api


class GetReplayTest(unittest.TestCase):
    def test_replays_dropped_connection_then_succeeds(self):
        calls = []

        def call():
            calls.append(1)
            if len(calls) < 3:
                raise urllib.error.URLError(ConnectionResetError('reset'))
            return {'ok': True}

        with mock.patch('time.sleep'), mock.patch('sys.stderr', io.StringIO()):
            self.assertEqual(api.replay_get(call), {'ok': True})
        self.assertEqual(len(calls), 3)

    def test_non_transient_error_is_not_replayed(self):
        calls = []

        def call():
            calls.append(1)
            raise ValueError('bad')

        with mock.patch('time.sleep'), self.assertRaises(ValueError):
            api.replay_get(call)
        self.assertEqual(len(calls), 1)

    def test_http_502_replayed_404_not(self):
        err = type('E', (Exception,), {'http_status': 502})()
        self.assertTrue(api.transient_get_error(err))
        self.assertFalse(api.transient_get_error(type('E', (Exception,), {'http_status': 404})()))


if __name__ == '__main__':
    unittest.main()
