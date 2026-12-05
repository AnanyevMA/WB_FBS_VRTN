"""
Tests for the recheck of signature batch documents left in IN_PROGRESS
and for the longer 404 grace while waiting for a document.
"""
import uuid
from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

import pytest

from app.database import AsyncSessionLocal, init_db
from app.models.kiz import BatchStatus, KizSignatureBatch
from app.models.order import KizStatus, Order, OrderStatus
from app.models.seller import Seller
from app.services.auth_service import ensure_initial_admin
from app.services.cz_client import CZAPIError, CZClient, CZUnauthorizedError
from app.services.cz_document_recheck import recheck_in_progress_documents


@pytest.fixture(autouse=True)
async def setup_test_db():
    await init_db()
    async with AsyncSessionLocal() as session:
        await ensure_initial_admin(session)


async def _seed(db, order_doc_status="IN_PROGRESS", batch_status=BatchStatus.COMPLETED, signed_at=None):
    seller_id = str(uuid.uuid4())
    seller = Seller(id=seller_id, name="Recheck Seller", cz_inn="190207495060", cz_token_encrypted="tok", wb_api_token_encrypted="mock_token")
    db.add(seller)
    order_id = int(str(uuid.uuid4().int)[:10])
    db.add(Order(
        id=order_id,
        seller_id=seller_id,
        wb_created_at=datetime(2026, 11, 20, tzinfo=timezone.utc),
        status=OrderStatus.DELIVERED,
        wb_status="sold",
        kiz_status=KizStatus.WITHDRAWN,
        kiz_code="0104630199252612215*RECHECK_A",
        cz_withdrawal_doc_id="doc-a",
        cz_doc_status=order_doc_status,
    ))
    batch = KizSignatureBatch(
        id=str(uuid.uuid4()),
        seller_id=seller_id,
        source="unified_reconciliation",
        status=batch_status,
        signed_at=signed_at or datetime.now(timezone.utc),
        submission_results={"results": [
            {"kiz_code": "0104630199252612215*RECHECK_A", "order_id": order_id, "doc_id": "doc-a", "status": "IN_PROGRESS", "cz_status": "IN_PROGRESS"},
            {"kiz_code": "0104630199252612215*RECHECK_B", "order_id": None, "doc_id": "doc-b", "status": "IN_PROGRESS", "cz_status": "IN_PROGRESS"},
            {"kiz_code": "0104630199252612215*RECHECK_C", "order_id": None, "doc_id": "doc-c", "status": "IN_PROGRESS", "cz_status": "IN_PROGRESS"},
            {"kiz_code": "0104630199252612215*RECHECK_D", "order_id": None, "doc_id": "doc-d", "status": "SUCCESS", "cz_status": "CHECKED_OK"},
        ], "successful": 4, "failed": 0},
    )
    db.add(batch)
    await db.commit()
    return seller, batch, order_id


def _doc_info(doc_id, *args, **kwargs):
    if doc_id == "doc-a":
        return {"status": "CHECKED_OK"}
    if doc_id == "doc-b":
        return {"status": "CHECKED_NOT_OK", "errors": ["14: Недопустимый статус кода идентификации"]}
    raise CZAPIError("not found", 404)


@pytest.mark.asyncio
async def test_recheck_records_final_document_statuses():
    async with AsyncSessionLocal() as db:
        seller, batch, order_id = await _seed(db)
        client = AsyncMock()
        client.get_document_info = AsyncMock(side_effect=_doc_info)

        summary = await recheck_in_progress_documents(db=db, seller=seller, client=client)

        assert summary["status"] == "ok"
        assert (summary["checked"], summary["confirmed"], summary["rejected"], summary["pending"]) == (3, 1, 1, 1)
        assert summary["orders_updated"] == 1
        await db.refresh(batch)
        by_doc = {r["doc_id"]: r for r in batch.submission_results["results"]}
        assert by_doc["doc-a"]["status"] == "SUCCESS"
        assert by_doc["doc-b"]["status"] == "FAILED"
        assert "14" in by_doc["doc-b"]["error"]
        assert by_doc["doc-c"]["status"] == "IN_PROGRESS"
        assert by_doc["doc-d"]["status"] == "SUCCESS"
        assert batch.status == BatchStatus.PARTIALLY_COMPLETED
        order = await db.get(Order, order_id)
        assert order.cz_doc_status == "CHECKED_OK"


@pytest.mark.asyncio
async def test_recheck_does_not_touch_order_that_moved_on():
    async with AsyncSessionLocal() as db:
        seller, batch, order_id = await _seed(db, order_doc_status="CHECKED_NOT_OK")
        client = AsyncMock()
        client.get_document_info = AsyncMock(side_effect=_doc_info)

        summary = await recheck_in_progress_documents(db=db, seller=seller, client=client)

        assert summary["orders_updated"] == 0
        order = await db.get(Order, order_id)
        assert order.cz_doc_status == "CHECKED_NOT_OK"


@pytest.mark.asyncio
async def test_recheck_keeps_results_checked_before_token_expired():
    async with AsyncSessionLocal() as db:
        seller, batch, _ = await _seed(db)

        def info(doc_id, *args, **kwargs):
            if doc_id == "doc-a":
                return {"status": "CHECKED_OK"}
            raise CZUnauthorizedError("expired", 401)

        client = AsyncMock()
        client.get_document_info = AsyncMock(side_effect=info)

        summary = await recheck_in_progress_documents(db=db, seller=seller, client=client)

        assert summary["status"] == "token_expired"
        assert summary["confirmed"] == 1
        await db.refresh(batch)
        by_doc = {r["doc_id"]: r for r in batch.submission_results["results"]}
        assert by_doc["doc-a"]["status"] == "SUCCESS"
        assert by_doc["doc-b"]["status"] == "IN_PROGRESS"


@pytest.mark.asyncio
async def test_wait_for_document_tolerates_more_not_found_answers():
    answers = [CZAPIError("nf", 404)] * 5 + [{"status": "CHECKED_OK"}]

    async def fake_status(self, doc_id, pg="lp"):
        item = answers_iter.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    with patch.object(CZClient, "get_document_status", fake_status), \
         patch("app.services.cz_client.asyncio.sleep", new=AsyncMock()):
        answers_iter = list(answers)
        res = await CZClient(inn="1").wait_for_document("d", max_attempts=12, interval_seconds=0, not_found_attempts=8)
        assert res["status"] == "CHECKED_OK"

        answers_iter = list(answers)
        with pytest.raises(CZAPIError):
            await CZClient(inn="1").wait_for_document("d", max_attempts=12, interval_seconds=0)


@pytest.mark.asyncio
async def test_recheck_keeps_cancelled_batch_status():
    async with AsyncSessionLocal() as db:
        seller, batch, _ = await _seed(db, batch_status=BatchStatus.CANCELLED)
        client = AsyncMock()
        client.get_document_info = AsyncMock(side_effect=_doc_info)

        await recheck_in_progress_documents(db=db, seller=seller, client=client)

        await db.refresh(batch)
        by_doc = {r["doc_id"]: r for r in batch.submission_results["results"]}
        assert by_doc["doc-b"]["status"] == "FAILED"
        assert batch.status == BatchStatus.CANCELLED


@pytest.mark.asyncio
async def test_recheck_keeps_status_of_old_batch():
    async with AsyncSessionLocal() as db:
        seller, batch, _ = await _seed(db, signed_at=datetime(2026, 9, 30, tzinfo=timezone.utc))
        client = AsyncMock()
        client.get_document_info = AsyncMock(side_effect=_doc_info)

        await recheck_in_progress_documents(db=db, seller=seller, client=client)

        await db.refresh(batch)
        by_doc = {r["doc_id"]: r for r in batch.submission_results["results"]}
        assert by_doc["doc-b"]["status"] == "FAILED"
        assert batch.status == BatchStatus.COMPLETED
