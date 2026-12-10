"""Bind a pattern call to a verified document instead of the window tree."""

import unittest
from unittest.mock import Mock, patch

from deskweft import act, document, server


URL = "https://fixture.invalid/document#current"
ACTION = {"hwnd": 23, "pattern": "InvokePattern", "target": {"automation_id": "next"},
          "method": "Invoke", "allow_foreground": True}


class ScopedInvokeTests(unittest.TestCase):
    def test_unscoped_large_window_fails_but_scoped_control_dispatches_once(self):
        control = object()
        events = []
        provider = Mock(Invoke=Mock(side_effect=lambda: events.append("invoke")))
        with patch.object(act.tree, "read_detailed", return_value={
            "elements": [], "identity_complete": False,
        }) as whole_tree, patch.object(document, "resolve_target", create=True,
                                       return_value=(control, lambda: events.append("recheck"))
                                       ) as scope, patch.object(
            act.tree, "pattern_detailed",
            return_value={"ok": True, "canonical": "InvokePattern", "pattern_id": 10000,
                          "value": provider},
        ) as pattern:
            legacy = act.invoke_pattern(**ACTION)
            self.assertEqual(legacy["reason"], "tree incomplete")
            result = act.invoke_pattern(**ACTION, expected_url=URL, max_scan=12)
        self.assertTrue(result["ok"])
        self.assertTrue(result["document_verified_before_call"])
        self.assertFalse(result["effect_verified"])
        self.assertEqual(events, ["recheck", "invoke"])
        scope.assert_called_once_with(23, URL, ACTION["target"], 12)
        whole_tree.assert_called_once()
        pattern.assert_called_once_with(control, "InvokePattern")

    def test_a_document_change_during_resolution_prevents_invoking(self):
        verify = Mock(side_effect=document.DocumentUnavailable("document changed"))
        provider = Mock()
        with patch.object(document, "resolve_target", create=True,
                          return_value=(object(), verify)), patch.object(
            act.tree, "pattern_detailed",
            return_value={"ok": True, "canonical": "InvokePattern", "pattern_id": 10000,
                          "value": provider},
        ):
            result = act.invoke_pattern(**ACTION, expected_url=URL)
        self.assertEqual(result["execution_state"], "not_started")
        self.assertEqual(result["reason"], "document changed")
        provider.Invoke.assert_not_called()

    def test_scoped_call_refuses_unscoped_control_arguments(self):
        with patch.object(document, "resolve_target", create=True) as scope:
            result = act.invoke_pattern(
                **ACTION, expected_url=URL,
                args=[{"$control": {"hwnd": 23, "name": "other"}}],
            )
        self.assertEqual(result["reason"], "invalid arguments")
        scope.assert_not_called()

    def test_mcp_forwards_scope_and_scan_budget(self):
        with patch.object(server, "_worker_call", return_value={"ok": True}) as worker:
            server.invoke_pattern(**ACTION, expected_url=URL, max_scan=6)
        self.assertEqual(worker.call_args.args[1]["expected_url"], URL)
        self.assertEqual(worker.call_args.args[1]["max_scan"], 6)

    def test_worker_timeout_is_not_an_invitation_to_retry_the_action(self):
        unknown = {"ok": False, "reason": "timeout", "execution_state": "unknown",
                   "retry_safe": False}
        with patch.object(server.uia_worker, "call", return_value=unknown) as worker:
            result = server.invoke_pattern(**ACTION, expected_url=URL)
        worker.assert_called_once()
        self.assertEqual(result["execution_state"], "unknown")
        self.assertFalse(result["retry_safe"])

    def test_provider_timeout_is_unknown_during_resolution_or_before_call(self):
        for before_call in (False, True):
            with self.subTest(before_call=before_call):
                verify = Mock(side_effect=TimeoutError)
                pattern = Mock(Invoke=Mock())
                with patch.object(
                    document, "resolve_target",
                    return_value=(object(), verify), side_effect=None if before_call else TimeoutError,
                ), patch.object(act.tree, "pattern_detailed", return_value={
                    "ok": True, "canonical": "InvokePattern", "pattern_id": 10000, "value": pattern,
                }):
                    result = act.invoke_pattern(**ACTION, expected_url=URL)
                self.assertEqual(result["execution_state"], "unknown")
                self.assertFalse(result["retry_safe"])
                pattern.Invoke.assert_not_called()

    def test_scroll_into_view_reporting_false_is_not_success(self):
        pattern = Mock(ScrollIntoView=Mock(return_value=False))
        with patch.object(document, "resolve_target", return_value=(object(), lambda: None)), \
                patch.object(act.tree, "pattern_detailed", return_value={
                    "ok": True, "canonical": "ScrollItemPattern", "pattern_id": 10017,
                    "value": pattern,
                }):
            result = act.invoke_pattern(
                **{**ACTION, "pattern": "ScrollItemPattern", "method": "ScrollIntoView"},
                expected_url=URL,
            )
        self.assertFalse(result["ok"])
        self.assertTrue(result["call_completed"])
        self.assertEqual(result["reason"], "provider reported false")
