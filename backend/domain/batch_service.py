from uuid import uuid4

from psycopg.types.json import Jsonb

from core.errors import DomainError
from domain.batch_planner import plan_allocation
from domain.fit_geometry import enumerate_fits
from domain.history import FEATURES, feature_values, observations
from domain.inventory import available_length, get_roll
from domain.openings import check_revision, get_window
from domain.scrap_model import predict_loss
from domain.sheet_store import insert_draft

BATCH_LOCK_KEY = 884302
MAX_REJECT_REASON = 240


def _load_batch_windows(conn, entries):
    codes = [entry["window_code"] for entry in entries]
    if len(set(codes)) != len(codes):
        raise DomainError(422, "a window can only appear once in an allocation batch")
    windows = []
    for entry in entries:
        window = get_window(conn, entry["window_code"], lock=True)
        check_revision(window, entry["window_revision"])
        windows.append(window)
    return windows


def _rolls_for_finish(conn, finish_code):
    return conn.execute(
        "SELECT * FROM film_rolls WHERE finish_code = %s ORDER BY code", (finish_code,),
    ).fetchall()


def _candidate_options(conn, windows):
    """One option list per window. Only estimable, compliant cut methods survive."""
    history = observations(conn)
    loss_cache = {}

    def estimate(profile):
        # The model retrain cost only depends on the feature vector; memoize it
        # so repeated geometries across windows/rolls do not refit the regressor.
        key = tuple(profile[field] for field in FEATURES)
        if key not in loss_cache:
            try:
                loss_cache[key] = predict_loss(history, profile)
            except DomainError as exc:
                loss_cache[key] = exc
        cached = loss_cache[key]
        if isinstance(cached, DomainError):
            raise cached
        return cached

    options = []
    for window in windows:
        candidates = []
        for roll in _rolls_for_finish(conn, window["finish_code"]):
            try:
                fits = enumerate_fits(window, roll)
            except DomainError:
                # Grain/finish rules make this roll illegal for the window.
                continue
            for fit in fits:
                profile = feature_values(window, roll, fit)
                try:
                    loss_mm, metrics = estimate(profile)
                except DomainError:
                    # Scrap allowance cannot be estimated: this cut method sits out.
                    continue
                allowance = fit["feed_mm"] + loss_mm
                candidates.append({
                    "window_code": window["code"],
                    "window_revision": window["revision"],
                    "roll_code": roll["code"],
                    "cut_method": fit["cut_method"],
                    "orientation": fit["orientation"],
                    "feed_mm": fit["feed_mm"],
                    "predicted_loss_mm": loss_mm,
                    "allowance_mm": allowance,
                    "fit": fit,
                    "metrics": metrics,
                })
        options.append(candidates)
    return options


def _build_plan(conn, windows):
    options = _candidate_options(conn, windows)
    capacities = {
        roll["code"]: available_length(roll)
        for roll in conn.execute("SELECT * FROM film_rolls ORDER BY code").fetchall()
    }
    assignment = plan_allocation(options, capacities)
    if assignment is None:
        uncovered = [
            window["code"] for window, candidates in zip(windows, options) if not candidates
        ]
        if uncovered:
            reason = "no estimable compliant cut method for: " + ", ".join(uncovered)
        else:
            reason = "remaining roll length cannot cover the whole batch"
        return None, reason[:MAX_REJECT_REASON]
    return assignment, None


def _next_batch_code(conn):
    row = conn.execute("SELECT count(*) AS n FROM allocation_batches").fetchone()
    return f"BATCH-{row['n'] + 1:04d}"


def _snapshot(assignment):
    return [
        {
            "window_code": item["window_code"],
            "window_revision": item["window_revision"],
            "roll_code": item["roll_code"],
            "cut_method": item["cut_method"],
            "orientation": item["orientation"],
            "feed_mm": item["feed_mm"],
            "predicted_loss_mm": item["predicted_loss_mm"],
            "allowance_mm": item["allowance_mm"],
        }
        for item in assignment
    ]


def create_batch(conn, payload, actor):
    """Plan a batch but never sign it.

    A submission is always persisted as ``planned``. Structural problems (no
    estimable compliant cut method) or current capacity shortfalls are recorded
    in ``planning_note``; the final sign-or-return decision belongs to confirm.
    """
    entries = [entry.model_dump() for entry in payload.windows]
    conn.execute("SELECT pg_advisory_xact_lock(%s)", (BATCH_LOCK_KEY,))

    existing = conn.execute(
        "SELECT * FROM allocation_batches WHERE idempotency_key = %s",
        (payload.idempotency_key,),
    ).fetchone()
    if existing is not None:
        return _serialize(conn, existing)

    windows = _load_batch_windows(conn, entries)
    assignment, reason = _build_plan(conn, windows)
    batch_id = uuid4()
    code = _next_batch_code(conn)
    if assignment is None:
        conn.execute(
            """INSERT INTO allocation_batches (id, code, idempotency_key, status, window_codes,
                    window_revisions, plan, planning_note, created_by)
               VALUES (%s,%s,%s,'planned',%s,%s,%s,%s,%s)""",
            (batch_id, code, payload.idempotency_key,
             [w["code"] for w in windows], [w["revision"] for w in windows],
             Jsonb([]), reason, actor),
        )
        _insert_batch_windows(conn, batch_id, entries)
        return _serialize(conn, _get_batch(conn, batch_id))

    total = sum(item["allowance_mm"] for item in assignment)
    conn.execute(
        """INSERT INTO allocation_batches (id, code, idempotency_key, status, window_codes,
                window_revisions, total_reserved_mm, roll_count, plan, created_by)
           VALUES (%s,%s,%s,'planned',%s,%s,%s,%s,%s,%s)""",
        (batch_id, code, payload.idempotency_key,
         [w["code"] for w in windows], [w["revision"] for w in windows],
         total, len({item["roll_code"] for item in assignment}),
         Jsonb(_snapshot(assignment)), actor),
    )
    _insert_batch_windows(conn, batch_id, entries)
    return _serialize(conn, _get_batch(conn, batch_id))


def _insert_batch_windows(conn, batch_id, entries):
    with conn.cursor() as cursor:
        cursor.executemany(
            """INSERT INTO allocation_batch_windows (batch_id, position, window_code, window_revision)
               VALUES (%s,%s,%s,%s)""",
            [(batch_id, pos, entry["window_code"], entry["window_revision"])
             for pos, entry in enumerate(entries)],
        )


def _window_has_issued_sheet(conn, code):
    return conn.execute(
        "SELECT 1 FROM cut_sheets WHERE window_code = %s AND state = 'issued'", (code,),
    ).fetchone() is not None


def confirm_batch(conn, batch_id, idempotency_key, actor):
    conn.execute("SELECT pg_advisory_xact_lock(%s)", (BATCH_LOCK_KEY,))
    batch = _get_batch(conn, batch_id)

    idem = conn.execute(
        "SELECT batch_id FROM allocation_batch_confirmations WHERE idempotency_key = %s",
        (idempotency_key,),
    ).fetchone()
    if idem is not None:
        return _serialize(conn, _get_batch(conn, idem["batch_id"]))

    if batch["status"] == "signed":
        raise DomainError(409, "allocation batch already signed")
    if batch["status"] == "rejected":
        raise DomainError(409, "allocation batch was rejected and cannot be signed")

    # Lock every window and roll involved, in code order, then re-plan against
    # whatever length other batches have left.
    entries = [
        {"window_code": code, "window_revision": revision}
        for code, revision in zip(batch["window_codes"], batch["window_revisions"])
    ]
    windows = _load_batch_windows(conn, entries)
    conflicted = [w["code"] for w in windows if _window_has_issued_sheet(conn, w["code"])]
    if conflicted:
        return _reject(conn, batch, "window already has an issued cut sheet: " + ", ".join(conflicted))

    assignment, reason = _build_plan(conn, windows)
    if assignment is None:
        return _reject(conn, batch, reason)

    # Lock every roll the chosen plan needs, in code order, then verify the
    # advisory-lock-protected plan still fits the physical ledger.
    needed_rolls = sorted({item["roll_code"] for item in assignment})
    rolls = {code: get_roll(conn, code, lock=True) for code in needed_rolls}
    usage = {}
    for item in assignment:
        usage[item["roll_code"]] = usage.get(item["roll_code"], 0) + item["allowance_mm"]
    for roll_code, needed in usage.items():
        if available_length(rolls[roll_code]) < needed:
            return _reject(conn, batch, "remaining roll length cannot cover the whole batch")

    sheet_ids = []
    for item, window in zip(assignment, windows):
        roll = rolls[item["roll_code"]]
        sheet_id = insert_draft(
            conn, window, roll, item["fit"], item["predicted_loss_mm"], item["metrics"],
        )
        conn.execute(
            "UPDATE film_rolls SET reserved_mm = reserved_mm + %s WHERE code = %s",
            (item["allowance_mm"], roll["code"]),
        )
        conn.execute(
            """UPDATE cut_sheets SET state = 'issued', issued_at = now(),
                  issued_order = nextval('cut_sheet_issue_order'), batch_id = %s
               WHERE id = %s""",
            (batch_id, sheet_id),
        )
        sheet_ids.append(str(sheet_id))

    total = sum(item["allowance_mm"] for item in assignment)
    conn.execute(
        """UPDATE allocation_batches SET status = 'signed', total_reserved_mm = %s, roll_count = %s,
              plan = %s, confirmed_at = now() WHERE id = %s RETURNING *""",
        (total, len(usage), Jsonb(_snapshot(assignment)), batch_id),
    )
    conn.execute(
        "INSERT INTO allocation_batch_confirmations (idempotency_key, batch_id, created_by) VALUES (%s,%s,%s)",
        (idempotency_key, batch_id, actor),
    )
    result = _serialize(conn, _get_batch(conn, batch_id))
    result["sheet_ids"] = sheet_ids
    return result


def _reject(conn, batch, reason):
    conn.execute(
        "UPDATE allocation_batches SET status = 'rejected', reject_reason = %s WHERE id = %s RETURNING *",
        (reason[:MAX_REJECT_REASON], batch["id"]),
    )
    return _serialize(conn, _get_batch(conn, batch["id"]))


def _get_batch(conn, batch_id):
    batch = conn.execute("SELECT * FROM allocation_batches WHERE id = %s", (batch_id,)).fetchone()
    if batch is None:
        raise DomainError(404, "allocation batch not found")
    return batch


def _serialize(conn, batch):
    data = dict(batch)
    data["plan"] = list(data["plan"] or [])
    data["windows"] = conn.execute(
        """SELECT position, window_code, window_revision FROM allocation_batch_windows
           WHERE batch_id = %s ORDER BY position""", (batch["id"],),
    ).fetchall()
    return data
