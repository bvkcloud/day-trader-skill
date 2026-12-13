from dataclasses import dataclass
from datetime import time
from typing import Any, Dict, List, Optional, Set


@dataclass(frozen=True)
class RiskPolicy:
    max_loss_per_trade_usd: float = 150.0
    max_daily_loss_usd: float = 300.0
    max_trades_per_day: int = 4
    max_contracts_per_order: int = 1
    min_expected_rr: float = 1.0
    min_adx_14: float = 20.0
    max_bid_ask_spread: float = 0.25
    allowed_structures: Set[str] = frozenset({"SINGLE", "VERTICAL"})
    allowed_order_types: Set[str] = frozenset({"LIMIT"})
    earliest_entry_et: time = time(9, 45)
    latest_entry_et: time = time(15, 30)
    flatten_cutoff_et: time = time(15, 55)
    require_paper_mode: bool = False


@dataclass
class GateResult:
    client_order_id: str
    status: str  # "PASS" | "BLOCK"
    reasons: List[str]


def evaluate_order(
    plan: Dict[str, Any],
    order: Dict[str, Any],
    session_state: Dict[str, Any],
    policy: RiskPolicy,
    now_et: time,
) -> GateResult:
    reasons: List[str] = []
    cid = order["client_order_id"]

    # 1. Execution mode & order-type guardrails (no market/trailing stops on 0DTEs)
    if policy.require_paper_mode and not session_state.get("paper_mode", True):
        reasons.append("LIVE_MODE_DISALLOWED")
    if order.get("order_type") not in policy.allowed_order_types:
        reasons.append("DISALLOWED_ORDER_TYPE")
    if plan.get("structure") not in policy.allowed_structures:
        reasons.append("DISALLOWED_STRUCTURE")

    # 2. No overnight or premarket holds; enforce entry window & flat-by-close
    time_guard = plan.get("time_guard", {})
    if time_guard.get("allow_overnight") is not False or time_guard.get("allow_premarket") is not False:
        reasons.append("OVERNIGHT_OR_PREMARKET_NOT_ALLOWED")
    if not (policy.earliest_entry_et <= now_et <= policy.latest_entry_et):
        reasons.append("OUTSIDE_ENTRY_WINDOW")
    if time_guard.get("flatten_by_et", "15:55") > policy.flatten_cutoff_et.strftime("%H:%M"):
        reasons.append("FLATTEN_CUTOFF_TOO_LATE")

    # 3. Regime & liquidity filters (chop/spread protection)
    underlying = plan.get("underlying", {})
    regime = plan.get("regime", {})
    if float(underlying.get("adx_14", 0.0)) < policy.min_adx_14:
        reasons.append("LOW_ADX_CHOP")
    if float(regime.get("bid_ask_spread", 999.0)) > policy.max_bid_ask_spread:
        reasons.append("WIDE_BID_ASK_SPREAD")
    if float(regime.get("expected_rr", 0.0)) < policy.min_expected_rr:
        reasons.append("RR_BELOW_THRESHOLD")

    # 4. Contract cap, max loss, daily loss, and trade count
    qty = int(order.get("quantity", 0))
    if qty < 1 or qty > policy.max_contracts_per_order:
        reasons.append("CONTRACT_CAP_EXCEEDED")

    risk_summary = order.get("risk_summary", {})
    max_loss = float(risk_summary.get("max_loss_usd", 0.0))
    if max_loss <= 0 or max_loss > policy.max_loss_per_trade_usd:
        reasons.append("MAX_LOSS_PER_TRADE_EXCEEDED")

    realized_loss = float(session_state.get("realized_loss_usd", 0.0))
    open_risk = float(session_state.get("open_max_loss_usd", 0.0))
    if realized_loss + open_risk + max_loss > policy.max_daily_loss_usd:
        reasons.append("DAILY_LOSS_LIMIT_EXCEEDED")

    trades_today = int(session_state.get("trades_executed_today", 0))
    if trades_today >= policy.max_trades_per_day:
        reasons.append("MAX_TRADES_PER_DAY_REACHED")

    # 5. Buying power & idempotency lock
    buying_power = float(session_state.get("available_buying_power_usd", 0.0))
    collateral = float(risk_summary.get("collateral_required_usd", max_loss))
    if collateral > buying_power:
        reasons.append("INSUFFICIENT_BUYING_POWER")

    seen_ids: Optional[Set[str]] = session_state.get("submitted_client_order_ids")
    if seen_ids and cid in seen_ids:
        reasons.append("DUPLICATE_CLIENT_ORDER_ID")

    status = "PASS" if not reasons else "BLOCK"
    return GateResult(client_order_id=cid, status=status, reasons=reasons)
