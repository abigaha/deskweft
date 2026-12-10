"""Verify identity before exposing an accessibility snapshot to an MCP client."""

from types import SimpleNamespace
import unittest
from unittest import mock

from comtypes import COMError
from comtypes.client import GetModule
from fastmcp import Client
from windows_mcp.uia.controls import Control

from deskweft import document, server, tree, uia_worker, win32
from test_tree import FakeElement


URL = "https://example.test/exam#/submission/one"
UIA = GetModule("UIAutomationCore.dll")


def collection(rows):
    return SimpleNamespace(Length=len(rows), GetElement=rows.__getitem__)


def visible_documents(nodes):
    for node in nodes:
        if node.CurrentControlType == UIA.UIA_DocumentControlTypeId and not node.CurrentIsOffscreen:
            yield node
        yield from visible_documents(node.children)


class Row:
    def __init__(self, name, *, password=False, control_type=UIA.UIA_TextControlTypeId,
                 offscreen=False, value=None, children=()):
        self.CachedName = name
        self.CachedControlType = control_type
        self.CachedIsOffscreen = offscreen
        self.CachedIsPassword = password
        self.value = value
        self.children = children

    def GetCachedPropertyValueEx(self, prop, ignore_default):
        if prop == UIA.UIA_IsPasswordPropertyId:
            return self.CachedIsPassword
        return self.value

    def GetCachedChildren(self):
        return collection(self.children)


class Node(Row):
    CurrentProcessId = 7
    CurrentNativeWindowHandle = 0

    def __init__(self, name, *, automation_id="", rect=(0, 0, 10, 20), **kwargs):
        super().__init__(name, **kwargs)
        self.CurrentName = name
        self.CurrentAutomationId = automation_id
        x, y, width, height = rect
        self.CurrentBoundingRectangle = SimpleNamespace(
            left=x, top=y, right=x + width, bottom=y + height)
        self.CurrentControlType = self.CachedControlType
        self.CurrentIsOffscreen = self.CachedIsOffscreen

    GetCurrentPropertyValueEx = Row.GetCachedPropertyValueEx

    def FindAll(self, scope, selector):
        if scope != UIA.TreeScope_Descendants:
            raise AssertionError("expected descendant document identity query")
        return collection(list(visible_documents(self.children)))

    def BuildUpdatedCache(self, cache):
        if cache.TreeScope != UIA.TreeScope_Element:
            raise AssertionError("whole subtree cached")
        if self.CachedIsPassword is not False:
            raise AssertionError("unsafe row cached")
        return self


class Walker:
    def __init__(self):
        self.siblings = {}
        self.visits = []

    def GetFirstChildElement(self, parent):
        return self._at(parent, 0)

    def GetNextSiblingElement(self, node):
        parent, index = self.siblings[node]
        return self._at(parent, index + 1)

    def _at(self, parent, index):
        if index >= len(parent.children):
            return None
        node = parent.children[index]
        self.siblings[node] = (parent, index)
        self.visits.append(node)
        return node


class Document:
    CurrentControlType = UIA.UIA_DocumentControlTypeId
    CurrentIsOffscreen = False
    CurrentName = "Submission"
    CurrentProcessId = 7

    def __init__(self, url=URL, names=("Question A", "Answer A"), *,
                 cached_url=None, exposed=()):
        self.url = url
        self.cached_url = url if cached_url is None else cached_url
        self.exposed = exposed
        self.rows = [Node(name, offscreen=i > 0) for i, name in enumerate(names)]
        self.reads = 0

    def GetCurrentPropertyValueEx(self, prop, ignore_default):
        if prop == UIA.UIA_IsPasswordPropertyId:
            return False
        return self.url

    @property
    def children(self):
        return self.rows

    def FindAll(self, scope, selector):
        return collection(self.exposed or list(visible_documents(self.children)))

    def BuildUpdatedCache(self, cache):
        if cache.TreeScope != UIA.TreeScope_Element:
            raise AssertionError("whole subtree cached")
        self.reads += 1
        return Row(self.CurrentName, value=self.cached_url,
                   control_type=self.CurrentControlType, children=self.rows)


class TestReadDocument(unittest.TestCase):
    def read(self, *roots, **arguments):
        from deskweft import document
        client = mock.Mock()
        client.RawViewWalker = Walker()
        client.ElementFromHandle.side_effect = roots
        client.CompareElements.side_effect = lambda first, second: first is second
        with mock.patch.object(document, "_client", return_value=client), \
             mock.patch.object(win32.user32, "IsWindow", return_value=True), \
             mock.patch.object(win32, "_window_pid", return_value=7), \
             mock.patch.object(win32, "grab", side_effect=AssertionError("unexpected capture")):
            call = uia_worker._make_dispatch()["read_document"]
            return call(hwnd=23, expected_url=URL, **arguments)

    def test_read_is_bound_to_exact_document_and_includes_offscreen_rows(self):
        doc = Document()
        result = self.read(doc, doc)
        self.assertTrue(result["document_verified"], result)
        self.assertEqual(result["document_url"], URL)
        self.assertEqual(result["elements"], [
            {"name": "Question A", "control_type": "TextControl", "offscreen": False},
            {"name": "Answer A", "control_type": "TextControl", "offscreen": True},
        ])
        self.assertFalse(result["truncated"])
        self.assertEqual(doc.reads, 1)

    def test_identity_only_does_not_read_content(self):
        doc = Document()
        result = self.read(doc, doc, max_elements=0)
        self.assertTrue(result["document_verified"], result)
        self.assertNotIn("elements", result)
        self.assertNotIn("document_title", result)
        self.assertEqual(doc.reads, 0)

    def test_different_fragment_rejects_before_content_is_read(self):
        doc = Document(URL.replace("/one", "/two"))
        result = self.read(doc)
        self.assertEqual(result["reason"], "document URL mismatch")
        self.assertFalse(result["document_verified"])
        self.assertNotIn("elements", result)
        self.assertNotIn(doc.url, str(result))
        self.assertEqual(doc.reads, 0)

    def test_two_exposed_documents_are_ambiguous(self):
        root = Node("host", control_type=UIA.UIA_WindowControlTypeId,
                    children=[Document(), Document()])
        result = self.read(root)
        self.assertEqual(result["reason"], "ambiguous document")
        self.assertNotIn("elements", result)

    def test_cached_url_mismatch_discards_body_even_if_endpoints_match(self):
        doc = Document(cached_url=URL.replace("/one", "/two"), names=("Wrong answer",))
        result = self.read(doc, doc)
        self.assertFalse(result["document_verified"])
        self.assertNotIn("elements", result)
        self.assertNotIn("Wrong answer", str(result))

    def test_visible_root_document_also_counts_visible_document_descendants(self):
        doc = Document(exposed=(Document(),))
        result = self.read(doc, doc, max_elements=0)
        self.assertEqual(result["reason"], "ambiguous document")
        self.assertFalse(result["document_verified"])
        self.assertEqual(doc.reads, 0)

    def test_password_and_unknown_password_rows_supply_no_text(self):
        doc = Document()
        doc.rows += [
            Node("password name", password=True, value="password value"),
            Node("unknown name", password=None, value="unknown value"),
        ]
        result = self.read(doc, doc)
        self.assertTrue(result["document_verified"], result)
        self.assertNotIn("document_title", result)
        self.assertEqual([row["name"] for row in result["elements"]],
                         ["Question A", "Answer A"])
        self.assertNotIn("password value", str(result))
        self.assertNotIn("unknown value", str(result))
        self.assertTrue(result["truncated"])

    def test_confirmed_password_omission_does_not_truncate_eligible_rows(self):
        doc = Document()
        doc.rows.insert(1, Node("password name", password=True, value="password value"))
        result = self.read(doc, doc)
        self.assertFalse(result["truncated"], result)
        self.assertEqual([row["name"] for row in result["elements"]],
                         ["Question A", "Answer A"])

    def test_nested_document_branch_is_not_returned_as_the_outer_page(self):
        doc = Document()
        doc.rows.append(Node("Nested", control_type=UIA.UIA_DocumentControlTypeId,
                             offscreen=True, children=[Node("Different page answer")]))
        result = self.read(doc, doc)
        self.assertTrue(result["document_verified"], result)
        self.assertTrue(result["truncated"])
        self.assertEqual([row["name"] for row in result["elements"]],
                         ["Question A", "Answer A"])
        self.assertNotIn("Different page answer", str(result))

    def test_new_document_with_same_url_discards_partial_snapshot(self):
        before, after = Document(), Document()
        result = self.read(before, after)
        self.assertEqual(result["reason"], "document changed")
        self.assertNotIn("elements", result)
        self.assertEqual(before.reads, 1)

    def test_row_and_text_budgets_are_explicit(self):
        doc = Document(names=("a" * 5000, "second row"))
        result = self.read(doc, doc, max_elements=1)
        self.assertTrue(result["truncated"])
        self.assertEqual(len(result["elements"]), 1)
        self.assertEqual(len(result["elements"][0]["name"]), 2048)

    def test_scan_budget_caps_local_visits_without_caching_a_whole_document(self):
        doc = Document(names=[""] * 500)
        result = self.read(doc, doc, max_scan=3)
        self.assertTrue(result["document_verified"], result)
        self.assertTrue(result["truncated"], result)
        self.assertEqual(len(result["elements"]), 3)


class TestResolveDocumentTarget(unittest.TestCase):
    def setUp(self):
        self.client = mock.Mock()
        self.client.RawViewWalker = Walker()
        self.client.CompareElements.side_effect = lambda first, second: first is second
        for owner, field, args in (
            (document, "_client", {"return_value": self.client}),
            (win32.user32, "IsWindow", {"return_value": True}),
            (win32, "_window_pid", {"return_value": 7}),
        ):
            patch = mock.patch.object(owner, field, **args)
            self.addCleanup(patch.stop)
            patch.start()

    def resolve(self, target, max_scan=20, hwnd=23):
        return document.resolve_target(hwnd, URL, target, max_scan)

    def test_content_root_bypasses_large_host_for_non_native_control(self):
        doc = Document(names=())
        button = Node("Next", automation_id="next", control_type=UIA.UIA_ButtonControlTypeId)
        doc.rows = [Node("group", children=[button])]
        host = Node("host", children=[Node(str(i)) for i in range(100)] + [doc])
        self.client.ElementFromHandle.side_effect = {23: host, 24: doc}.__getitem__
        control, verify = self.resolve("next", max_scan=5)
        self.assertIs(control.Element, button)
        verify()
        self.client.CreateTreeWalker.assert_not_called()
        self.assertEqual(self.client.RawViewWalker.visits, [doc.rows[0], button] * 2)
        self.client.RawViewWalker.visits.clear()
        control, verify = self.resolve("next", max_scan=5, hwnd=24)
        self.assertIsInstance(control, Control)
        self.assertIs(control.Element, button)
        self.assertEqual(control.Element.CurrentNativeWindowHandle, 0)
        verify()
        self.assertEqual(self.client.RawViewWalker.visits, [doc.rows[0], button] * 2)

    def test_existing_skill_tree_route_requires_a_separately_addressable_root(self):
        button = FakeElement(name="Next", automation_id="next", native=0)
        content = FakeElement(children=[button])
        host = FakeElement(children=[FakeElement(name=str(i)) for i in range(100)]
                           + [content])
        with mock.patch.object(tree, "ControlFromHandle", side_effect={23: host,
                                                                     24: content}.__getitem__):
            full_host = tree.read_detailed(23, max_elements=5)
            self.assertEqual(tree.resolve(full_host, "next")["reason"], "tree incomplete")
            local = tree.read_detailed(24, max_elements=5)
            self.assertIs(tree.resolve(local, "next")["element"]["_el"], button)

    def test_selector_and_exact_id_priority_do_not_walk_nested_or_password_branches(self):
        doc = Document(names=())
        button = Node("Go", automation_id="next")
        secret = Node("secret", password=True, children=[Node("other", automation_id="next")])
        nested = Document(names=())
        nested.CurrentIsOffscreen = True
        nested.rows = [Node("other", automation_id="next")]
        doc.rows = [Node("next"), button, secret, nested]
        self.client.ElementFromHandle.return_value = doc
        for target in ("next", {"name": "Go", "control_type": "TextControl",
                                "automation_id": "next", "rect": [0, 0, 10, 20]}, ""):
            control, verify = self.resolve(target)
            self.assertIs(control.Element, doc if target == "" else button)
            verify()
        for target in ("ex", "secret", {"name": "Go", "rect": [0, 0, 12, 20]}):
            with self.assertRaises(document.DocumentUnavailable):
                self.resolve(target)

    def test_candidate_is_not_accepted_on_incomplete_scan_or_duplicate(self):
        doc = Document(names=())
        doc.rows = [Node("button", automation_id="next") for _ in range(40)]
        self.client.ElementFromHandle.return_value = doc
        with self.assertRaisesRegex(document.DocumentUnavailable, "scan"):
            self.resolve("next", max_scan=1)
        self.assertEqual(len(self.client.RawViewWalker.visits), 1)
        with self.assertRaisesRegex(document.DocumentUnavailable, "ambiguous"):
            self.resolve("next", max_scan=100)

    def test_verify_refuses_late_duplicate_replacement_pid_or_url(self):
        for change in ("duplicate", "replacement", "pid", "window pid", "document pid",
                       "url", "document"):
            with self.subTest(change=change):
                doc = Document(names=())
                doc.rows = [Node("Next")]
                self.client.ElementFromHandle.return_value = doc
                control, verify = self.resolve("Next")
                self.assertIs(control.Element, doc.rows[0])
                if change == "duplicate":
                    doc.rows.append(Node("Next"))
                elif change == "replacement":
                    doc.rows = [Node("Next")]
                elif change == "pid":
                    doc.rows[0].CurrentProcessId = 9
                elif change == "window pid":
                    win32._window_pid.return_value = 9
                elif change == "document pid":
                    doc.CurrentProcessId = 9
                elif change == "url":
                    doc.url = URL + "-changed"
                else:
                    self.client.ElementFromHandle.return_value = Document()
                with self.assertRaises(document.DocumentUnavailable):
                    verify()
                win32._window_pid.return_value = 7

    def test_verify_does_not_turn_com_error_or_timeout_into_a_selector_miss(self):
        doc = Document()
        self.client.ElementFromHandle.return_value = doc
        _, verify = self.resolve("")
        for error in (COMError(-1, "provider closed", None), TimeoutError("provider timeout")):
            self.client.ElementFromHandle.side_effect = error
            with self.assertRaises(type(error)):
                verify()


class TestDocumentTransport(unittest.IsolatedAsyncioTestCase):
    async def test_mcp_returns_verified_document_and_separate_foreground_evidence(self):
        with (mock.patch.object(server.uia_worker, "call", return_value={
                 "ok": True, "document_verified": True, "document_url": URL}),
              mock.patch.object(server.uia_worker, "close")):
            async with Client(server.mcp) as client:
                reply = await client.call_tool("read_document", {
                    "hwnd": 23, "expected_url": URL, "max_elements": 0})
        self.assertTrue(reply.structured_content["document_verified"])
        self.assertEqual(reply.structured_content["document_url"], URL)
        self.assertIn("foreground_observation", reply.structured_content)
        self.assertEqual([block.type for block in reply.content], ["text"])
