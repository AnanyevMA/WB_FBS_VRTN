"""
Batch submission waits for GIS MT a bounded time for all documents at once, keeps the batch PROCESSING
while it is sent so a reloaded page cannot sign it twice, and never loses documents that were already sent
when the CZ token expires mid-batch (case of batch 14721cd4: 7 documents polled one by one for 2 minutes).
"""
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException

from app.api.kiz.signature_batches import batch_has_items_to_sign, ensure_batch_not_processing
from app.database import AsyncSessionLocal, init_db
from app.models.kiz import BatchStatus, KizSignatureBatch
from app.models.seller import Seller
from app.services.cz_client import CZAPIError, CZClient, CZDocumentError, CZUnauthorizedError
from app.services.encryption import encrypt
from app.services.signature_batch_submitter import TOKEN_EXPIRED_NOT_SENT, execute_signed_batch_submission


@pytest.fixture(autouse=True)
async def setup_test_db():
    await init_db()


def _cis() -> str:
    return f"0104630199252674215{uuid.uuid4().hex[:12]}"


async def _seller_and_batch(db, codes):
    seller = Seller(
        id=str(uuid.uuid4()), name="Polling Seller", wb_supplier_id=f"WB-{uuid.uuid4().hex[:6]}",
        wb_api_token_encrypted=encrypt("wb"), cz_token_encrypted=encrypt("cz"), cz_inn="190207495060", is_active=True,
    )
    db.add(seller)
    batch = KizSignatureBatch(
        id=str(uuid.uuid4()), seller_id=seller.id, status=BatchStatus.PENDING_SIGNATURE,
        data_payload={"withdrawals": [{"kiz_code": c, "order_id": None} for c in codes], "returns": []},
    )
    db.add(batch)
    await db.commit()
    return seller, batch


def _payload(codes):
    return {"sign_mode": "client_cades", "signed_documents": [
        {"type": "LK_RECEIPT", "document_base64": "ZG9j", "signature_base64": "c2ln",
         "kiz_code": c, "order_id": None, "action": "WITHDRAWAL"}
        for c in codes
    ]}


@pytest.mark.asyncio
async def test_wait_for_documents_polls_all_documents_within_the_time_limit():
    calls = {"a": 0}

    async def fake_status(self, doc_id, pg="lp"):
        if doc_id == "a":
            calls["a"] += 1
            if calls["a"] < 3:
                raise CZAPIError("not found", 404)
            return {"status": "CHECKED_OK"}
        if doc_id == "b":
            return {"status": "CHECKED_NOT_OK", "errors": ["14: Недопустимый статус"]}
        raise CZAPIError("not found", 404)

    with patch.object(CZClient, "get_document_status", fake_status):
        outcomes = await CZClient(inn="1").wait_for_documents(["a", "b", "c"], timeout_seconds=0.2, interval_seconds=0.01)

    assert outcomes["a"] == {"status": "CHECKED_OK"}
    assert isinstance(outcomes["b"], CZDocumentError)
    assert "14" in outcomes["b"].message
    assert outcomes["c"] is None


@pytest.mark.asyncio
async def test_wait_for_documents_keeps_results_when_token_expires():
    async def fake_status(self, doc_id, pg="lp"):
        if doc_id == "a":
            return {"status": "CHECKED_OK"}
        raise CZUnauthorizedError("expired", 401)

    with patch.object(CZClient, "get_document_status", fake_status):
        outcomes = await CZClient(inn="1").wait_for_documents(["a", "b"], timeout_seconds=1, interval_seconds=0.01)

    assert outcomes == {"a": {"status": "CHECKED_OK"}, "b": None}


@pytest.mark.asyncio
async def test_documents_without_final_status_stay_in_progress_and_get_rechecked():
    async with AsyncSessionLocal() as db:
        codes = [_cis(), _cis()]
        seller, batch = await _seller_and_batch(db, codes)
        doc_ids = iter(["doc-ok", "doc-wait"])

        async def fake_status(self, doc_id, pg="lp"):
            if doc_id == "doc-ok":
                return {"status": "CHECKED_OK"}
            raise CZAPIError("not found", 404)

        with patch.object(CZClient, "submit_signed_document", new=AsyncMock(side_effect=lambda **kw: next(doc_ids))), \
             patch.object(CZClient, "get_document_status", fake_status), \
             patch("app.services.signature_batch_submitter.SUBMIT_POLL_SECONDS", 0.1), \
             patch("app.services.signature_batch_submitter.SUBMIT_POLL_INTERVAL_SECONDS", 0.01), \
             patch("app.services.signature_batch_submitter._schedule_recheck") as schedule:
            res = await execute_signed_batch_submission(seller=seller, batch=batch, payload=_payload(codes), db=db)

        assert (res["successful_submissions"], res["in_progress_submissions"], res["failed_submissions"]) == (1, 1, 0)
        schedule.assert_called_once_with(str(seller.id))
        await db.refresh(batch)
        by_doc = {r["doc_id"]: r["status"] for r in batch.submission_results["results"]}
        assert by_doc == {"doc-ok": "SUCCESS", "doc-wait": "IN_PROGRESS"}
        assert batch.status == BatchStatus.COMPLETED


@pytest.mark.asyncio
async def test_token_expiring_after_a_sent_document_does_not_resend_the_batch():
    async with AsyncSessionLocal() as db:
        codes = [_cis(), _cis(), _cis()]
        seller, batch = await _seller_and_batch(db, codes)
        sent = []

        async def fake_submit(self=None, **kw):
            if sent:
                raise CZUnauthorizedError("token expired", 401)
            sent.append(1)
            return "doc-first"

        with patch.object(CZClient, "submit_signed_document", new=AsyncMock(side_effect=fake_submit)), \
             patch.object(CZClient, "get_document_status", new=AsyncMock(return_value={"status": "CHECKED_OK"})):
            res = await execute_signed_batch_submission(seller=seller, batch=batch, payload=_payload(codes), db=db)

        assert (res["successful_submissions"], res["failed_submissions"]) == (1, 2)
        await db.refresh(batch)
        results = {r["kiz_code"]: r for r in batch.submission_results["results"]}
        assert results[codes[0]]["status"] == "SUCCESS"
        assert results[codes[1]]["error"] == TOKEN_EXPIRED_NOT_SENT
        assert results[codes[2]]["status"] == "FAILED"
        assert batch.status == BatchStatus.PARTIALLY_COMPLETED
        # The two documents that were not sent can be signed again
        assert batch_has_items_to_sign(batch)


@pytest.mark.asyncio
async def test_token_expired_before_sending_restores_the_batch_status():
    async with AsyncSessionLocal() as db:
        codes = [_cis()]
        seller, batch = await _seller_and_batch(db, codes)

        with patch.object(CZClient, "submit_signed_document", new=AsyncMock(side_effect=CZUnauthorizedError("expired", 401))):
            with pytest.raises(CZUnauthorizedError):
                await execute_signed_batch_submission(seller=seller, batch=batch, payload=_payload(codes), db=db)

        await db.refresh(batch)
        assert batch.status == BatchStatus.PENDING_SIGNATURE


def test_processing_batch_cannot_be_signed_again_until_stale():
    batch = KizSignatureBatch(id="b", seller_id="s", status=BatchStatus.PROCESSING)
    batch.updated_at = datetime.now(timezone.utc) - timedelta(seconds=30)
    with pytest.raises(HTTPException) as exc:
        ensure_batch_not_processing(batch)
    assert exc.value.status_code == 409

    batch.updated_at = datetime.now(timezone.utc) - timedelta(minutes=15)
    ensure_batch_not_processing(batch)

    batch.status = BatchStatus.PENDING_SIGNATURE
    batch.updated_at = datetime.now(timezone.utc)
    ensure_batch_not_processing(batch)


def test_batch_has_items_to_sign():
    done = KizSignatureBatch(id="b", seller_id="s", data_payload={
        "withdrawals": [{"kiz_code": "a", "needs_withdrawal": False, "is_already_withdrawn": True}],
        "returns": [{"kiz_code": "b", "needs_cz_return": False, "is_already_in_circulation": True}],
    })
    assert not batch_has_items_to_sign(done)

    pending_return = KizSignatureBatch(id="b", seller_id="s", data_payload={
        "withdrawals": [], "returns": [{"kiz_code": "b", "needs_cz_return": True}],
    })
    assert batch_has_items_to_sign(pending_return)
