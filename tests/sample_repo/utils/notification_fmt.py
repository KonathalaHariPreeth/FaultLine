"""Formatting helpers for outbound customer messages and webhook payloads."""


def format_sms_body(customer_name: str, order_id: str) -> str:
    """Build a short SMS confirmation message."""
    return f"Hi {customer_name}, order {order_id} is confirmed."


def format_email_subject(order_id: str, event_type: str) -> str:
    """Construct a standardized email subject line."""
    return f"[Store] Order #{order_id} - {event_type.title()}"


def sanitize_display_label(text: str) -> str:
    """Clean whitespace and title-case a UI display string."""
    return " ".join(text.split()).title()


def render_currency_badge(amount: float, symbol: str = "$") -> str:
    """Format a float amount as a user-facing price string."""
    return f"{symbol}{amount:,.2f}"


def build_webhook_payload(event: str, data: dict) -> dict:
    """Wrap an event payload with a version tag for outbound webhooks."""
    return {"version": "1.0", "event": event, "payload": data}
