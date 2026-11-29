"""Output formats a write accepts, and phone redaction for every stream.

Rendering the formats into Telegram entities lives in `tgcli.markup`, which
needs Telethon; this module stays light for commands that never touch it.
"""

import re

FORMATS = ("plain", "md", "html")


def mask_phone(phone: str | None) -> str:
    """Redact a phone for JSON, plain, stderr, and audit."""
    if not phone:
        return ""
    if len(phone) <= 4:
        return "…" + phone[-2:] if len(phone) >= 2 else "…"
    return f"{phone[:2]}…{phone[-2:]}"


_EMBEDDED_PHONE = re.compile(r"\+\d(?:[ ()\t.-]*\d){3,}")


def mask_phones_in_text(text: str) -> str:
    """Redact `+`-prefixed phone-shaped substrings inside free-form text."""
    return _EMBEDDED_PHONE.sub(lambda match: mask_phone(match.group()), text)
