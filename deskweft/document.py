"""Read one URL-verified UIA document using a separate, read-only UIA client."""

from urllib.parse import urlsplit

from comtypes import COMError
from comtypes.client import CreateObject, GetModule
from windows_mcp.uia.controls import Control
from windows_mcp.uia.enums import ControlTypeNames

from . import tree, win32

UIA = GetModule("UIAutomationCore.dll")
MAX_ELEMENTS = 1000
DEFAULT_SCAN = 1000
MAX_SCAN = 10000
MAX_URL = 4096
MAX_FIELD = 2048
MAX_TEXT = 24000
_PROPERTIES = (UIA.UIA_NamePropertyId, UIA.UIA_ControlTypePropertyId,
               UIA.UIA_IsOffscreenPropertyId, UIA.UIA_ValueValuePropertyId,
               UIA.UIA_IsPasswordPropertyId)


class DocumentUnavailable(Exception):
    pass


class _ScanLimit(DocumentUnavailable):
    pass


class _Scan:
    """Bound local element visits per pass, not provider work or IPC time."""

    def __init__(self, client, limit):
        self.client = client
        self.remaining = limit

    def descendants(self, root):
        walker = self.client.RawViewWalker
        pending = [(walker.GetFirstChildElement, root)]
        while pending:
            if self.remaining == 0:
                # Don't fetch one more element just to distinguish EOF at the cap.
                raise _ScanLimit("document scan incomplete")
            fetch, parent = pending.pop()
            node = fetch(parent)
            if not node:
                continue
            self.remaining -= 1
            kind = node.CurrentControlType
            password = node.GetCurrentPropertyValueEx(UIA.UIA_IsPasswordPropertyId, True)
            yield node, kind, password
            pending.append((walker.GetNextSiblingElement, node))
            if kind != UIA.UIA_DocumentControlTypeId and password is False:
                pending.append((walker.GetFirstChildElement, node))


def _client():
    client = CreateObject(UIA.CUIAutomation8, interface=UIA.IUIAutomation2)
    client.AutoSetFocus = False
    if client.AutoSetFocus:
        raise DocumentUnavailable("UIA focus setting unavailable")
    return client


def _valid_url(url):
    if (not isinstance(url, str) or not 0 < len(url) <= MAX_URL
            or any(ord(ch) < 33 or ord(ch) == 127 for ch in url)):
        return False
    try:
        parsed = urlsplit(url)
        if parsed.username is not None or parsed.password is not None:
            return False
        if parsed.scheme in ("http", "https"):
            return bool(parsed.hostname)
        return parsed.scheme == "file" and parsed.path.startswith("/")
    except ValueError:
        return False


def _document(client, hwnd):
    root = client.ElementFromHandle(hwnd)
    if not root:
        raise DocumentUnavailable("document unavailable")
    # Edge's filtered TreeWalker can expose additional Document nodes compared
    # with FindAll. Keep the verified visibility query and count every match,
    # including a visible root. Only the unique element is fetched locally.
    is_visible_doc = (root.CurrentControlType == UIA.UIA_DocumentControlTypeId
                      and not root.CurrentIsOffscreen)
    candidates = root.FindAll(UIA.TreeScope_Descendants, _visible_document_selector(client))
    count = candidates.Length + is_visible_doc
    if count != 1:
        raise DocumentUnavailable("ambiguous document" if count else "document unavailable")
    return root, root if is_visible_doc else candidates.GetElement(0)


def _url(element):
    value = element.GetCurrentPropertyValueEx(UIA.UIA_ValueValuePropertyId, True)
    if not isinstance(value, str) or not value:
        raise DocumentUnavailable("document URL unavailable")
    return value


def _not_password(element):
    return element.GetCurrentPropertyValueEx(UIA.UIA_IsPasswordPropertyId, True) is False


def _visible_document_selector(client):
    return client.CreateAndCondition(
        client.CreatePropertyCondition(UIA.UIA_ControlTypePropertyId,
                                       UIA.UIA_DocumentControlTypeId),
        client.CreatePropertyCondition(UIA.UIA_IsOffscreenPropertyId, False))


def _snapshot(client, document, scan, expected_url, limit):
    cache = client.CreateCacheRequest()
    cache.AutomationElementMode = UIA.AutomationElementMode_None
    cache.TreeScope = UIA.TreeScope_Element
    for prop in _PROPERTIES:
        cache.AddProperty(prop)
    cached = document.BuildUpdatedCache(cache)
    if cached.GetCachedPropertyValueEx(UIA.UIA_ValueValuePropertyId, True) != expected_url:
        raise DocumentUnavailable("cached document URL mismatch")
    if cached.CachedIsOffscreen or cached.CachedControlType != UIA.UIA_DocumentControlTypeId:
        raise DocumentUnavailable("cached document identity mismatch")

    remaining = MAX_TEXT
    truncated = False
    elements = []
    try:
        for node, kind, password in scan.descendants(document):
            if len(elements) == limit or remaining == 0:
                truncated = True
                break
            if password is True:
                # A deliberate exclusion, not truncation of eligible rows.
                continue
            if kind == UIA.UIA_DocumentControlTypeId or password is not False:
                truncated = True
                continue
            row = node.BuildUpdatedCache(cache)
            if (row.CachedControlType != kind
                    or row.GetCachedPropertyValueEx(UIA.UIA_IsPasswordPropertyId, True)
                    is not False):
                raise DocumentUnavailable("document row changed")
            element = {"name": "", "control_type": ControlTypeNames.get(kind, "?"),
                       "offscreen": bool(row.CachedIsOffscreen)}
            for field, value in (("name", row.CachedName), ("value", row.GetCachedPropertyValueEx(
                    UIA.UIA_ValueValuePropertyId, True))):
                if isinstance(value, str):
                    text = value[:min(MAX_FIELD, remaining)]
                    text, replaced = win32._repair_text(text)
                    element[field] = text
                    remaining -= len(text)
                    truncated |= len(text) < len(value) or replaced
            elements.append(element)
    except _ScanLimit:
        truncated = True
    return {"elements": elements, "truncated": truncated}


def _valid_scope(hwnd, url, max_scan):
    return (type(hwnd) is int and 0 < hwnd < 0x10000000 and hwnd != 0xFFFF
            and type(max_scan) is int and 1 <= max_scan <= MAX_SCAN and _valid_url(url))


def _rect(node):
    r = node.CurrentBoundingRectangle
    return [r.left, r.top, r.right - r.left, r.bottom - r.top]


def _select(document, target, scan):
    if target == "":
        return document
    by_id, by_name = [], []
    for node, kind, password in scan.descendants(document):
        if kind == UIA.UIA_DocumentControlTypeId or password is not False:
            continue
        if isinstance(target, str):
            if node.CurrentAutomationId == target:
                by_id.append(node)
            elif node.CurrentName == target and len(by_name) < 2:
                by_name.append(node)
        else:
            getters = {"automation_id": lambda: node.CurrentAutomationId,
                       "name": lambda: node.CurrentName,
                       "control_type": lambda: ControlTypeNames.get(kind, "?"),
                       "native_hwnd": lambda: node.CurrentNativeWindowHandle or 0,
                       "rect": lambda: _rect(node)}
            if all(getters[field]() == value for field, value in target.items()):
                by_id.append(node)
        if len(by_id) > 1:
            raise DocumentUnavailable("ambiguous target")
    matches = by_id or by_name
    if len(matches) != 1:
        raise DocumentUnavailable("ambiguous target" if matches else "target unavailable")
    return matches[0]


def resolve_target(hwnd, expected_url, target, max_scan=DEFAULT_SCAN):
    """Return a direct UIA wrapper and a non-atomic pre-call verifier.

    Run both in the existing UIA worker deadline. Provider calls may block or
    fail; neither COM errors nor timeouts are treated as selector misses.
    """
    if not _valid_scope(hwnd, expected_url, max_scan) or tree.target_error(target):
        raise DocumentUnavailable("invalid arguments")
    if isinstance(target, dict):
        target = {k: list(v) if k == "rect" else v for k, v in target.items()}
    if not win32.user32.IsWindow(hwnd) or not (pid := win32._window_pid(hwnd)):
        raise DocumentUnavailable("no such window")
    client = _client()

    def locate():
        if win32._window_pid(hwnd) != pid:
            raise DocumentUnavailable("window changed")
        scan = _Scan(client, max_scan)
        root, doc = _document(client, hwnd)
        doc_pid = doc.CurrentProcessId
        if not _not_password(doc) or _url(doc) != expected_url:
            raise DocumentUnavailable("document URL or identity mismatch")
        node = _select(doc, target, scan)
        node_pid = node.CurrentProcessId
        current_root = client.ElementFromHandle(hwnd)
        if (win32._window_pid(hwnd) != pid or not current_root
                or not client.CompareElements(root, current_root) or doc.CurrentProcessId != doc_pid
                or doc.CurrentControlType != UIA.UIA_DocumentControlTypeId
                or doc.CurrentIsOffscreen or _url(doc) != expected_url
                or not _not_password(doc) or not _not_password(node)):
            raise DocumentUnavailable("document or target changed")
        return root, doc, doc_pid, node, node_pid

    root, doc, doc_pid, node, node_pid = locate()

    def verify():
        current_root, current, current_pid, selected, selected_pid = locate()
        if (doc_pid != current_pid or node_pid != selected_pid
                or not client.CompareElements(root, current_root)
                or not client.CompareElements(doc, current)
                or not client.CompareElements(node, selected)):
            raise DocumentUnavailable("document or target changed")

    return Control(element=node), verify


def read_document(hwnd, expected_url, max_elements=200, max_scan=DEFAULT_SCAN):
    """Verify one exposed document before and after reading any descendants."""
    def failed(reason, state="completed"):
        return {"ok": False, "hwnd": hwnd, "document_verified": False,
                "reason": reason, "execution_state": state}

    if (not _valid_scope(hwnd, expected_url, max_scan)
            or type(max_elements) is not int or not 0 <= max_elements <= MAX_ELEMENTS):
        return failed("invalid arguments", "not_started")
    if not win32.user32.IsWindow(hwnd) or not (pid := win32._window_pid(hwnd)):
        return failed("no such window", "not_started")

    try:
        client = _client()
        scan = _Scan(client, max_scan)
        _, document = _document(client, hwnd)
        document_pid = document.CurrentProcessId
        if _url(document) != expected_url:
            return failed("document URL mismatch")
        if not _not_password(document):
            return failed("document identity mismatch")
        snapshot = (_snapshot(client, document, scan, expected_url, max_elements)
                    if max_elements else {})
        _, current = _document(client, hwnd)
        if (pid != win32._window_pid(hwnd) or not client.CompareElements(document, current)
                or current.CurrentProcessId != document_pid or _url(current) != expected_url
                or not _not_password(current)):
            return failed("document changed")
    except DocumentUnavailable as error:
        return failed(str(error))
    except (COMError, OSError, ValueError) as error:
        result = failed("document provider error", "unknown")
        result["error_type"] = type(error).__name__
        return result
    return {"ok": True, "hwnd": hwnd, "document_verified": True,
            "document_url": expected_url,
            "execution_state": "completed", **snapshot}
