"""Read one URL-verified UIA document using a separate, read-only UIA client."""

from itertools import islice
from urllib.parse import urlsplit

from comtypes import COMError
from comtypes.client import CreateObject, GetModule
from windows_mcp.uia.enums import ControlTypeNames

from . import win32

UIA = GetModule("UIAutomationCore.dll")
MAX_ELEMENTS = 1000
MAX_URL = 4096
MAX_FIELD = 2048
MAX_TEXT = 24000
_PROPERTIES = (UIA.UIA_NamePropertyId, UIA.UIA_ControlTypePropertyId,
               UIA.UIA_IsOffscreenPropertyId, UIA.UIA_ValueValuePropertyId,
               UIA.UIA_IsPasswordPropertyId)


class DocumentUnavailable(Exception):
    pass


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


def _document(client, hwnd, selector):
    root = client.ElementFromHandle(hwnd)
    if not root:
        raise DocumentUnavailable("document unavailable")
    is_visible_doc = (root.CurrentControlType == UIA.UIA_DocumentControlTypeId
                      and not root.CurrentIsOffscreen)
    candidates = root.FindAll(UIA.TreeScope_Descendants, selector)
    count = candidates.Length + is_visible_doc
    if count != 1:
        raise DocumentUnavailable("ambiguous document" if count else "document unavailable")
    return root if is_visible_doc else candidates.GetElement(0)


def _url(element):
    value = element.GetCurrentPropertyValueEx(UIA.UIA_ValueValuePropertyId, True)
    if not isinstance(value, str) or not value:
        raise DocumentUnavailable("document URL unavailable")
    return value


def _cached_children(element):
    children = element.GetCachedChildren()
    if children:
        for index in range(children.Length):
            yield children.GetElement(index)


def _cached_rows(document):
    pending = [_cached_children(document)]
    while pending:
        row = next(pending[-1], None)
        if row is None:
            pending.pop()
            continue
        kind = row.CachedControlType
        yield row, kind
        if kind != UIA.UIA_DocumentControlTypeId:
            pending.append(_cached_children(row))


def _snapshot(client, document, is_document, expected_url, limit):
    cache = client.CreateCacheRequest()
    cache.AutomationElementMode = UIA.AutomationElementMode_None
    cache.TreeScope = UIA.TreeScope_Element | UIA.TreeScope_Descendants
    # Retain document boundaries so a frame's rows cannot be attributed to the outer URL.
    cache.TreeFilter = client.CreateOrCondition(is_document, client.CreatePropertyCondition(
        UIA.UIA_IsPasswordPropertyId, False))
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
    for index, (row, kind) in enumerate(islice(_cached_rows(cached), limit + 1)):
        if index == limit or remaining == 0:
            truncated = True
            break
        if kind == UIA.UIA_DocumentControlTypeId:
            truncated = True
            continue
        if row.GetCachedPropertyValueEx(UIA.UIA_IsPasswordPropertyId, True) is not False:
            continue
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
    return {"elements": elements, "truncated": truncated}


def read_document(hwnd, expected_url, max_elements=200):
    """Verify one exposed document before and after reading any descendants."""
    def failed(reason, state="completed"):
        return {"ok": False, "hwnd": hwnd, "document_verified": False,
                "reason": reason, "execution_state": state}

    if (type(hwnd) is not int or not 0 < hwnd < 0x10000000 or hwnd == 0xFFFF
            or type(max_elements) is not int or not 0 <= max_elements <= MAX_ELEMENTS
            or not _valid_url(expected_url)):
        return failed("invalid arguments", "not_started")
    if not win32.user32.IsWindow(hwnd) or not (pid := win32._window_pid(hwnd)):
        return failed("no such window", "not_started")

    try:
        client = _client()
        is_document = client.CreatePropertyCondition(UIA.UIA_ControlTypePropertyId,
                                                     UIA.UIA_DocumentControlTypeId)
        selector = client.CreateAndCondition(is_document, client.CreatePropertyCondition(
            UIA.UIA_IsOffscreenPropertyId, False))
        document = _document(client, hwnd, selector)
        if _url(document) != expected_url:
            return failed("document URL mismatch")
        snapshot = (_snapshot(client, document, is_document, expected_url, max_elements)
                    if max_elements else {})
        current = _document(client, hwnd, selector)
        if (pid != win32._window_pid(hwnd) or not client.CompareElements(document, current)
                or _url(current) != expected_url):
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
