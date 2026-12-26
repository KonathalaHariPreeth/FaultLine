"""HTTP endpoint handlers for customer orders and refunds."""

from services.billing_service import CheckoutProcessor
from services.inventory_service import WarehouseManager


def submit_order_endpoint(cart_items: list[dict], promo_percent: float, subtotal: float) -> dict:
    """Handle POST /orders: reserve stock and compute the customer's final invoice."""
    warehouse = WarehouseManager()
    if not warehouse.reserve_cart_items(cart_items):
        return {"status": "error", "reason": "out_of_stock"}

    processor = CheckoutProcessor()
    invoice = processor.compute_invoice_breakdown(subtotal=subtotal, promo_percent=promo_percent)
    return {"status": "ok", "invoice": invoice}


def refund_order_endpoint(order_id: str, refund_amount: float) -> dict:
    """Handle POST /orders/refund: issue a partial or full monetary refund."""
    processor = CheckoutProcessor()
    settled = processor.finalize_refund_amount(refund_amount)
    return {"order_id": order_id, "refunded": settled}


def cancel_order_endpoint(order_id: str, sku: str, qty: int) -> dict:
    """Handle POST /orders/cancel: release held inventory units."""
    warehouse = WarehouseManager()
    warehouse.restock_sku(sku, qty)
    return {"order_id": order_id, "status": "cancelled"}


def get_order_status_endpoint(order_id: str) -> dict:
    """Handle GET /orders/{id}: return current fulfillment status."""
    return {"order_id": order_id, "state": "processing"}
