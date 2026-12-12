"""Intake 5d958e2d: interactive codex /goal launches on DESKTOP-FP4OP26.

Session 114ced21: codex-cli 0.171.0 opened an "Update available" modal before
the composer, so the /goal send never landed (native_goal_delivery_unverified),
and the typed failure frame was sent on a socket that had already reconnected
(websocket_send_unavailable), leaving Hub with only launch_timeout_no_native.
"""
import unittest

from agent_hub_host import native_launch as nl
from agent_hub_host.agent import Bridge


class InteractiveCodexUpdateModalTests(unittest.TestCase):
    def test_interactive_codex_disables_the_startup_update_modal(self):
        base = nl.adapter_argv('codex', 'brief', 'gpt-6.2-sol')
        self.assertNotIn('check_for_update_on_startup=false', base, 'exec argv stays unchanged')
        for with_goal in (True, False):
            argv = nl.interactive_argv('codex', base, 'brief', model='gpt-6.2-sol', effort='medium', with_goal=with_goal)
            index = argv.index('check_for_update_on_startup=false')
            self.assertEqual(argv[index - 1], '-c')
            self.assertEqual(argv.count('check_for_update_on_startup=false'), 1)
            self.assertNotIn('exec', argv)
            self.assertEqual(nl.command_effort(argv), 'medium', 'effort proof still reads the effort override')
            self.assertEqual(nl.native_command_model(argv), 'gpt-6.2-sol')

    def test_zai_interactive_keeps_its_single_override(self):
        base = nl.adapter_argv('zai', 'brief', 'glm-5.3')
        argv = nl.interactive_argv('zai', base, 'brief', model='glm-5.3', with_goal=True)
        self.assertEqual(argv.count('check_for_update_on_startup=false'), 1)


class _Socket:
    def __init__(self, dead=False):
        self.dead, self.sent = dead, []

    def send(self, frame):
        if self.dead:
            raise RuntimeError('websocket_send_unavailable')
        self.sent.append(frame)


class HostErrorResendTests(unittest.TestCase):
    def agent(self, current):
        agent = Bridge.__new__(Bridge)
        agent._managed_socket = current
        return agent

    def test_live_socket_sends_once(self):
        live = _Socket()
        self.agent(live).send_host_error(live, '{"type":"host.error"}', wait_seconds=0)
        self.assertEqual(live.sent, ['{"type":"host.error"}'])

    def test_failure_frame_reaches_hub_on_the_reconnected_socket(self):
        dead, current = _Socket(dead=True), _Socket()
        self.agent(current).send_host_error(dead, '{"type":"host.error","reason":"native_goal_delivery_unverified"}',
                                            wait_seconds=0)
        self.assertEqual(current.sent, ['{"type":"host.error","reason":"native_goal_delivery_unverified"}'])

    def test_no_reconnect_still_fails_loudly(self):
        dead = _Socket(dead=True)
        with self.assertRaisesRegex(RuntimeError, 'websocket_send_unavailable'):
            self.agent(dead).send_host_error(dead, '{}', wait_seconds=0)
        with self.assertRaisesRegex(RuntimeError, 'websocket_send_unavailable'):
            self.agent(None).send_host_error(dead, '{}', wait_seconds=0)


if __name__ == '__main__':
    unittest.main()
