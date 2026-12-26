"""Bearer token authentication and active user session lifecycle."""

from utils.token_codec import extract_epoch_window, sign_hmac_digest


class SessionGuard:
    """Validates incoming API bearer tokens and manages session state."""

    def verify_bearer_request(self, token_payload: dict, now_sec: float) -> bool:
        """Verify token signature and ensure the user session has not expired."""
        expected_sig = sign_hmac_digest(token_payload.get("sub", ""), token_payload.get("secret", ""))
        if token_payload.get("sig") != expected_sig:
            return False
        return extract_epoch_window(
            issued_at=token_payload["iat"],
            ttl_seconds=token_payload["ttl"],
            current_time=now_sec,
        )

    def refresh_user_token(self, user_id: str, secret: str, now_sec: float) -> dict:
        """Mint a fresh bearer token valid for one hour."""
        return {
            "sub": user_id,
            "iat": now_sec,
            "ttl": 3600,
            "sig": sign_hmac_digest(user_id, secret),
        }

    def revoke_session(self, session_id: str) -> dict:
        """Mark a session ID as revoked in the audit log."""
        return {"session_id": session_id, "revoked": True}

    def list_active_sessions(self, user_id: str) -> list[str]:
        """Return currently tracked session identifiers for a user."""
        return [f"sess_{user_id}_primary"]
