-- Collapse the app to one global dataset, retaining the forago-sk taxonomy.
-- Data belonging only to other variants is intentionally discarded.

CREATE TABLE IF NOT EXISTS user_roles (
    user_id UUID NOT NULL REFERENCES auth.users(id) ON DELETE CASCADE,
    role TEXT NOT NULL CHECK (role IN ('member', 'moderator', 'admin')),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (user_id, role)
);

INSERT INTO user_roles (user_id, role)
SELECT DISTINCT membership.user_id, membership.role
FROM user_variant_memberships membership
JOIN app_variants variant ON variant.id = membership.app_variant_id
WHERE variant.code = 'forago-sk'
  AND membership.is_active = TRUE
ON CONFLICT (user_id, role) DO NOTHING;

DO $$
DECLARE
    canonical_variant_id UUID;
BEGIN
    SELECT id INTO canonical_variant_id
    FROM app_variants
    WHERE code = 'forago-sk';

    IF canonical_variant_id IS NULL THEN
        RAISE EXCEPTION 'Required app variant forago-sk not found.';
    END IF;

    DELETE FROM find_comments
    WHERE app_variant_id <> canonical_variant_id;

    DELETE FROM finds
    WHERE app_variant_id <> canonical_variant_id;

    DELETE FROM message_conversations
    WHERE app_variant_id <> canonical_variant_id;

    DELETE FROM user_message_blocks
    WHERE app_variant_id <> canonical_variant_id;

    DELETE FROM category_items ci
    WHERE ci.app_variant_id <> canonical_variant_id
       OR EXISTS (
            SELECT 1
            FROM categories c
            WHERE c.id = ci.category_id
              AND c.app_variant_id <> canonical_variant_id
       );

    DELETE FROM categories
    WHERE app_variant_id <> canonical_variant_id;

    DELETE FROM find_groups g
    WHERE NOT EXISTS (
        SELECT 1 FROM finds f WHERE f.group_id = g.id
    );
END $$;

DROP INDEX IF EXISTS idx_categories_variant_parent_sort;
ALTER TABLE categories
    DROP CONSTRAINT IF EXISTS categories_app_variant_id_slug_key,
    DROP COLUMN IF EXISTS app_variant_id;
CREATE UNIQUE INDEX IF NOT EXISTS ux_categories_slug
    ON categories(slug);
CREATE INDEX IF NOT EXISTS idx_categories_parent_sort
    ON categories(parent_category_id, sort_order);

DROP INDEX IF EXISTS idx_category_items_variant_visibility_approval;
ALTER TABLE category_items
    DROP COLUMN IF EXISTS app_variant_id;
CREATE INDEX IF NOT EXISTS idx_category_items_visibility_approval
    ON category_items(visibility_state, approval_state);

DROP INDEX IF EXISTS idx_finds_variant_public_date;
DROP INDEX IF EXISTS idx_finds_variant_user_date;
DROP INDEX IF EXISTS idx_finds_variant_cluster_date;
DROP INDEX IF EXISTS idx_finds_variant_period_date;
DROP INDEX IF EXISTS idx_finds_variant_top_category_date;
DROP INDEX IF EXISTS idx_finds_variant_item_date;
ALTER TABLE finds
    DROP CONSTRAINT IF EXISTS fk_finds_app_variant,
    DROP COLUMN IF EXISTS app_variant_id;
CREATE INDEX IF NOT EXISTS idx_finds_public_date
    ON finds(allow_public, date DESC);
CREATE INDEX IF NOT EXISTS idx_finds_user_date
    ON finds(user_id, date DESC);
CREATE INDEX IF NOT EXISTS idx_finds_cluster_date
    ON finds(cluster_hash, date DESC);
CREATE INDEX IF NOT EXISTS idx_finds_period_date
    ON finds(period, date DESC);
CREATE INDEX IF NOT EXISTS idx_finds_top_category_date
    ON finds(top_category_slug, date DESC);
CREATE INDEX IF NOT EXISTS idx_finds_item_date
    ON finds(find_item_id, date DESC);

DROP INDEX IF EXISTS idx_find_comments_variant_find_created;
ALTER TABLE find_comments
    DROP CONSTRAINT IF EXISTS fk_find_comments_app_variant,
    DROP COLUMN IF EXISTS app_variant_id;
CREATE INDEX IF NOT EXISTS idx_find_comments_find_created
    ON find_comments(find_id, created_at);

DROP INDEX IF EXISTS ux_message_conversations_direct_pair;
DROP INDEX IF EXISTS ux_message_conversations_admin_pair;
DROP INDEX IF EXISTS idx_message_conversations_low_participant;
DROP INDEX IF EXISTS idx_message_conversations_high_participant;
ALTER TABLE message_conversations
    DROP COLUMN IF EXISTS app_variant_id;
CREATE UNIQUE INDEX IF NOT EXISTS ux_message_conversations_direct_pair
    ON message_conversations(participant_low_id, participant_high_id)
    WHERE conversation_type = 'direct';
CREATE UNIQUE INDEX IF NOT EXISTS ux_message_conversations_admin_pair
    ON message_conversations(
        participant_low_id,
        participant_high_id,
        admin_sender_id
    )
    WHERE conversation_type = 'admin';
CREATE INDEX IF NOT EXISTS idx_message_conversations_low_participant
    ON message_conversations(participant_low_id);
CREATE INDEX IF NOT EXISTS idx_message_conversations_high_participant
    ON message_conversations(participant_high_id);

DROP INDEX IF EXISTS idx_user_message_blocks_blocked;
ALTER TABLE user_message_blocks
    DROP CONSTRAINT IF EXISTS user_message_blocks_pkey,
    DROP COLUMN IF EXISTS app_variant_id,
    ADD PRIMARY KEY (blocker_user_id, blocked_user_id);
CREATE INDEX IF NOT EXISTS idx_user_message_blocks_blocked
    ON user_message_blocks(blocked_user_id);

DROP TABLE IF EXISTS user_variant_memberships;
DROP TABLE IF EXISTS app_variants;

ALTER TABLE user_roles ENABLE ROW LEVEL SECURITY;
