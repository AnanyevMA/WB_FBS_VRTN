"""
Recheck of signature batch documents left in IN_PROGRESS.

The batch submitter waits only about half a minute for GIS MT to register its documents. A document
it did not see in time is recorded as IN_PROGRESS, and before this service nothing asked about it again,
while the reconcile button and the batch builder treat an IN_PROGRESS document as done.
This service asks True API for the final status of every such document and records it.
"""
import copy
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from sqlalchemy import String, cast, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from app.models.kiz import BatchStatus, KizSignatureBatch
from app.models.order import Order
from app.models.seller import Seller
from app.services.cz_client import (
    DOC_CONFIRMED_STATUSES as CONFIRMED_DOC_STATUSES,
    DOC_REJECTED_STATUSES as REJECTED_DOC_STATUSES,
    CZAPIError,
    CZClient,
    CZUnauthorizedError,
)
from app.services.encryption import decrypt

logger = logging.getLogger(__name__)

# Statuses computed from the submission results; any other status (CANCELLED) is set by the user or a rebuild
RESULT_BATCH_STATUSES = {BatchStatus.COMPLETED, BatchStatus.PARTIALLY_COMPLETED, BatchStatus.FAILED}
# An older batch keeps its status and gets only per-document results: a partial status would put it back
# in the signing queue with operations a newer reconciliation has already handled
BATCH_STATUS_MAX_AGE = timedelta(hours=72)


def _status_may_change(batch: KizSignatureBatch, now: datetime) -> bool:
    if batch.status not in RESULT_BATCH_STATUSES or batch.signed_at is None:
        return False
    signed_at = batch.signed_at if batch.signed_at.tzinfo else batch.signed_at.replace(tzinfo=timezone.utc)
    return now - signed_at <= BATCH_STATUS_MAX_AGE


def _batch_status(results: List[Dict[str, Any]]) -> BatchStatus:
    failed = sum(1 for r in results if r.get("status") == "FAILED")
    successful = sum(1 for r in results if r.get("status") in ("SUCCESS", "IN_PROGRESS"))
    if failed == 0:
        return BatchStatus.COMPLETED
    if successful > 0:
        return BatchStatus.PARTIALLY_COMPLETED
    return BatchStatus.FAILED


async def _update_order(
    db: AsyncSession,
    seller: Seller,
    result: Dict[str, Any],
    doc_status: str,
    error: Optional[str],
    now: datetime,
) -> bool:
    """Records the document result on the order, if the order still waits for this very document."""
    order_id = result.get("order_id")
    if not order_id:
        return False
    try:
        order = await db.get(Order, int(order_id))
    except (TypeError, ValueError):
        return False
    if not order or str(order.seller_id) != str(seller.id):
        return False
    doc_id = result.get("doc_id")
    if doc_id not in (order.cz_withdrawal_doc_id, order.cz_return_doc_id):
        return False
    if order.cz_doc_status != "IN_PROGRESS":
        return False
    order.cz_doc_status = doc_status
    if error:
        order.cz_rejection_reason = error
    order.updated_at = now
    return True


async def _recheck_with_client(
    db: AsyncSession,
    seller: Seller,
    client: CZClient,
    max_documents: int,
) -> Dict[str, Any]:
    summary: Dict[str, Any] = {
        "status": "ok",
        "checked": 0,
        "confirmed": 0,
        "rejected": 0,
        "pending": 0,
        "orders_updated": 0,
        "rejected_documents": [],
    }
    batches = (
        await db.execute(
            select(KizSignatureBatch)
            .where(
                KizSignatureBatch.seller_id == str(seller.id),
                KizSignatureBatch.signed_at.isnot(None),
                # A batch being submitted right now gets its statuses from the submitter
                KizSignatureBatch.status != BatchStatus.PROCESSING,
                cast(KizSignatureBatch.submission_results, String).like('%"IN_PROGRESS"%'),
            )
            .order_by(KizSignatureBatch.signed_at)
        )
    ).scalars().all()

    now = datetime.now(timezone.utc)
    for batch in batches:
        if summary["checked"] >= max_documents or summary["status"] == "token_expired":
            break
        submission = copy.deepcopy(batch.submission_results or {})
        results = submission.get("results") or []
        changed = False
        for result in results:
            if result.get("status") != "IN_PROGRESS" or not result.get("doc_id"):
                continue
            if summary["checked"] >= max_documents:
                break
            summary["checked"] += 1
            try:
                info = await client.get_document_info(result["doc_id"])
            except CZUnauthorizedError:
                # Keep the results checked before the token expired
                summary["checked"] -= 1
                summary["status"] = "token_expired"
                break
            except CZAPIError as exc:
                # 404: GIS MT has not registered the document yet; other errors: try on the next run
                summary["pending"] += 1
                logger.info(f"[CZ Doc Recheck] Document {result['doc_id']} is not available yet: {exc}")
                continue

            doc_status = str(info.get("status") or "").upper()
            error: Optional[str] = None
            if doc_status in CONFIRMED_DOC_STATUSES:
                result["status"] = "SUCCESS"
                summary["confirmed"] += 1
            elif doc_status in REJECTED_DOC_STATUSES:
                error = CZClient.extract_document_error_text(info) or "Документ отклонен ГИС МТ"
                result["status"] = "FAILED"
                result["error"] = error
                summary["rejected"] += 1
                summary["rejected_documents"].append({
                    "batch_id": str(batch.id),
                    "doc_id": result["doc_id"],
                    "kiz_code": result.get("kiz_code"),
                    "order_id": result.get("order_id"),
                    "signed_at": batch.signed_at,
                    "error": error,
                })
                logger.warning(
                    f"[CZ Doc Recheck] Document {result['doc_id']} of batch {batch.id} "
                    f"was rejected by GIS MT ({doc_status}): {error}"
                )
            else:
                summary["pending"] += 1
                continue

            result["cz_status"] = "CHECKED_OK" if error is None else "CHECKED_NOT_OK"
            result["rechecked_at"] = now.isoformat()
            changed = True
            if await _update_order(db, seller, result, result["cz_status"], error, now):
                summary["orders_updated"] += 1

        if changed:
            submission["results"] = results
            submission["successful"] = sum(1 for r in results if r.get("status") in ("SUCCESS", "IN_PROGRESS"))
            submission["failed"] = sum(1 for r in results if r.get("status") == "FAILED")
            batch.submission_results = submission
            flag_modified(batch, "submission_results")
            if _status_may_change(batch, now):
                batch.status = _batch_status(results)

    await db.commit()
    return summary


async def recheck_in_progress_documents(
    db: AsyncSession,
    seller: Seller,
    client: Optional[CZClient] = None,
    max_documents: int = 200,
) -> Dict[str, Any]:
    """
    Asks True API for the final status of the seller's batch documents left in IN_PROGRESS.
    A confirmed document becomes SUCCESS, a rejected one FAILED with the GIS MT error, and the
    batch status is recomputed. The order gets the result only while it still waits for this document.
    KIZ statuses are not changed here: the live status sync and the reconcile button read them from True API.
    """
    if client is not None:
        return await _recheck_with_client(db, seller, client, max_documents)
    if not seller.cz_token_encrypted:
        return {"status": "no_token", "checked": 0}
    async with CZClient(inn=seller.cz_inn or "", token=decrypt(seller.cz_token_encrypted)) as own_client:
        return await _recheck_with_client(db, seller, own_client, max_documents)
