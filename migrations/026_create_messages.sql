CREATE TABLE IF NOT EXISTS message_conversations (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    app_variant_id UUID NOT NULL REFERENCES app_variants(id) ON DELETE CASCADE,
    participant_low_id UUID NOT NULL REFERENCES auth.users(id) ON DELETE CASCADE,
    participant_high_id UUID NOT NULL REFERENCES auth.users(id) ON DELETE CASCADE,
    conversation_type TEXT NOT NULL CHECK (conversation_type IN ('direct', 'admin')),
    admin_sender_id UUID REFERENCES auth.users(id) ON DELETE CASCADE,
    low_last_read_at TIMESTAMPTZ,
    high_last_read_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CHECK (participant_low_id < participant_high_id),
    CHECK (
        (conversation_type = 'direct' AND admin_sender_id IS NULL)
        OR
        (
            conversation_type = 'admin'
            AND admin_sender_id IS NOT NULL
            AND admin_sender_id IN (participant_low_id, participant_high_id)
        )
    )
);

CREATE UNIQUE INDEX IF NOT EXISTS ux_message_conversations_direct_pair
    ON message_conversations(app_variant_id, participant_low_id, participant_high_id)
    WHERE conversation_type = 'direct';

CREATE UNIQUE INDEX IF NOT EXISTS ux_message_conversations_admin_pair
    ON message_conversations(
        app_variant_id,
        participant_low_id,
        participant_high_id,
        admin_sender_id
    )
    WHERE conversation_type = 'admin';

CREATE INDEX IF NOT EXISTS idx_message_conversations_low_participant
    ON message_conversations(app_variant_id, participant_low_id);

CREATE INDEX IF NOT EXISTS idx_message_conversations_high_participant
    ON message_conversations(app_variant_id, participant_high_id);

CREATE TABLE IF NOT EXISTS messages (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    conversation_id UUID NOT NULL REFERENCES message_conversations(id) ON DELETE CASCADE,
    sender_id UUID NOT NULL REFERENCES auth.users(id) ON DELETE CASCADE,
    sender_role TEXT NOT NULL CHECK (sender_role IN ('user', 'admin')),
    body TEXT NOT NULL CHECK (char_length(body) BETWEEN 1 AND 2000 AND btrim(body) <> ''),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_messages_conversation_created
    ON messages(conversation_id, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_messages_sender_created
    ON messages(sender_id, created_at DESC);

CREATE TABLE IF NOT EXISTS user_message_blocks (
    app_variant_id UUID NOT NULL REFERENCES app_variants(id) ON DELETE CASCADE,
    blocker_user_id UUID NOT NULL REFERENCES auth.users(id) ON DELETE CASCADE,
    blocked_user_id UUID NOT NULL REFERENCES auth.users(id) ON DELETE CASCADE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (app_variant_id, blocker_user_id, blocked_user_id),
    CHECK (blocker_user_id <> blocked_user_id)
);

CREATE INDEX IF NOT EXISTS idx_user_message_blocks_blocked
    ON user_message_blocks(app_variant_id, blocked_user_id);

ALTER TABLE message_conversations ENABLE ROW LEVEL SECURITY;
ALTER TABLE messages ENABLE ROW LEVEL SECURITY;
ALTER TABLE user_message_blocks ENABLE ROW LEVEL SECURITY;
