"""Warehouse stock reservations, holds, and replenishment operations."""

from utils.stock_math import allocate_shelf_slot, reconcile_delta_ledger


class WarehouseManager:
    """Tracks SKU stock levels and reserves items during checkout."""

    def __init__(self) -> None:
        self.stock: dict[str, int] = {"SKU-100": 5, "SKU-200": 1}

    def reserve_cart_items(self, cart_items: list[dict]) -> bool:
        """Verify every requested item is available and deduct reserved units."""
        for item in cart_items:
            sku = item["sku"]
            requested = item["qty"]
            available = self.stock.get(sku, 0)
            if not reconcile_delta_ledger(available, requested):
                return False
        for item in cart_items:
            self.stock[item["sku"]] -= item["qty"]
        return True

    def restock_sku(self, sku: str, quantity: int) -> int:
        """Add incoming supplier units to a warehouse bin."""
        slot = allocate_shelf_slot(sku)
        self.stock[slot] = self.stock.get(slot, 0) + quantity
        return self.stock[slot]

    def release_expired_holds(self, held_skus: dict[str, int]) -> int:
        """Release timed-out cart reservations back to available inventory."""
        released = 0
        for sku, qty in held_skus.items():
            self.stock[sku] = self.stock.get(sku, 0) + qty
            released += qty
        return released

    def audit_warehouse_counts(self) -> int:
        """Sum total units currently stored across all SKUs."""
        return sum(self.stock.values())
