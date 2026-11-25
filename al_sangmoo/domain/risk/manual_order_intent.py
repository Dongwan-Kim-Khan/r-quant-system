"""
Durable intents for manual (API) satellite orders.

The Guardian and Autopilot claim a satellite_order_intents row before every broker POST.
Manual routes must follow the same contract: otherwise a submitted-but-unfilled manual
order is invisible to them (Autopilot buys the same name again, the Guardian sells a
position whose manual SELL is already working).
"""
import logging
from typing import Any, Dict, Optional

from al_sangmoo.domain.risk.cash_proxy import is_proxy_ticker
from al_sangmoo.infrastructure.idempotent_order import is_broker_order_ack
from al_sangmoo.infrastructure.persistence import (
    claim_satellite_order_intent,
    clear_satellite_order_intent,
    mark_satellite_order_submitted,
    record_execution_log,
)

logger = logging.getLogger(__name__)


def claim_manual_order(
    ticker: str,
    side: str,
    quantity: float,
    price: float,
    exchange: str,
    client_order_id: str,
    baseline_quantity: float = 0.0,
) -> bool:
    """Reserve the ticker/side before the POST. False if another order is still pending."""
    if is_proxy_ticker(ticker):
        return True
    return claim_satellite_order_intent(
        ticker=ticker,
        side=side,
        quantity=float(quantity),
        price=float(price),
        owner="MANUAL",
        exchange=exchange,
        client_order_id=client_order_id,
        baseline_quantity=float(baseline_quantity or 0.0),
    )


def settle_manual_order(
    ticker: str,
    side: str,
    quantity: float,
    price: float,
    client_order_id: str,
    broker_res: Optional[Dict[str, Any]] = None,
    exc: Optional[BaseException] = None,
) -> None:
    """
    Keep the intent while the order may be live at the broker (accepted, timed out, or an
    exception mid-POST); release it once the outcome is final (filled or rejected).
    """
    if is_proxy_ticker(ticker):
        return
    res = broker_res or {}
    status = str(res.get("status") or "")
    cid = str(res.get("client_order_id") or client_order_id or "")
    order_id = str(res.get("order_id") or "")
    timed_out = "TIMEOUT" in str(res.get("reason") or "").upper()
    try:
        if exc is not None or timed_out or (is_broker_order_ack(status) and status != "filled"):
            mark_satellite_order_submitted(ticker, side, order_id, cid)
            record_execution_log(
                ticker=ticker,
                side=side,
                quantity=float(quantity),
                price=float(price),
                order_type="MANUAL_ORDER",
                status="SUBMITTED" if is_broker_order_ack(status) else "UNCONFIRMED",
                message="Manual order awaiting broker fill/reconciliation",
                order_id=order_id,
            )
        else:
            clear_satellite_order_intent(ticker, side)
    except Exception as err:
        logger.error(f"[Manual Order] intent bookkeeping failed for {ticker} {side}: {err}")
