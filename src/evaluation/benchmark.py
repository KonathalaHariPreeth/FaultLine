from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from config import SAMPLE_REPO_DIR
from src.graph.knowledge_graph import CodeKnowledgeGraph
from src.parser.ast_parser import parse_repository
from src.retrieval.hybrid_retriever import HybridCodeRetriever
from src.retrieval.reranker import CodeReranker
from src.retrieval.vector_store import CodeVectorStore, make_collection_name

# ==============================================================================
# 1. Synthetic Multi-File Buggy Repository (written to tests/sample_repo/)
# ==============================================================================
SAMPLE_REPO_FILES: dict[str, str] = {
    "api/__init__.py": "",
    "services/__init__.py": "",
    "utils/__init__.py": "",
    "api/checkout_api.py": '''"""HTTP endpoint handlers for customer orders and refunds."""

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
''',
    "services/billing_service.py": '''"""Core checkout pricing, shipping estimation, and refund settlement logic."""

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
''',
    "services/auth_service.py": '''"""Bearer token authentication and active user session lifecycle."""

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
''',
    "services/inventory_service.py": '''"""Warehouse stock reservations, holds, and replenishment operations."""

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
''',
    "utils/math_helpers.py": '''"""Low-level numeric scaling, clamping, and ledger rounding utilities."""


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
''',
    "utils/token_codec.py": '''"""Binary envelope framing, HMAC digest helpers, and numeric horizon checks."""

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
    return frame.rstrip("\\x00 ")
''',
    "utils/stock_math.py": '''"""Low-level bin ledger balance and slot allocation helpers."""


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
''',
    "utils/notification_fmt.py": '''"""Formatting helpers for outbound customer messages and webhook payloads."""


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
''',
}


# ==============================================================================
# 2. Ground-Truth Bug-Localization Benchmark Suite
# ==============================================================================
class BenchmarkCase(BaseModel):
    """Single multi-hop bug localization test case with ground-truth node IDs."""

    case_id: str
    title: str
    query: str
    root_cause_id: str
    expected_ids: list[str]


BENCHMARK_CASES: list[BenchmarkCase] = [
    BenchmarkCase(
        case_id="BUG-01",
        title="Promo discount is 10x too small",
        query=(
            "Customers applying a percentage promo code at checkout only receive "
            "one-tenth of the expected discount on their invoice total. Where is the bug?"
        ),
        root_cause_id="utils/math_helpers.py::normalize_rate_basis",
        expected_ids=[
            "services/billing_service.py::CheckoutProcessor.compute_invoice_breakdown",
            "utils/math_helpers.py::normalize_rate_basis",
        ],
    ),
    BenchmarkCase(
        case_id="BUG-02",
        title="Fresh bearer tokens expire after ~3.6 seconds",
        query=(
            "Authenticated users are immediately rejected with an expired session error "
            "a few seconds after login when calling protected endpoints. "
            "Why does bearer token verification fail so early?"
        ),
        root_cause_id="utils/token_codec.py::extract_epoch_window",
        expected_ids=[
            "services/auth_service.py::SessionGuard.verify_bearer_request",
            "utils/token_codec.py::extract_epoch_window",
        ],
    ),
    BenchmarkCase(
        case_id="BUG-03",
        title="Buying the last unit in stock fails as out-of-stock",
        query=(
            "When a shopper tries to buy the exact last remaining unit of an item during "
            "checkout, cart reservation fails with an out-of-stock error even though "
            "available inventory equals the requested quantity."
        ),
        root_cause_id="utils/stock_math.py::reconcile_delta_ledger",
        expected_ids=[
            "services/inventory_service.py::WarehouseManager.reserve_cart_items",
            "utils/stock_math.py::reconcile_delta_ledger",
        ],
    ),
    BenchmarkCase(
        case_id="BUG-04",
        title="Order refunds silently drop fractional cents",
        query=(
            "Customer order refunds are silently truncating cents and returning whole "
            "dollar amounts instead of exact decimal payouts. Trace where cents get dropped."
        ),
        root_cause_id="utils/math_helpers.py::round_ledger_units",
        expected_ids=[
            "services/billing_service.py::CheckoutProcessor.finalize_refund_amount",
            "utils/math_helpers.py::round_ledger_units",
        ],
    ),
    BenchmarkCase(
        case_id="BUG-05",
        title="Free-shipping orders still get charged $5.99",
        query=(
            "Orders that qualify for free shipping above the $100 threshold are still "
            "charged a $5.99 delivery fee in the invoice estimate. What overrides the zero fee?"
        ),
        root_cause_id="utils/math_helpers.py::clamp_numeric_bounds",
        expected_ids=[
            "services/billing_service.py::CheckoutProcessor.estimate_shipping_fee",
            "utils/math_helpers.py::clamp_numeric_bounds",
        ],
    ),
]


class CaseMetrics(BaseModel):
    case_id: str
    title: str
    root_cause_id: str
    vector_recall: float
    graphrag_recall: float
    vector_root_hit: bool
    graphrag_root_hit: bool
    vector_root_rank: int | None
    graphrag_root_rank: int | None
    vector_mrr: float
    graphrag_mrr: float
    vector_latency_ms: float
    graphrag_latency_ms: float
    vector_top_ids: list[str] = Field(default_factory=list)
    graphrag_top_ids: list[str] = Field(default_factory=list)


class BenchmarkSummary(BaseModel):
    repo_path: str
    top_n: int
    hops: int
    num_cases: int
    vector_avg_recall: float
    graphrag_avg_recall: float
    vector_root_hit_rate: float
    graphrag_root_hit_rate: float
    vector_avg_mrr: float
    graphrag_avg_mrr: float
    vector_avg_latency_ms: float
    graphrag_avg_latency_ms: float
    cases: list[CaseMetrics] = Field(default_factory=list)


def ensure_sample_repo(repo_dir: Path = SAMPLE_REPO_DIR, overwrite: bool = False) -> Path:
    """Materialize the synthetic buggy Python repository on disk for testing and demos."""
    repo_dir = Path(repo_dir)
    for rel_path, content in SAMPLE_REPO_FILES.items():
        file_path = repo_dir / rel_path
        file_path.parent.mkdir(parents=True, exist_ok=True)
        if overwrite or not file_path.exists():
            file_path.write_text(content, encoding="utf-8")
    return repo_dir.resolve()


def _score_retrieval(retrieved_ids: list[str], expected_ids: list[str], root_cause_id: str) -> tuple[float, bool, int | None, float]:
    """Compute Recall@K, Root-Cause Hit@K, Root-Cause Rank, and Root-Cause Reciprocal Rank."""
    retrieved_set = set(retrieved_ids)
    hits = sum(1 for eid in expected_ids if eid in retrieved_set)
    recall = hits / max(len(expected_ids), 1)

    if root_cause_id in retrieved_ids:
        rank = retrieved_ids.index(root_cause_id) + 1
        return round(recall, 4), True, rank, round(1.0 / rank, 4)
    return round(recall, 4), False, None, 0.0


def run_benchmark(
    retriever: HybridCodeRetriever,
    cases: list[BenchmarkCase] = BENCHMARK_CASES,
    vector_top_k: int = 6,
    hops: int = 2,
    max_candidates: int = 30,
    top_n: int = 5,
) -> BenchmarkSummary:
    """Compare Standard Vector RAG vs. Hybrid GraphRAG across all benchmark bug cases."""
    case_results: list[CaseMetrics] = []

    for case in cases:
        # 1) Standard Vector RAG baseline
        t0 = time.perf_counter()
        vec_res = retriever.retrieve(case.query, mode="vector", top_n=top_n)
        vec_ms = round((time.perf_counter() - t0) * 1000, 1)
        vec_ids = [c["node_id"] for c in vec_res.contexts]
        v_rec, v_hit, v_rank, v_mrr = _score_retrieval(
            vec_ids, case.expected_ids, case.root_cause_id
        )

        # 2) Hybrid GraphRAG + Cross-Encoder
        t1 = time.perf_counter()
        gr_res = retriever.retrieve(
            case.query,
            mode="graphrag",
            vector_top_k=vector_top_k,
            hops=hops,
            max_candidates=max_candidates,
            top_n=top_n,
        )
        gr_ms = round((time.perf_counter() - t1) * 1000, 1)
        gr_ids = [c["node_id"] for c in gr_res.contexts]
        g_rec, g_hit, g_rank, g_mrr = _score_retrieval(
            gr_ids, case.expected_ids, case.root_cause_id
        )

        case_results.append(
            CaseMetrics(
                case_id=case.case_id,
                title=case.title,
                root_cause_id=case.root_cause_id,
                vector_recall=v_rec,
                graphrag_recall=g_rec,
                vector_root_hit=v_hit,
                graphrag_root_hit=g_hit,
                vector_root_rank=v_rank,
                graphrag_root_rank=g_rank,
                vector_mrr=v_mrr,
                graphrag_mrr=g_mrr,
                vector_latency_ms=vec_ms,
                graphrag_latency_ms=gr_ms,
                vector_top_ids=vec_ids,
                graphrag_top_ids=gr_ids,
            )
        )

    n = max(len(case_results), 1)
    return BenchmarkSummary(
        repo_path=retriever.knowledge_graph.repo_path,
        top_n=top_n,
        hops=hops,
        num_cases=len(case_results),
        vector_avg_recall=round(sum(c.vector_recall for c in case_results) / n, 4),
        graphrag_avg_recall=round(sum(c.graphrag_recall for c in case_results) / n, 4),
        vector_root_hit_rate=round(sum(int(c.vector_root_hit) for c in case_results) / n, 4),
        graphrag_root_hit_rate=round(sum(int(c.graphrag_root_hit) for c in case_results) / n, 4),
        vector_avg_mrr=round(sum(c.vector_mrr for c in case_results) / n, 4),
        graphrag_avg_mrr=round(sum(c.graphrag_mrr for c in case_results) / n, 4),
        vector_avg_latency_ms=round(sum(c.vector_latency_ms for c in case_results) / n, 1),
        graphrag_avg_latency_ms=round(sum(c.graphrag_latency_ms for c in case_results) / n, 1),
        cases=case_results,
    )


def print_benchmark_report(summary: BenchmarkSummary) -> None:
    """Pretty-print a side-by-side Vector RAG vs. GraphRAG accuracy report."""
    print("\n" + "=" * 86)
    print(f"BUG-LOCALIZATION BENCHMARK (Top-{summary.top_n} | Graph Hops={summary.hops})")
    print(f"Repository: {summary.repo_path}")
    print("=" * 86)
    header = (
        f"{'Case':<7} | {'Bug Scenario':<38} | {'Vec Root':<8} | {'Graph Root':<10} | "
        f"{'Vec Rec':<7} | {'Graph Rec':<9}"
    )
    print(header)
    print("-" * 86)
    for c in summary.cases:
        v_rank = f"#{c.vector_root_rank}" if c.vector_root_rank else "MISS"
        g_rank = f"#{c.graphrag_root_rank}" if c.graphrag_root_rank else "MISS"
        print(
            f"{c.case_id:<7} | {c.title[:38]:<38} | {v_rank:<8} | {g_rank:<10} | "
            f"{c.vector_recall:<7.2f} | {c.graphrag_recall:<9.2f}"
        )
    print("-" * 86)
    print(
        f"{'OVERALL':<48} | "
        f"Root-Cause Hit@5: Vector {summary.vector_root_hit_rate*100:5.1f}%  vs  "
        f"GraphRAG {summary.graphrag_root_hit_rate*100:5.1f}%"
    )
    print(
        f"{'':<48} | "
        f"Mean Recall@5:    Vector {summary.vector_avg_recall*100:5.1f}%  vs  "
        f"GraphRAG {summary.graphrag_avg_recall*100:5.1f}%"
    )
    print(
        f"{'':<48} | "
        f"Root-Cause MRR@5: Vector {summary.vector_avg_mrr:6.3f}  vs  "
        f"GraphRAG {summary.graphrag_avg_mrr:6.3f}"
    )
    print(
        f"{'':<48} | "
        f"Avg Retrieval:    Vector {summary.vector_avg_latency_ms:5.1f}ms vs  "
        f"GraphRAG {summary.graphrag_avg_latency_ms:5.1f}ms"
    )
    print("=" * 86)


if __name__ == "__main__":
    repo_dir = ensure_sample_repo(overwrite=True)
    print(f"Prepared synthetic buggy repo at: {repo_dir}")

    parsed = parse_repository(repo_dir)
    kg = CodeKnowledgeGraph()
    kg.build_from_parsed_repo(parsed)
    stats = kg.summary()
    print(
        f"Graph built: {stats['total_nodes']} nodes, {stats['total_edges']} edges "
        f"({stats['edges_by_relation']})"
    )

    store = CodeVectorStore(collection_name=make_collection_name(repo_dir))
    store.index_parsed_repo(parsed, reset=False)
    reranker = CodeReranker()
    retriever = HybridCodeRetriever(store, kg, reranker)

    summary = run_benchmark(retriever)
    print_benchmark_report(summary)