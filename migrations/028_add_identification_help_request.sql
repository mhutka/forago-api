ALTER TABLE finds
    ADD COLUMN IF NOT EXISTS identification_help_requested BOOLEAN NOT NULL DEFAULT FALSE;

CREATE INDEX IF NOT EXISTS idx_finds_identification_help_date
    ON finds (date DESC)
    WHERE identification_help_requested = TRUE;
