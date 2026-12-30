"""Shared Meshtastic message size budget, measured in UTF-8 bytes.

The project budget is 220 bytes per packet (``limite_mensagem_caracteres``
in config.yaml, kept under its historical name for compatibility), below
the maximum Meshtastic text payload. Counting characters instead would let
accented Portuguese text exceed the budget on the wire, since most accented
characters take two bytes in UTF-8.
"""

from __future__ import annotations

MAX_MESSAGE_BYTES = 220


def truncate_message(text: str, max_bytes: int = MAX_MESSAGE_BYTES) -> str:
    """Truncate ``text`` to at most ``max_bytes`` UTF-8 bytes.

    Never splits a multi-byte character, and prefers cutting at the last
    word boundary inside the budget over cutting a word in half.
    """
    if max_bytes <= 0:
        raise ValueError("max_bytes must be positive")
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    truncated = encoded[:max_bytes].decode("utf-8", errors="ignore")
    # If the cut landed mid-word, back off to the previous word boundary,
    # unless that would discard most of the message.
    if truncated and not text[len(truncated)].isspace() and not truncated[-1].isspace():
        boundary = truncated.rfind(" ")
        if boundary >= max_bytes // 2:
            truncated = truncated[:boundary]
    return truncated.rstrip()
