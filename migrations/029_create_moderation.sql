CREATE TABLE IF NOT EXISTS moderation_reports (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    reporter_id UUID NOT NULL,
    find_id UUID NOT NULL REFERENCES finds(id) ON DELETE CASCADE,
    comment_id UUID REFERENCES find_comments(id) ON DELETE CASCADE,
    reason TEXT NOT NULL CHECK (length(reason) BETWEEN 1 AND 1000),
    status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'resolved')),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    resolved_at TIMESTAMPTZ,
    resolved_by UUID
);

CREATE INDEX IF NOT EXISTS idx_moderation_reports_status_created
    ON moderation_reports(status, created_at DESC);

CREATE UNIQUE INDEX IF NOT EXISTS ux_open_find_report_per_user
    ON moderation_reports(reporter_id, find_id)
    WHERE comment_id IS NULL AND status = 'open';

CREATE UNIQUE INDEX IF NOT EXISTS ux_open_comment_report_per_user
    ON moderation_reports(reporter_id, comment_id)
    WHERE comment_id IS NOT NULL AND status = 'open';

CREATE TABLE IF NOT EXISTS moderation_hidden_content (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    find_id UUID REFERENCES finds(id) ON DELETE CASCADE,
    comment_id UUID REFERENCES find_comments(id) ON DELETE CASCADE,
    hidden_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    restored_at TIMESTAMPTZ,
    CHECK ((find_id IS NULL) <> (comment_id IS NULL))
);

CREATE UNIQUE INDEX IF NOT EXISTS ux_moderation_hidden_find
    ON moderation_hidden_content(find_id)
    WHERE find_id IS NOT NULL AND restored_at IS NULL;

CREATE UNIQUE INDEX IF NOT EXISTS ux_moderation_hidden_comment
    ON moderation_hidden_content(comment_id)
    WHERE comment_id IS NOT NULL AND restored_at IS NULL;

CREATE TABLE IF NOT EXISTS moderation_audit (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    admin_id UUID NOT NULL,
    action TEXT NOT NULL CHECK (action IN ('hide', 'restore', 'resolve_report')),
    find_id UUID,
    comment_id UUID,
    report_id UUID,
    reason TEXT NOT NULL CHECK (length(reason) BETWEEN 1 AND 1000),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_moderation_audit_created
    ON moderation_audit(created_at DESC);
