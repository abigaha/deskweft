"""Strict requests must fail at the MCP boundary, before any desktop I/O."""

import json
import unittest
from contextlib import ExitStack
from unittest.mock import patch

from deskweft import server


class StrictBackgroundTests(unittest.TestCase):
    def test_unsafe_routes_never_dispatch_even_with_permission(self):
        calls = [
            ("open_app", {"command": "fixture.exe", "show": False}),
            ("reveal", {"hwnd": 23}),
            ("see", {"hwnd": 23}),
            ("see", {"hwnd": 23, "with_tree": True}),
            ("see", {"hwnd": 23, "with_tree": True, "native_only": True}),
            ("read_document", {"hwnd": 23, "expected_url": "https://fixture.invalid/document"}),
            ("click", {"hwnd": 23, "allow_foreground": True}),
            ("type_text", {"hwnd": 23, "text": "hi"}),
            ("key", {"hwnd": 23, "keys": "Enter"}),
            ("scroll", {"hwnd": 23}),
            ("find_items", {"hwnd": 23}),
            ("invoke_pattern", {"hwnd": 23, "pattern": "ValuePattern", "target": "",
                                "method": "Value"}),
            ("post_message", {"hwnd": 23, "msg": 13, "wait": False}),
            ("private_desktop", {"action": "hide", "allow_foreground": True}),
            ("private_desktop", {"action": "create"}),
        ]
        with ExitStack() as stack:
            for obj, method in [
                (server, "_worker_call"), (server, "_launch"),
                (server.win32, "foreground"), (server.win32, "title"),
                (server.win32, "observe_foreground"), (server.win32, "post_message"),
                (server._launch_module, "force_foreground"),
                (server._desktop_session, "hide"), (server._desktop_session, "create"),
            ]:
                stack.enter_context(patch.object(obj, method, side_effect=AssertionError(method)))
            for name, args in calls:
                with self.subTest(name=name, args=args):
                    reply = getattr(server, name)(strict_background=True, **args)
                    if name == "see":
                        reply = json.loads(reply[0].text)
                    self.assertFalse(reply["ok"])
                    self.assertEqual(reply["reason"], "background protection unavailable")
                    self.assertEqual(reply["execution_state"], "not_started")
                    self.assertFalse(reply["retry_safe"])

    def test_strict_allows_native_metadata_only(self):
        observed = {"ok": True, "meta": {"native_children": []}, "png": None}
        with patch.object(server, "_worker_call", return_value=observed) as worker:
            result = server.see(23, native_only=True, strict_background=True)
        self.assertEqual(json.loads(result[0].text)["native_children"], [])
        self.assertTrue(worker.call_args.args[1]["native_only"])
        self.assertFalse(worker.call_args.args[1]["with_tree"])

    def test_strict_allows_desktop_status_without_switch(self):
        with patch.object(server._desktop_session, "status",
                          return_value={"ok": True, "visible_desktop": "A"}) as status, \
             patch.object(server._desktop_session, "visible_desktop", return_value="A"):
            result = server.private_desktop("status", strict_background=True)
        status.assert_called_once_with()
        self.assertEqual(result["visible_desktop"], "A")
