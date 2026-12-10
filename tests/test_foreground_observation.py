import unittest
from unittest import mock

from deskweft import win32


class TestForegroundObservation(unittest.TestCase):
    def test_a_return_to_start_keeps_the_intermediate_event(self):
        callbacks = []

        def install(first, last, module, callback, process, thread, flags):
            callbacks.append(callback)
            return 100

        with (mock.patch.object(win32.user32, "SetWinEventHook", side_effect=install),
              mock.patch.object(win32.user32, "UnhookWinEvent", return_value=1) as remove,
              mock.patch.object(win32.win32gui, "PumpWaitingMessages", return_value=0)):
            with win32.observe_foreground() as evidence:
                callbacks[0](100, 3, 777, 0, 0, 10, 1)
                callbacks[0](100, 3, 123, 0, 0, 11, 2)
        remove.assert_called_once_with(100)
        self.assertTrue(evidence["available"])
        self.assertEqual([event["hwnd"] for event in evidence["events"]], [777, 123])

    def test_failed_hook_is_unavailable(self):
        with mock.patch.object(win32.user32, "SetWinEventHook", return_value=0):
            with win32.observe_foreground() as evidence:
                pass
        self.assertFalse(evidence["available"])
        self.assertEqual(evidence["events"], [])

    def test_event_cap_preserves_signal_that_events_were_discarded(self):
        def install(first, last, module, capture, process, thread, flags):
            for index in range(64):
                capture(100, first, index + 1, 0, 0, 11, index)
            return 100

        with (mock.patch.object(win32.user32, "SetWinEventHook", side_effect=install),
              mock.patch.object(win32.user32, "UnhookWinEvent", return_value=1),
              mock.patch.object(win32.win32gui, "PumpWaitingMessages", return_value=0)):
            with win32.observe_foreground() as evidence:
                pass
        self.assertTrue(evidence["available"])
        self.assertTrue(evidence["truncated"])
        self.assertEqual([event["hwnd"] for event in evidence["events"]], list(range(1, 33)))
