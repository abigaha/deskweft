"""Verify identity before exposing an accessibility snapshot to an MCP client."""

from types import SimpleNamespace
import unittest
from unittest import mock

from comtypes.client import GetModule
from fastmcp import Client

from deskweft import server, uia_worker, win32


URL = "https://example.test/exam#/submission/one"
UIA = GetModule("UIAutomationCore.dll")


def collection(rows):
    return SimpleNamespace(Length=len(rows), GetElement=rows.__getitem__)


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


class Document:
    CurrentControlType = UIA.UIA_DocumentControlTypeId
    CurrentIsOffscreen = False
    CurrentName = "Submission"

    def __init__(self, url=URL, names=("Question A", "Answer A"), *,
                 cached_url=None, exposed=()):
        self.url = url
        self.cached_url = url if cached_url is None else cached_url
        self.exposed = exposed
        self.rows = [Row(name, offscreen=i > 0) for i, name in enumerate(names)]
        self.reads = 0

    def GetCurrentPropertyValueEx(self, prop, ignore_default):
        return self.url

    def FindAll(self, scope, selector):
        return collection(self.exposed)

    def BuildUpdatedCache(self, cache):
        self.reads += 1
        return Row(self.CurrentName, value=self.cached_url,
                   control_type=self.CurrentControlType, children=self.rows)


class TestReadDocument(unittest.TestCase):
    def read(self, *roots, **arguments):
        from deskweft import document
        client = mock.Mock()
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
        root = SimpleNamespace(CurrentControlType=UIA.UIA_WindowControlTypeId,
                               FindAll=lambda *args: SimpleNamespace(Length=2))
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
            Row("password name", password=True, value="password value"),
            Row("unknown name", password=None, value="unknown value"),
        ]
        result = self.read(doc, doc)
        self.assertTrue(result["document_verified"], result)
        self.assertNotIn("document_title", result)
        self.assertEqual([row["name"] for row in result["elements"]],
                         ["Question A", "Answer A"])
        self.assertNotIn("password value", str(result))
        self.assertNotIn("unknown value", str(result))

    def test_nested_document_branch_is_not_returned_as_the_outer_page(self):
        doc = Document()
        doc.rows.append(Row("Nested", control_type=UIA.UIA_DocumentControlTypeId,
                            offscreen=True, children=[Row("Different page answer")]))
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
