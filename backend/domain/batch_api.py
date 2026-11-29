from uuid import UUID

from fastapi import APIRouter, Depends

from core.access import allow
from core.db import transaction
from domain.batch_inputs import ConfirmBatch, CreateBatch
from domain.batch_service import confirm_batch, create_batch
from domain.batch_store import get_batch

router = APIRouter(prefix="/allocation-batches", tags=["批次配卷"])


@router.post("", status_code=201)
def submit_batch(body: CreateBatch, actor=Depends(allow("admin", "operator"))):
    with transaction() as conn:
        return create_batch(conn, body, actor["username"])


@router.post("/{batch_id}/confirm", dependencies=[Depends(allow("admin"))])
def confirm(batch_id: UUID, body: ConfirmBatch, actor=Depends(allow("admin"))):
    with transaction() as conn:
        return confirm_batch(conn, batch_id, body.idempotency_key, actor["username"])


@router.get("/{batch_id}", dependencies=[Depends(allow("admin", "operator", "viewer"))])
def detail(batch_id: UUID):
    with transaction() as conn:
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        batch = get_batch(conn, batch_id)
        sheets = conn.execute(
            "SELECT id, window_code, roll_code, orientation, allowance_mm, geometry "
            "FROM cut_sheets WHERE batch_id = %s ORDER BY issued_order", (batch_id,),
        ).fetchall()
        return {**batch, "cut_sheets": sheets}
