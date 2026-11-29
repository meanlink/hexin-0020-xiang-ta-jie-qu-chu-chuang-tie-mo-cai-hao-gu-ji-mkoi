CREATE TABLE IF NOT EXISTS allocation_batches (
    id uuid PRIMARY KEY,
    code text NOT NULL UNIQUE,
    idempotency_key text NOT NULL UNIQUE,
    status text NOT NULL DEFAULT 'planned'
        CHECK (status IN ('planned', 'signed', 'rejected')),
    window_codes text[] NOT NULL,
    window_revisions integer[] NOT NULL,
    total_reserved_mm integer NOT NULL DEFAULT 0 CHECK (total_reserved_mm >= 0),
    roll_count integer NOT NULL DEFAULT 0 CHECK (roll_count >= 0),
    plan jsonb NOT NULL DEFAULT '[]'::jsonb,
    reject_reason text,
    created_by text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    confirmed_at timestamptz
);
CREATE TABLE IF NOT EXISTS allocation_batch_windows (
    batch_id uuid NOT NULL REFERENCES allocation_batches(id) ON DELETE CASCADE,
    position integer NOT NULL CHECK (position >= 0),
    window_code text NOT NULL,
    window_revision integer NOT NULL,
    PRIMARY KEY (batch_id, position)
);
CREATE INDEX IF NOT EXISTS allocation_batch_windows_code ON allocation_batch_windows (window_code);

CREATE TABLE IF NOT EXISTS allocation_batch_confirmations (
    idempotency_key text PRIMARY KEY,
    batch_id uuid NOT NULL REFERENCES allocation_batches(id),
    created_by text NOT NULL,
    confirmed_at timestamptz NOT NULL DEFAULT now()
);

ALTER TABLE cut_sheets ADD COLUMN IF NOT EXISTS batch_id uuid REFERENCES allocation_batches(id);
CREATE INDEX IF NOT EXISTS cut_sheets_batch ON cut_sheets (batch_id) WHERE batch_id IS NOT NULL;
