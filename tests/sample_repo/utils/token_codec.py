"""Binary envelope framing, HMAC digest helpers, and numeric horizon checks."""

import hashlib


def extract_epoch_window(issued_at: float, ttl_seconds: float, current_time: float) -> bool:
    """Evaluate whether a numeric timestamp lies within the configured horizon window."""
    # PLANTED BUG 2: Divides ttl_seconds by 1000 (treating seconds as milliseconds),
    # so a 3600s horizon expires after just 3.6 seconds.
    horizon = issued_at + (ttl_seconds / 1000.0)
    return current_time <= horizon


def sign_hmac_digest(subject: str, secret: str) -> str:
    """Compute a deterministic SHA-256 hex signature for wire payloads."""
    raw = f"{subject}:{secret}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def pack_wire_envelope(header: str, body: str) -> str:
    """Serialize header and payload segments into a delimited frame."""
    return f"{header}|{body}"


def strip_padding_bytes(frame: str) -> str:
    """Remove trailing null or whitespace characters from a decoded frame."""
    return frame.rstrip("\x00 ")
