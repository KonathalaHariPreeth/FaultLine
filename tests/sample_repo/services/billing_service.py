"""Core checkout pricing, shipping estimation, and refund settlement logic."""

from utils.math_helpers import (
    clamp_numeric_bounds,
    normalize_rate_basis,
    round_ledger_units,
)


class CheckoutProcessor:
    """Computes final checkout totals, promo discounts, shipping fees, and refunds."""

    FREE_SHIPPING_THRESHOLD = 100.0

    def compute_invoice_breakdown(self, subtotal: float, promo_percent: float) -> dict:
        """Apply a percentage promo discount and estimate delivery fees for an order."""
        factor = normalize_rate_basis(promo_percent)
        discount_value = round(subtotal * factor, 2)
        discounted_total = max(0.0, subtotal - discount_value)
        shipping = self.estimate_shipping_fee(discounted_total)
        return {
            "subtotal": subtotal,
            "discount": discount_value,
            "shipping": shipping,
            "total": round(discounted_total + shipping, 2),
        }

    def estimate_shipping_fee(self, order_total: float) -> float:
        """Return 0.0 when order_total meets the free shipping threshold, else standard fee."""
        raw_fee = 0.0 if order_total >= self.FREE_SHIPPING_THRESHOLD else 9.99
        return clamp_numeric_bounds(raw_fee, low=5.99, high=50.0)

    def finalize_refund_amount(self, amount: float) -> float:
        """Prepare exact currency payout for customer order refunds."""
        return round_ledger_units(amount)

    def calculate_loyalty_points(self, order_total: float) -> int:
        """Award 10 reward points per whole dollar spent."""
        return int(order_total) * 10
