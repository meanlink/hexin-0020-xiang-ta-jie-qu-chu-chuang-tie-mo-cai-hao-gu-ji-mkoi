import pytest
from fastapi.testclient import TestClient

import core.readiness as readiness
from main import app
from tests.test_batch_service import TEST_ROLL_CODES, TEST_WINDOW_CODES, _clean, _seed


class _FakeRedis:
    def ping(self):
        return True

    def set(self, *args, **kwargs):
        return True

    def exists(self, *args):
        return 1


@pytest.fixture()
def client():
    readiness.cache = _FakeRedis()
    with TestClient(app) as test_client:
        from core.db import transaction
        with transaction() as conn:
            _clean(conn)
            _seed(conn)
        yield test_client
        with transaction() as conn:
            _clean(conn)


def _token(client, username, password):
    resp = client.post("/auth/login", json={"username": username, "password": password})
    assert resp.status_code == 200, resp.text
    return resp.json()["access_token"]


def test_batch_http_flow_and_rbac(client):
    admin = _token(client, "admin", "admin-hexin-demo")
    viewer = _token(client, "viewer", "viewer-hexin-demo")

    # Viewer cannot create batches.
    denied = client.post(
        "/allocation-batches",
        headers={"Authorization": f"Bearer {viewer}"},
        json={"idempotency_key": "http-deny-0001", "windows": [{"window_code": "TW-V", "window_revision": 1}]},
    )
    assert denied.status_code == 403

    payload = {
        "idempotency_key": "http-batch-0001",
        "windows": [{"window_code": "TW-V", "window_revision": 1}],
    }
    created = client.post(
        "/allocation-batches", headers={"Authorization": f"Bearer {admin}"}, json=payload,
    )
    assert created.status_code == 201
    batch = created.json()
    assert batch["status"] == "planned"
    assert batch["plan"][0]["cut_method"] == "direct-straight"
    batch_id = batch["id"]

    # Idempotent re-submit returns the same batch, not a new one.
    again = client.post(
        "/allocation-batches", headers={"Authorization": f"Bearer {admin}"}, json=payload,
    )
    assert again.status_code == 201
    assert again.json()["id"] == batch_id

    confirmed = client.post(
        f"/allocation-batches/{batch_id}/confirm",
        headers={"Authorization": f"Bearer {admin}"},
        json={"idempotency_key": "http-confirm-0001"},
    )
    assert confirmed.status_code == 200
    body = confirmed.json()
    assert body["status"] == "signed"
    assert len(body["sheet_ids"]) == 1

    detail = client.get(
        f"/allocation-batches/{batch_id}", headers={"Authorization": f"Bearer {viewer}"},
    )
    assert detail.status_code == 200
    detail_body = detail.json()
    assert detail_body["status"] == "signed"
    assert len(detail_body["cut_sheets"]) == 1
    sheet = detail_body["cut_sheets"][0]
    assert sheet["window_code"] == "TW-V"
    assert sheet["roll_code"] == "TROLL-BIG"
    assert sheet["geometry"]["cut_method"] == "direct-straight"


def test_batch_http_rejects_unfittable_window_without_signing(client):
    admin = _token(client, "admin", "admin-hexin-demo")
    resp = client.post(
        "/allocation-batches",
        headers={"Authorization": f"Bearer {admin}"},
        json={
            "idempotency_key": "http-reject-0001",
            "windows": [
                {"window_code": "TW-V", "window_revision": 1},
                {"window_code": "TW-NONE", "window_revision": 1},
            ],
        },
    )
    assert resp.status_code == 201
    body = resp.json()
    # Submission only plans; rejection happens on confirm.
    assert body["status"] == "planned"
    assert body["plan"] == []
    assert "TW-NONE" in body["planning_note"]

    confirmed = client.post(
        f"/allocation-batches/{body['id']}/confirm",
        headers={"Authorization": f"Bearer {admin}"},
        json={"idempotency_key": "http-confirm-reject-01"},
    )
    result = confirmed.json()
    assert result["status"] == "rejected"
    assert "TW-NONE" in result["reject_reason"]

    from core.db import transaction
    with transaction() as conn:
        assert conn.execute(
            "SELECT count(*) AS n FROM cut_sheets WHERE window_code = ANY(%s)", (TEST_WINDOW_CODES,),
        ).fetchone()["n"] == 0
        for code in TEST_ROLL_CODES:
            row = conn.execute("SELECT reserved_mm FROM film_rolls WHERE code=%s", (code,)).fetchone()
            assert row["reserved_mm"] == 0
