import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from agent_hub_host.client import Client, MAX_TASK_TIMEOUT_SECONDS


class HostTimeoutAdvertisementTest(unittest.TestCase):
    @patch("agent_hub_host.transport.WebSocket")
    @patch("agent_hub_host.client._release_query", return_value="protocol_version=1")
    def test_normal_socket_advertises_the_timeout_limit(self, _release, websocket):
        client = Client("https://hub.example")
        client.socket("machine")
        query = parse_qs(urlsplit(websocket.call_args.args[0]).query)
        self.assertEqual(query, {
            "protocol_version": ["1"],
            "max_task_timeout_seconds": [str(MAX_TASK_TIMEOUT_SECONDS)],
        })

        client.socket("machine", safety=True)
        query = parse_qs(urlsplit(websocket.call_args.args[0]).query)
        self.assertEqual(query, {"safety": ["operator_stop"]})
