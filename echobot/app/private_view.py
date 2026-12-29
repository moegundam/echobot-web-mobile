"""Private HTML views carry an account-change hint, never an authorization grant."""
import hashlib
from uuid import uuid4


VIEW_HEADER = "X-EchoBot-View"
CHANGED_HEADER = "X-EchoBot-View-Changed"


def _view_label(page_id: str, owner: str) -> str:
    # A fresh page ID keeps the label out of persistent, cross-page identifiers.
    identity = owner.strip().lower()
    digest = hashlib.sha256(f"{page_id}\0{identity}".encode()).hexdigest()
    return f"{page_id}.{digest}"


def account_changed(label: str, owner: str) -> bool:
    # Older clients omit the hint. The trusted identity and existing role
    # dependencies remain mandatory regardless of whether the hint is present.
    if not label:
        return False
    page_id, _, _ = label.partition(".")
    return not owner or len(page_id) != 32 or label != _view_label(page_id, owner)


def private_html(page: bytes, owner: str) -> bytes:
    tag = _view_label(uuid4().hex, owner)
    meta = f'<meta name="echobot-view" content="{tag}">'.encode()
    if b"<head>" not in page:
        raise ValueError("Missing page head")
    return page.replace(b"<head>", b"<head>" + meta, 1)
