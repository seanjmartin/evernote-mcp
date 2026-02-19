# Copyright (c) 2026 Sean Martin. MIT License. See LICENSE file.
"""
ENML ↔ Markdown bidirectional conversion + en-crypt decryption.

ENML (Evernote Markup Language) is a strict XHTML subset used by Evernote.
This module converts between ENML and Markdown so the MCP tools can
accept/return Markdown while the Evernote API works with ENML internally.
"""

import re
import base64
import hashlib
import logging
import xml.etree.ElementTree as ET
from typing import Optional

from markdownify import MarkdownConverter
from markdown_it import MarkdownIt

logger = logging.getLogger(__name__)

# ══════════════════════════════════════════════════════════════════════
#  ENML → Markdown
# ══════════════════════════════════════════════════════════════════════

class _ENMLToMarkdown(MarkdownConverter):
    """Custom markdownify converter that handles Evernote-specific tags."""

    def __init__(self, resources: list[dict] | None = None,
                 passphrase: str | None = None, **kwargs):
        super().__init__(**kwargs)
        # Build hash→filename map from resource metadata
        self._filenames: dict[str, str] = {}
        if resources:
            for r in resources:
                h = r.get("hash", "")
                fn = r.get("filename") or r.get("mime", "attachment")
                if h:
                    self._filenames[h] = fn
        self._passphrase = passphrase

    def convert_en_media(self, el, text, parent_tags):
        hash_val = el.get("hash", "")
        mime = el.get("type", "")
        filename = self._filenames.get(hash_val, hash_val[:12] if hash_val else "attachment")
        # Use image syntax for images, link syntax for other files
        if mime.startswith("image/"):
            return f"![{filename}](evernote-resource:{hash_val})"
        return f"[{filename}](evernote-resource:{hash_val})"

    def convert_en_todo(self, el, text, parent_tags):
        checked = el.get("checked", "false") == "true"
        return "[x] " if checked else "[ ] "

    def convert_en_crypt(self, el, text, parent_tags):
        hint = el.get("hint", "")
        payload = (el.string or "").strip() if el.string else ""

        if self._passphrase and payload:
            try:
                decrypted = decrypt_en_crypt(payload, self._passphrase)
                return f"\n\n{decrypted}\n\n"
            except Exception as e:
                logger.warning("Decryption failed: %s", e)
                return f"[Decryption failed: {e}]"

        hint_text = f' — hint: "{hint}"' if hint else ""
        return f"[Encrypted content{hint_text}]"


def enml_to_markdown(
    enml: str,
    resources: list[dict] | None = None,
    passphrase: str | None = None,
) -> str:
    """Convert ENML note content to Markdown.

    Args:
        enml: Raw ENML string from the Evernote API.
        resources: List of resource metadata dicts (with hash, filename, mime).
        passphrase: If provided, decrypt <en-crypt> blocks inline.

    Returns:
        Markdown string.
    """
    # Strip XML declaration and DOCTYPE — markdownify wants plain HTML
    cleaned = re.sub(r'<\?xml[^?]*\?>', '', enml)
    cleaned = re.sub(r'<!DOCTYPE[^>]*>', '', cleaned)
    # Strip the outer <en-note> wrapper
    cleaned = re.sub(r'^\s*<en-note[^>]*>', '', cleaned)
    cleaned = re.sub(r'</en-note>\s*$', '', cleaned)

    converter = _ENMLToMarkdown(
        resources=resources,
        passphrase=passphrase,
        heading_style="atx",
        bullets="-",
        strip=["font"],
    )
    md = converter.convert(cleaned)
    # Clean up excessive blank lines
    md = re.sub(r'\n{3,}', '\n\n', md)
    return md.strip()


# ══════════════════════════════════════════════════════════════════════
#  Markdown → ENML
# ══════════════════════════════════════════════════════════════════════

# Tags that ENML does NOT allow (must be stripped)
_ENML_DISALLOWED_TAGS = {
    "html", "head", "body", "script", "style", "form", "input", "button",
    "select", "textarea", "applet", "base", "embed", "object", "frame",
    "frameset", "iframe", "link", "meta", "param",
}

# Attributes that ENML does NOT allow
_ENML_DISALLOWED_ATTRS = {
    "class", "id", "onclick", "ondblclick", "onmousedown", "onmouseup",
    "onmouseover", "onmousemove", "onmouseout", "onkeypress", "onkeydown",
    "onkeyup", "onfocus", "onblur", "onload", "onunload", "onsubmit",
    "onreset", "onselect", "onchange",
}

ENML_HEADER = (
    '<?xml version="1.0" encoding="UTF-8"?>'
    '<!DOCTYPE en-note SYSTEM "http://xml.evernote.com/pub/enml2.dtd">'
)


def markdown_to_enml(
    markdown: str,
    resource_map: dict[str, str] | None = None,
) -> str:
    """Convert Markdown to valid ENML.

    Args:
        markdown: Markdown content.
        resource_map: Optional {hash: mime_type} for resolving en-media types.

    Returns:
        Complete ENML string ready for the Evernote API.
    """
    resource_map = resource_map or {}

    # Render Markdown → HTML
    md = MarkdownIt("commonmark", {"html": True}).enable("table")
    html = md.render(markdown)

    # Convert checkbox syntax to en-todo tags
    # Handle both - [ ] and - [x] patterns in list items
    html = re.sub(
        r'<li>\s*\[x\]\s*',
        '<li><en-todo checked="true"/>',
        html,
    )
    html = re.sub(
        r'<li>\s*\[ \]\s*',
        '<li><en-todo checked="false"/>',
        html,
    )

    # Convert evernote-resource references back to en-media tags
    # Image syntax: ![...](evernote-resource:hash)
    def _replace_img_resource(m):
        hash_val = m.group(1)
        mime = resource_map.get(hash_val, "application/octet-stream")
        return f'<en-media type="{mime}" hash="{hash_val}"/>'

    html = re.sub(
        r'<img[^>]*src="evernote-resource:([a-f0-9]+)"[^>]*/?>',
        _replace_img_resource,
        html,
    )
    # Link syntax: <a href="evernote-resource:hash">...</a>
    def _replace_link_resource(m):
        hash_val = m.group(1)
        mime = resource_map.get(hash_val, "application/octet-stream")
        return f'<en-media type="{mime}" hash="{hash_val}"/>'

    html = re.sub(
        r'<a[^>]*href="evernote-resource:([a-f0-9]+)"[^>]*>[^<]*</a>',
        _replace_link_resource,
        html,
    )

    # Sanitize: remove disallowed tags (keep their content)
    for tag in _ENML_DISALLOWED_TAGS:
        html = re.sub(rf'</?{tag}[^>]*>', '', html, flags=re.IGNORECASE)

    # Sanitize: remove disallowed attributes
    for attr in _ENML_DISALLOWED_ATTRS:
        html = re.sub(rf'\s+{attr}="[^"]*"', '', html, flags=re.IGNORECASE)
        html = re.sub(rf"\s+{attr}='[^']*'", '', html, flags=re.IGNORECASE)

    # Ensure self-closing tags are properly formatted for XML
    # br, hr, img, en-media, en-todo need to be self-closing
    for tag in ("br", "hr", "img", "en-media", "en-todo"):
        # <br> → <br/>
        html = re.sub(rf'<({tag}(?:\s[^>]*)?)(?<!/)>', rf'<\1/>', html)

    # Wrap in en-note
    enml = f"{ENML_HEADER}<en-note>{html}</en-note>"

    # Validate as well-formed XML
    try:
        ET.fromstring(enml)
    except ET.ParseError as e:
        logger.warning("ENML validation failed: %s — attempting cleanup", e)
        # Fallback: wrap plain text in a simple en-note
        escaped = markdown.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        enml = f'{ENML_HEADER}<en-note><pre>{escaped}</pre></en-note>'

    return enml


# ══════════════════════════════════════════════════════════════════════
#  en-crypt Decryption
# ══════════════════════════════════════════════════════════════════════

def decrypt_en_crypt(base64_payload: str, passphrase: str) -> str:
    """Decrypt an Evernote <en-crypt> payload.

    Format (after base64 decode):
        ENC0 (4 bytes) + salt (16) + salthmac (16) + IV (16) + ciphertext + HMAC (32)

    Crypto:
        Key derivation: PBKDF2-SHA256, 50000 iterations, 16-byte key
        Encryption: AES-128-CBC
        Authentication: HMAC-SHA256

    Args:
        base64_payload: The base64-encoded content of the <en-crypt> tag.
        passphrase: User's encryption passphrase.

    Returns:
        Decrypted plaintext string.

    Raises:
        ValueError: If payload format is invalid or passphrase is wrong.
    """
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    from cryptography.hazmat.primitives import hashes, padding
    from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
    import hmac as hmac_module

    raw = base64.b64decode(base64_payload)

    # Parse header
    if len(raw) < 84:  # 4 + 16 + 16 + 16 + at least 1 byte + 32
        raise ValueError("Payload too short to be a valid en-crypt block")

    magic = raw[:4]
    if magic != b"ENC0":
        raise ValueError(f"Invalid magic header: {magic!r} (expected b'ENC0')")

    salt = raw[4:20]
    salthmac = raw[20:36]
    iv = raw[36:52]
    ciphertext = raw[52:-32]
    expected_hmac = raw[-32:]

    passphrase_bytes = passphrase.encode("utf-8")

    # Derive encryption key
    kdf = PBKDF2HMAC(
        algorithm=hashes.SHA256(),
        length=16,
        salt=salt,
        iterations=50000,
    )
    aes_key = kdf.derive(passphrase_bytes)

    # Derive HMAC key
    kdf_hmac = PBKDF2HMAC(
        algorithm=hashes.SHA256(),
        length=16,
        salt=salthmac,
        iterations=50000,
    )
    hmac_key = kdf_hmac.derive(passphrase_bytes)

    # Verify HMAC over everything except the HMAC itself
    computed_hmac = hmac_module.new(hmac_key, raw[:-32], hashlib.sha256).digest()
    if not hmac_module.compare_digest(computed_hmac, expected_hmac):
        raise ValueError("HMAC verification failed — wrong passphrase or corrupted data")

    # Decrypt
    cipher = Cipher(algorithms.AES(aes_key), modes.CBC(iv))
    decryptor = cipher.decryptor()
    padded = decryptor.update(ciphertext) + decryptor.finalize()

    # Remove PKCS7 padding
    unpadder = padding.PKCS7(128).unpadder()
    plaintext = unpadder.update(padded) + unpadder.finalize()

    return plaintext.decode("utf-8")
