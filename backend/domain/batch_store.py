from core.errors import DomainError


def get_batch(conn, batch_id):
    batch = conn.execute("SELECT * FROM allocation_batches WHERE id = %s", (batch_id,)).fetchone()
    if batch is None:
        raise DomainError(404, "allocation batch not found")
    data = dict(batch)
    data["plan"] = list(data["plan"] or [])
    data["windows"] = conn.execute(
        """SELECT position, window_code, window_revision FROM allocation_batch_windows
           WHERE batch_id = %s ORDER BY position""", (batch_id,),
    ).fetchall()
    return data
