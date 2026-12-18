CREATE TABLE IF NOT EXISTS find_shares (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    owner_user_id UUID NOT NULL,
    find_id UUID REFERENCES finds(id) ON DELETE CASCADE,
    group_id UUID REFERENCES find_groups(id) ON DELETE CASCADE,
    token_hash TEXT NOT NULL UNIQUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CHECK ((find_id IS NOT NULL) <> (group_id IS NOT NULL))
);

CREATE INDEX IF NOT EXISTS idx_find_shares_find ON find_shares(find_id);
CREATE INDEX IF NOT EXISTS idx_find_shares_group ON find_shares(group_id);

ALTER TABLE find_shares ENABLE ROW LEVEL SECURITY;
