"""Comprehensive tests for the ENML converter module.

Tests cover:
- ENML -> Markdown conversion (enml_to_markdown)
- Markdown -> ENML conversion (markdown_to_enml)
- Roundtrip fidelity
- en-crypt decryption (decrypt_en_crypt)
"""

import os
import base64
import hashlib
import hmac as hmac_mod
import xml.etree.ElementTree as ET

import pytest
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives import hashes, padding
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

from enml_converter import enml_to_markdown, markdown_to_enml, decrypt_en_crypt, ENML_HEADER


# ======================================================================
#  Helpers
# ======================================================================

def _wrap_enml(body: str) -> str:
    """Wrap an HTML body fragment in a full ENML envelope."""
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<!DOCTYPE en-note SYSTEM "http://xml.evernote.com/pub/enml2.dtd">'
        f'<en-note>{body}</en-note>'
    )


def _make_enc0_payload(plaintext: str, passphrase: str) -> str:
    """Build a valid ENC0 payload for testing.

    Uses the same crypto parameters as decrypt_en_crypt expects:
    PBKDF2-SHA256 key derivation (50 000 iterations, 16-byte key),
    AES-128-CBC encryption, HMAC-SHA256 authentication.
    """
    salt = os.urandom(16)
    salthmac = os.urandom(16)
    iv = os.urandom(16)
    pw = passphrase.encode("utf-8")

    aes_key = PBKDF2HMAC(
        algorithm=hashes.SHA256(), length=16, salt=salt, iterations=50000,
    ).derive(pw)
    hmac_key = PBKDF2HMAC(
        algorithm=hashes.SHA256(), length=16, salt=salthmac, iterations=50000,
    ).derive(pw)

    padder = padding.PKCS7(128).padder()
    padded = padder.update(plaintext.encode("utf-8")) + padder.finalize()
    enc = Cipher(algorithms.AES(aes_key), modes.CBC(iv)).encryptor()
    ciphertext = enc.update(padded) + enc.finalize()

    prefix = b"ENC0" + salt + salthmac + iv + ciphertext
    mac = hmac_mod.new(hmac_key, prefix, hashlib.sha256).digest()
    return base64.b64encode(prefix + mac).decode("ascii")


# ======================================================================
#  enml_to_markdown
# ======================================================================

class TestEnmlToMarkdown:
    """Tests for ENML -> Markdown conversion."""

    # 1. Simple paragraphs
    @pytest.mark.unit
    def test_simple_paragraphs(self):
        enml = _wrap_enml("<p>First paragraph</p><p>Second paragraph</p>")
        md = enml_to_markdown(enml)
        assert "First paragraph" in md
        assert "Second paragraph" in md

    # 2. Headings h1-h3
    @pytest.mark.unit
    def test_heading_h1(self):
        enml = _wrap_enml("<h1>Title One</h1>")
        md = enml_to_markdown(enml)
        assert "# Title One" in md

    @pytest.mark.unit
    def test_heading_h2(self):
        enml = _wrap_enml("<h2>Title Two</h2>")
        md = enml_to_markdown(enml)
        assert "## Title Two" in md

    @pytest.mark.unit
    def test_heading_h3(self):
        enml = _wrap_enml("<h3>Title Three</h3>")
        md = enml_to_markdown(enml)
        assert "### Title Three" in md

    # 3. Bold and italic
    @pytest.mark.unit
    def test_bold(self):
        enml = _wrap_enml("<p><b>bold text</b></p>")
        md = enml_to_markdown(enml)
        assert "**bold text**" in md

    @pytest.mark.unit
    def test_italic(self):
        enml = _wrap_enml("<p><i>italic text</i></p>")
        md = enml_to_markdown(enml)
        assert "*italic text*" in md

    # 4. Links
    @pytest.mark.unit
    def test_link(self):
        enml = _wrap_enml('<p><a href="https://example.com">Click here</a></p>')
        md = enml_to_markdown(enml)
        assert "[Click here](https://example.com)" in md

    # 5. Unordered and ordered lists
    @pytest.mark.unit
    def test_unordered_list(self):
        enml = _wrap_enml("<ul><li>Alpha</li><li>Beta</li></ul>")
        md = enml_to_markdown(enml)
        assert "- Alpha" in md
        assert "- Beta" in md

    @pytest.mark.unit
    def test_ordered_list(self):
        enml = _wrap_enml("<ol><li>First</li><li>Second</li></ol>")
        md = enml_to_markdown(enml)
        assert "1." in md
        assert "First" in md
        assert "Second" in md

    # 6. en-todo unchecked
    @pytest.mark.unit
    def test_en_todo_unchecked(self):
        enml = _wrap_enml('<en-todo checked="false"/>Buy milk')
        md = enml_to_markdown(enml)
        assert "[ ]" in md
        assert "Buy milk" in md

    # 7. en-todo checked
    @pytest.mark.unit
    def test_en_todo_checked(self):
        enml = _wrap_enml('<en-todo checked="true"/>Completed task')
        md = enml_to_markdown(enml)
        assert "[x]" in md
        assert "Completed task" in md

    # 8. en-media image type with resource filename
    @pytest.mark.unit
    def test_en_media_image_with_resource(self):
        hash_val = "abcdef1234567890abcdef1234567890"
        enml = _wrap_enml(
            f'<en-media type="image/png" hash="{hash_val}"/>'
        )
        resources = [{"hash": hash_val, "filename": "photo.png", "mime": "image/png"}]
        md = enml_to_markdown(enml, resources=resources)
        assert f"![photo.png](evernote-resource:{hash_val})" in md

    # 9. en-media non-image type
    @pytest.mark.unit
    def test_en_media_non_image(self):
        hash_val = "abcdef1234567890abcdef1234567890"
        enml = _wrap_enml(
            f'<en-media type="application/pdf" hash="{hash_val}"/>'
        )
        resources = [{"hash": hash_val, "filename": "doc.pdf", "mime": "application/pdf"}]
        md = enml_to_markdown(enml, resources=resources)
        assert f"[doc.pdf](evernote-resource:{hash_val})" in md
        # Non-image should NOT use image syntax
        assert f"![" not in md

    # 10. en-media with no matching resource uses truncated hash
    @pytest.mark.unit
    def test_en_media_no_matching_resource(self):
        hash_val = "deadbeef12345678deadbeef12345678"
        enml = _wrap_enml(
            f'<en-media type="image/jpeg" hash="{hash_val}"/>'
        )
        md = enml_to_markdown(enml, resources=[])
        # Should use first 12 chars of hash as filename fallback
        truncated = hash_val[:12]
        assert f"![{truncated}](evernote-resource:{hash_val})" in md

    # 11. en-crypt without passphrase
    @pytest.mark.unit
    def test_en_crypt_no_passphrase(self):
        enml = _wrap_enml('<en-crypt>c29tZWRhdGE=</en-crypt>')
        md = enml_to_markdown(enml, passphrase=None)
        assert "[Encrypted content]" in md

    # 12. en-crypt with hint
    @pytest.mark.unit
    def test_en_crypt_with_hint(self):
        enml = _wrap_enml('<en-crypt hint="my secret">c29tZWRhdGE=</en-crypt>')
        md = enml_to_markdown(enml, passphrase=None)
        assert '[Encrypted content' in md
        assert 'hint: "my secret"' in md

    # 13. Strips XML declaration and DOCTYPE
    @pytest.mark.unit
    def test_strips_xml_declaration_and_doctype(self):
        enml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<!DOCTYPE en-note SYSTEM "http://xml.evernote.com/pub/enml2.dtd">'
            '<en-note><p>Clean content</p></en-note>'
        )
        md = enml_to_markdown(enml)
        assert "<?xml" not in md
        assert "DOCTYPE" not in md
        assert "Clean content" in md

    # 14. Strips en-note wrapper
    @pytest.mark.unit
    def test_strips_en_note_wrapper(self):
        enml = _wrap_enml("<p>Inner content only</p>")
        md = enml_to_markdown(enml)
        assert "en-note" not in md
        assert "Inner content only" in md


# ======================================================================
#  markdown_to_enml
# ======================================================================

class TestMarkdownToEnml:
    """Tests for Markdown -> ENML conversion."""

    # 15. Basic markdown produces valid ENML with wrapper and header
    @pytest.mark.unit
    def test_basic_markdown_produces_valid_enml(self):
        result = markdown_to_enml("Hello world")
        assert result.startswith('<?xml version="1.0" encoding="UTF-8"?>')
        assert "<!DOCTYPE en-note" in result
        assert "<en-note>" in result
        assert "</en-note>" in result
        assert "Hello world" in result

    # 16. Checkbox [ ] -> en-todo checked="false"
    @pytest.mark.unit
    def test_checkbox_unchecked(self):
        result = markdown_to_enml("- [ ] Pending task")
        assert 'en-todo checked="false"' in result
        assert "Pending task" in result

    # 17. Checkbox [x] -> en-todo checked="true"
    @pytest.mark.unit
    def test_checkbox_checked(self):
        result = markdown_to_enml("- [x] Done task")
        assert 'en-todo checked="true"' in result
        assert "Done task" in result

    # 18. Image with evernote-resource: -> en-media tag with type from resource_map
    @pytest.mark.unit
    def test_image_evernote_resource_to_en_media(self):
        hash_val = "aabbccdd11223344aabbccdd11223344"
        md = f"![photo](evernote-resource:{hash_val})"
        resource_map = {hash_val: "image/png"}
        result = markdown_to_enml(md, resource_map=resource_map)
        assert f'hash="{hash_val}"' in result
        assert 'type="image/png"' in result
        assert "en-media" in result

    # 19. Link with evernote-resource: -> en-media tag
    @pytest.mark.unit
    def test_link_evernote_resource_to_en_media(self):
        hash_val = "aabbccdd11223344aabbccdd11223344"
        md = f"[mydoc](evernote-resource:{hash_val})"
        resource_map = {hash_val: "application/pdf"}
        result = markdown_to_enml(md, resource_map=resource_map)
        assert f'hash="{hash_val}"' in result
        assert 'type="application/pdf"' in result
        assert "en-media" in result

    # 20. Disallowed tags (script, form) are stripped
    @pytest.mark.unit
    def test_disallowed_tags_stripped(self):
        # Pass HTML through markdown with html enabled
        md = "<script>alert('xss')</script><form>data</form>Visible text"
        result = markdown_to_enml(md)
        assert "<script" not in result
        assert "</script>" not in result
        assert "<form" not in result
        assert "</form>" not in result
        assert "Visible text" in result

    # 21. Disallowed attributes (class, onclick) are stripped
    @pytest.mark.unit
    def test_disallowed_attributes_stripped(self):
        md = '<p class="fancy" onclick="evil()">Styled paragraph</p>'
        result = markdown_to_enml(md)
        assert 'class=' not in result
        assert 'onclick=' not in result
        assert "Styled paragraph" in result

    # 22. Output is valid XML
    @pytest.mark.unit
    def test_output_is_valid_xml(self):
        md = "# Heading\n\nA paragraph with **bold** and *italic*.\n\n- item one\n- item two"
        result = markdown_to_enml(md)
        # Strip the DOCTYPE which ET.fromstring doesn't handle well
        xml_content = result.replace(
            '<!DOCTYPE en-note SYSTEM "http://xml.evernote.com/pub/enml2.dtd">', ""
        )
        # Should parse without raising
        root = ET.fromstring(xml_content)
        assert root.tag == "en-note"

    # 23. Invalid XML input falls back to pre-escaped content
    @pytest.mark.unit
    def test_invalid_xml_falls_back_to_escaped(self):
        # Craft markdown that produces broken HTML (unclosed tags in raw HTML)
        md = "<div><unclosed_custom_tag>broken"
        result = markdown_to_enml(md)
        # The result should still be valid XML (the fallback wraps in <pre>)
        xml_content = result.replace(
            '<!DOCTYPE en-note SYSTEM "http://xml.evernote.com/pub/enml2.dtd">', ""
        )
        root = ET.fromstring(xml_content)
        assert root.tag == "en-note"


# ======================================================================
#  Roundtrip
# ======================================================================

class TestRoundtrip:
    """Tests that Markdown -> ENML -> Markdown preserves core content."""

    # 24. Simple markdown roundtrip
    @pytest.mark.unit
    def test_simple_roundtrip_preserves_content(self):
        original = "Hello world from the roundtrip test"
        enml = markdown_to_enml(original)
        recovered = enml_to_markdown(enml)
        # The exact formatting may differ, but the key text must survive
        assert "Hello world from the roundtrip test" in recovered

    @pytest.mark.unit
    def test_roundtrip_bold_text(self):
        original = "This has **bold words** inside"
        enml = markdown_to_enml(original)
        recovered = enml_to_markdown(enml)
        assert "bold words" in recovered

    @pytest.mark.unit
    def test_roundtrip_heading(self):
        original = "# My Heading"
        enml = markdown_to_enml(original)
        recovered = enml_to_markdown(enml)
        assert "# My Heading" in recovered


# ======================================================================
#  decrypt_en_crypt
# ======================================================================

class TestDecryptEnCrypt:
    """Tests for en-crypt AES-128-CBC decryption."""

    # 25. Known test vector — encrypt then decrypt
    @pytest.mark.unit
    def test_known_test_vector_roundtrip(self):
        plaintext = "Top secret note content"
        passphrase = "hunter2"
        payload = _make_enc0_payload(plaintext, passphrase)
        result = decrypt_en_crypt(payload, passphrase)
        assert result == plaintext

    @pytest.mark.unit
    def test_decrypt_unicode_content(self):
        plaintext = "Secret data with unicode: cafe\u0301 \u2603 \u2764"
        passphrase = "p@ssw0rd!"
        payload = _make_enc0_payload(plaintext, passphrase)
        result = decrypt_en_crypt(payload, passphrase)
        assert result == plaintext

    @pytest.mark.unit
    def test_decrypt_empty_string(self):
        # Edge case: encrypting an empty string should still roundtrip
        # (PKCS7 pads to a full block even for empty input)
        plaintext = ""
        passphrase = "emptytest"
        payload = _make_enc0_payload(plaintext, passphrase)
        result = decrypt_en_crypt(payload, passphrase)
        assert result == plaintext

    # 26. Wrong passphrase -> HMAC verification failed
    @pytest.mark.unit
    def test_wrong_passphrase_raises_hmac_error(self):
        plaintext = "Sensitive data"
        payload = _make_enc0_payload(plaintext, "correct-password")
        with pytest.raises(ValueError, match="HMAC verification failed"):
            decrypt_en_crypt(payload, "wrong-password")

    # 27. Payload too short
    @pytest.mark.unit
    def test_payload_too_short_raises(self):
        # 83 bytes is below the minimum of 84
        short_data = base64.b64encode(b"x" * 50).decode("ascii")
        with pytest.raises(ValueError, match="too short"):
            decrypt_en_crypt(short_data, "any")

    # 28. Bad magic header
    @pytest.mark.unit
    def test_bad_magic_header_raises(self):
        # 100 bytes with wrong magic
        bad_data = b"BAD!" + os.urandom(96)
        payload = base64.b64encode(bad_data).decode("ascii")
        with pytest.raises(ValueError, match="Invalid magic header"):
            decrypt_en_crypt(payload, "any")

    # Additional edge cases for decrypt

    @pytest.mark.unit
    def test_decrypt_long_passphrase(self):
        plaintext = "Guarded by a long passphrase"
        passphrase = "a" * 500
        payload = _make_enc0_payload(plaintext, passphrase)
        result = decrypt_en_crypt(payload, passphrase)
        assert result == plaintext

    @pytest.mark.unit
    def test_decrypt_multiblock_plaintext(self):
        """Plaintext spanning multiple AES blocks (>16 bytes)."""
        plaintext = "A" * 200  # 200 bytes = multiple AES blocks
        passphrase = "multiblock-test"
        payload = _make_enc0_payload(plaintext, passphrase)
        result = decrypt_en_crypt(payload, passphrase)
        assert result == plaintext


# ======================================================================
#  Integration: en-crypt inside ENML
# ======================================================================

class TestEnCryptInEnml:
    """Test en-crypt decryption integrated with enml_to_markdown."""

    @pytest.mark.unit
    def test_enml_with_encrypted_block_and_passphrase(self):
        plaintext = "Decrypted secret"
        passphrase = "open-sesame"
        payload = _make_enc0_payload(plaintext, passphrase)
        enml = _wrap_enml(f"<p>Before</p><en-crypt>{payload}</en-crypt><p>After</p>")
        md = enml_to_markdown(enml, passphrase=passphrase)
        assert "Before" in md
        assert "After" in md
        assert "Decrypted secret" in md

    @pytest.mark.unit
    def test_enml_with_encrypted_block_wrong_passphrase(self):
        plaintext = "Hidden"
        payload = _make_enc0_payload(plaintext, "right")
        enml = _wrap_enml(f'<en-crypt>{payload}</en-crypt>')
        md = enml_to_markdown(enml, passphrase="wrong")
        # Should produce a decryption-failed marker, not the plaintext
        assert "Hidden" not in md
        assert "Decryption failed" in md
