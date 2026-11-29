import threading

import psycopg
import pytest
from psycopg.rows import dict_row

from core.config import DATABASE_URL
from core.db import transaction
from core.errors import DomainError
from domain.batch_inputs import BatchWindow, CreateBatch
from domain.batch_service import confirm_batch, create_batch
from domain.batch_store import get_batch
from domain.inventory import get_roll

FINISH = "TFIN"

ROLLS = [
    # code, width, edge, pattern, thickness, initial_length
    ("TROLL-BIG", 1220, 20, "lengthwise", 110, 4000),
    ("TROLL-NAR", 530, 15, "lengthwise", 100, 8000),
    ("TROLL-NEU", 1120, 10, "neutral", 100, 9000),
    ("TROLL-SHORT", 1220, 20, "lengthwise", 110, 600),
]

# code, width, height, bevel_l, bevel_r, bleed, axis, allow_seam
WINDOWS = [
    ("TW-V", 1000, 1200, 10, 10, 20, "vertical", False),
    ("TW-V2", 1000, 1100, 10, 10, 20, "vertical", False),
    ("TW-H", 1000, 700, 10, 10, 15, "any", False),
    ("TW-NONE", 3000, 1200, 0, 0, 40, "vertical", False),
]

TEST_ROLL_CODES = [r[0] for r in ROLLS]
TEST_WINDOW_CODES = [w[0] for w in WINDOWS]


def _clean(conn):
    conn.execute(
        "DELETE FROM cut_receipts WHERE sheet_id IN (SELECT id FROM cut_sheets WHERE batch_id IS NOT NULL "
        "OR window_code = ANY(%s))", (TEST_WINDOW_CODES,),
    )
    conn.execute("DELETE FROM allocation_batch_confirmations")
    conn.execute("DELETE FROM cut_sheets WHERE window_code = ANY(%s)", (TEST_WINDOW_CODES,))
    conn.execute("DELETE FROM allocation_batches WHERE code LIKE 'BATCH-%%'")
    conn.execute("DELETE FROM window_profiles WHERE code = ANY(%s)", (TEST_WINDOW_CODES,))
    conn.execute("DELETE FROM film_rolls WHERE code = ANY(%s)", (TEST_ROLL_CODES,))


def _seed(conn):
    with conn.cursor() as cur:
        cur.executemany(
            """INSERT INTO film_rolls (code, finish_code, width_mm, edge_damage_mm, pattern,
                   thickness_um, initial_length_mm) VALUES (%s,%s,%s,%s,%s,%s,%s)""",
            [(c, FINISH, w, e, p, t, n) for (c, w, e, p, t, n) in ROLLS],
        )
        cur.executemany(
            """INSERT INTO window_profiles (code, exhibit, finish_code, width_mm, height_mm,
                   bevel_left_mm, bevel_right_mm, bleed_mm, pattern_axis, allow_seam)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
            [(c, c, FINISH, w, h, bl, br, bl2, ax, seam)
             for (c, w, h, bl, br, bl2, ax, seam) in WINDOWS],
        )


@pytest.fixture()
def conn():
    with transaction() as connection:
        _clean(connection)
        _seed(connection)
        yield connection
        _clean(connection)


def _batch(*pairs, key):
    return CreateBatch(
        idempotency_key=key,
        windows=[BatchWindow(window_code=code, window_revision=1) for code in pairs],
    )


def _allowance(conn, window_code, roll_code):
    from domain.fit_geometry import enumerate_fits
    from domain.history import feature_values, observations
    from domain.scrap_model import predict_loss

    window = next(
        r for r in conn.execute("SELECT * FROM window_profiles").fetchall() if r["code"] == window_code
    )
    roll = get_roll(conn, roll_code)
    hist = observations(conn)
    best = None
    try:
        fits = enumerate_fits(window, roll)
    except DomainError:
        return None
    for fit in fits:
        loss, _ = predict_loss(hist, feature_values(window, roll, fit))
        allowance = fit["feed_mm"] + loss
        if best is None or allowance < best:
            best = allowance
    return best


def test_create_and_confirm_signs_every_window_with_roll_and_method(conn):
    created = create_batch(conn, _batch("TW-V", key="k-create-001"), "admin")
    assert created["status"] == "planned"
    assert created["plan"][0]["window_code"] == "TW-V"
    assert created["plan"][0]["roll_code"] == "TROLL-BIG"
    assert created["plan"][0]["cut_method"] == "direct-straight"

    signed = confirm_batch(conn, created["id"], "confirm-001", "admin")
    assert signed["status"] == "signed"
    assert len(signed["sheet_ids"]) == 1
    roll = get_roll(conn, "TROLL-BIG")
    assert roll["reserved_mm"] == created["plan"][0]["allowance_mm"]

    stored = get_batch(conn, created["id"])
    assert [p["window_code"] for p in stored["plan"]] == ["TW-V"]
    sheet = conn.execute(
        "SELECT * FROM cut_sheets WHERE batch_id = %s", (created["id"],),
    ).fetchone()
    assert sheet["state"] == "issued"
    assert sheet["roll_code"] == "TROLL-BIG"
    assert sheet["geometry"]["cut_method"] == "direct-straight"


def test_create_idempotency_does_not_duplicate_batch(conn):
    first = create_batch(conn, _batch("TW-V", key="k-idem-create"), "admin")
    second = create_batch(conn, _batch("TW-V", key="k-idem-create"), "admin")
    assert first["id"] == second["id"]
    count = conn.execute("SELECT count(*) AS n FROM allocation_batches WHERE idempotency_key='k-idem-create'").fetchone()
    assert count["n"] == 1


def test_confirm_idempotency_does_not_reserve_twice(conn):
    created = create_batch(conn, _batch("TW-V", key="k-idem-confirm"), "admin")
    first = confirm_batch(conn, created["id"], "confirm-idem-1", "admin")
    second = confirm_batch(conn, created["id"], "confirm-idem-1", "admin")
    assert first["id"] == second["id"]
    roll = get_roll(conn, "TROLL-BIG")
    assert roll["reserved_mm"] == created["plan"][0]["allowance_mm"]
    sheets = conn.execute("SELECT count(*) AS n FROM cut_sheets WHERE batch_id=%s", (created["id"],)).fetchone()
    assert sheets["n"] == 1
    confirmations = conn.execute("SELECT count(*) AS n FROM allocation_batch_confirmations").fetchone()
    assert confirmations["n"] == 1


def test_later_batch_replans_against_remaining_rolls(conn):
    # First batch reserves TROLL-BIG for TW-V.
    first = create_batch(conn, _batch("TW-V", key="k-replan-0001"), "admin")
    confirm_batch(conn, first["id"], "confirm-replan-0001", "admin")
    assert first["plan"][0]["roll_code"] == "TROLL-BIG"
    reserved_first = first["plan"][0]["allowance_mm"]

    # Second batch uses different windows: TW-V2 only fits BIG (vertical, no seam),
    # while TW-H can also rotate onto the neutral roll. It must re-plan against the
    # reduced ledger and still sign every window.
    second = create_batch(conn, _batch("TW-V2", "TW-H", key="k-replan-0002"), "admin")
    assert second["status"] == "planned"
    signed = confirm_batch(conn, second["id"], "confirm-replan-0002", "admin")
    assert signed["status"] == "signed"
    chosen = {p["window_code"]: p["roll_code"] for p in signed["plan"]}
    assert chosen["TW-V2"] == "TROLL-BIG"

    used = {}
    for plan in (first["plan"], signed["plan"]):
        for item in plan:
            used[item["roll_code"]] = used.get(item["roll_code"], 0) + item["allowance_mm"]
    for roll_code, total in used.items():
        assert get_roll(conn, roll_code)["reserved_mm"] == total
    assert get_roll(conn, "TROLL-BIG")["reserved_mm"] >= reserved_first
    # The two batches together reserved on at least the BIG roll; TW-H may have
    # spilled to NEU so total reservations match the ledger exactly.
    big = get_roll(conn, "TROLL-BIG")
    neu = get_roll(conn, "TROLL-NEU")
    assert big["reserved_mm"] + neu["reserved_mm"] == sum(used.values())


def test_window_with_issued_sheet_blocks_a_new_batch(conn):
    # Re-submitting the same window must not reserve film a second time.
    first = create_batch(conn, _batch("TW-V", key="k-dup-0001"), "admin")
    confirm_batch(conn, first["id"], "confirm-dup-0001", "admin")
    second = create_batch(conn, _batch("TW-V", key="k-dup-0002"), "admin")
    assert second["status"] == "planned"
    result = confirm_batch(conn, second["id"], "confirm-dup-0002", "admin")
    assert result["status"] == "rejected"
    assert "already has an issued cut sheet" in result["reject_reason"]
    # Only the first batch's single reservation exists.
    assert conn.execute(
        "SELECT count(*) AS n FROM cut_sheets WHERE state='issued' AND window_code = ANY(%s)",
        (TEST_WINDOW_CODES,),
    ).fetchone()["n"] == 1


def test_batch_with_unestimable_window_is_rejected_at_confirm_and_signs_nothing(conn):
    created = create_batch(conn, _batch("TW-V", "TW-NONE", key="k-reject-nofit-01"), "admin")
    # Submission only plans; the structural problem is recorded but nothing is signed.
    assert created["status"] == "planned"
    assert created["plan"] == []
    assert "TW-NONE" in created["planning_note"]
    assert conn.execute(
        "SELECT count(*) AS n FROM cut_sheets WHERE window_code = ANY(%s)", (TEST_WINDOW_CODES,),
    ).fetchone()["n"] == 0

    result = confirm_batch(conn, created["id"], "confirm-rejected-01", "admin")
    assert result["status"] == "rejected"
    assert "TW-NONE" in result["reject_reason"]
    assert conn.execute(
        "SELECT count(*) AS n FROM cut_sheets WHERE window_code = ANY(%s)", (TEST_WINDOW_CODES,),
    ).fetchone()["n"] == 0
    for code in TEST_ROLL_CODES:
        assert get_roll(conn, code)["reserved_mm"] == 0
    # A rejected batch cannot later be confirmed.
    with pytest.raises(DomainError) as exc:
        confirm_batch(conn, created["id"], "confirm-rejected-02", "admin")
    assert exc.value.status == 409


def test_confirm_rejects_whole_batch_when_remaining_stock_cannot_cover_it(conn):
    # First batch consumes enough of BIG that the two later windows cannot both fit.
    first = create_batch(conn, _batch("TW-V", key="k-stock-1"), "admin")
    confirm_batch(conn, first["id"], "confirm-stock-1", "admin")

    later = create_batch(conn, _batch("TW-V2", "TW-H", key="k-stock-2"), "admin")
    # At planning time BIG still looks large enough, so it stays planned.
    assert later["status"] == "planned"
    # Force a concurrent reservation by shrinking BIG's free length, then confirm.
    conn.execute(
        "UPDATE film_rolls SET reserved_mm = initial_length_mm - 100 WHERE code='TROLL-BIG'"
    )
    result = confirm_batch(conn, later["id"], "confirm-stock-2", "admin")
    assert result["status"] == "rejected"
    assert "remaining roll length" in result["reject_reason"]
    # No sheets from the rejected batch, and the forced reservation is the only one.
    assert conn.execute(
        "SELECT count(*) AS n FROM cut_sheets WHERE batch_id=%s", (later["id"],),
    ).fetchone()["n"] == 0
    big = get_roll(conn, "TROLL-BIG")
    assert big["reserved_mm"] == big["initial_length_mm"] - 100


def test_replan_prefers_minimum_total_then_fewer_rolls(conn):
    # TW-V is vertical-grain and only fits BIG; TW-H can rotate onto NEU as well.
    allow_big_v = _allowance(conn, "TW-V", "TROLL-BIG")
    assert _allowance(conn, "TW-V", "TROLL-NEU") is None
    allow_big_h = _allowance(conn, "TW-H", "TROLL-BIG")
    allow_neu_h = _allowance(conn, "TW-H", "TROLL-NEU")
    created = create_batch(conn, _batch("TW-V", "TW-H", key="k-opt-0001"), "admin")
    plan = {p["window_code"]: p for p in created["plan"]}
    expected_total = min(allow_big_v + allow_big_h, allow_big_v + allow_neu_h)
    assert sum(p["allowance_mm"] for p in created["plan"]) == expected_total
    # On an exact length tie, keeping both windows on one roll beats splitting.
    if allow_big_h == allow_neu_h:
        assert plan["TW-H"]["roll_code"] == "TROLL-BIG"
        assert created["roll_count"] == 1


def _new_connection():
    return psycopg.connect(DATABASE_URL, row_factory=dict_row, connect_timeout=5)


def test_concurrent_confirmations_serialize_and_never_oversell():
    # Seed and commit first so the worker threads' fresh connections can see it.
    with _new_connection() as conn:
        _clean(conn)
        _seed(conn)
        # BIG can host exactly one window (allowances 1405 / 1305), never both.
        conn.execute("UPDATE film_rolls SET initial_length_mm=2000 WHERE code='TROLL-BIG'")
        conn.commit()

    barrier = threading.Barrier(2)
    outcomes = {}

    def worker(name, create_key, confirm_key, window):
        # Every request opens its own short-lived connection, matching the API,
        # so the advisory lock is released as soon as the transaction commits.
        with _new_connection() as conn:
            batch = create_batch(
                conn,
                CreateBatch(
                    idempotency_key=create_key,
                    windows=[BatchWindow(window_code=window, window_revision=1)],
                ),
                "admin",
            )
            batch_id = batch["id"]
        barrier.wait()
        with _new_connection() as conn:
            result = confirm_batch(conn, batch_id, confirm_key, "admin")
            outcomes[name] = result["status"]

    threads = [
        threading.Thread(target=worker, args=("A", "conc-key-0001", "conc-conf-0001", "TW-V")),
        threading.Thread(target=worker, args=("B", "conc-key-0002", "conc-conf-0002", "TW-V2")),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    try:
        assert sorted(outcomes.values()) == ["rejected", "signed"]
        with _new_connection() as conn:
            big = get_roll(conn, "TROLL-BIG")
            assert big["reserved_mm"] + big["consumed_mm"] <= big["initial_length_mm"]
            issued = conn.execute(
                "SELECT count(*) AS n FROM cut_sheets "
                "WHERE state='issued' AND window_code IN ('TW-V','TW-V2')"
            ).fetchone()
            assert issued["n"] == 1
            batches = conn.execute(
                "SELECT idempotency_key, status FROM allocation_batches "
                "WHERE idempotency_key IN ('conc-key-0001','conc-key-0002')"
            ).fetchall()
            assert sorted(row["status"] for row in batches) == ["rejected", "signed"]
    finally:
        with _new_connection() as conn:
            _clean(conn)
            conn.commit()
