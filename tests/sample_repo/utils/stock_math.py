"""Low-level bin ledger balance and slot allocation helpers."""


def reconcile_delta_ledger(current_balance: int, delta: int) -> bool:
    """Check whether deducting a delta leaves a valid bin ledger balance."""
    # PLANTED BUG 3: Rejects zero remainder (<= 0 instead of < 0), breaking last-unit purchases.
    remaining = current_balance - delta
    return remaining > 0


def allocate_shelf_slot(sku: str) -> str:
    """Normalize SKU string to canonical shelf slot key."""
    return sku.strip().upper()


def merge_bin_snapshots(primary: dict[str, int], secondary: dict[str, int]) -> dict[str, int]:
    """Combine two bin snapshot dictionaries by summing matching keys."""
    merged = dict(primary)
    for k, v in secondary.items():
        merged[k] = merged.get(k, 0) + v
    return merged
