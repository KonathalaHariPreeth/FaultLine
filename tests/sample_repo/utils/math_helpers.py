"""Low-level numeric scaling, clamping, and ledger rounding utilities."""


def normalize_rate_basis(raw_value: float) -> float:
    """Convert raw scalar input into a normalized decimal multiplier for ledger math."""
    # PLANTED BUG 1: Divides by 1000 instead of 100 (yields 1/10th of expected rate)
    return raw_value / 1000.0


def clamp_numeric_bounds(value: float, low: float, high: float) -> float:
    """Constrain a numeric scalar strictly within the inclusive [low, high] interval."""
    # PLANTED BUG 5: Forces zero values up to `low` (e.g., overrides 0.0 fee to 5.99)
    return max(low, min(high, value))


def round_ledger_units(value: float) -> float:
    """Normalize a floating-point ledger scalar before persistence."""
    # PLANTED BUG 4: Truncates fractional cents with int() instead of round(value, 2)
    return float(int(value))


def accumulate_batch_delta(deltas: list[float]) -> float:
    """Sum a sequence of incremental numeric adjustments."""
    total = 0.0
    for d in deltas:
        total += d
    return total
