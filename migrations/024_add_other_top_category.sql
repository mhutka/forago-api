-- Migration: Add "Other" as a top-level category for uncategorized finds.

WITH variants AS (
    SELECT id, code, default_language_code
    FROM app_variants
    WHERE code IN ('forago-sk', 'forago-cz')
),
inserted_categories AS (
    INSERT INTO categories (
        app_variant_id,
        parent_category_id,
        slug,
        icon_key,
        sort_order,
        is_active
    )
    SELECT v.id, NULL, 'other', 'other', 70, TRUE
    FROM variants v
    ON CONFLICT (app_variant_id, slug) DO UPDATE
    SET
        icon_key = EXCLUDED.icon_key,
        sort_order = EXCLUDED.sort_order,
        is_active = TRUE,
        updated_at = NOW()
    RETURNING id
)
INSERT INTO category_translations (
    category_id,
    language_code,
    label,
    description_text
)
SELECT c.id, l.language_code, l.label, NULL
FROM inserted_categories c
JOIN app_variants v ON v.id = (
    SELECT app_variant_id
    FROM categories
    WHERE id = c.id
)
CROSS JOIN (
    VALUES
        ('sk', 'Iné'),
        ('cs', 'Jiné'),
        ('en', 'Other'),
        ('de', 'Sonstiges'),
        ('pl', 'Inne'),
        ('hu', 'Egyéb')
) AS l(language_code, label)
ON CONFLICT (category_id, language_code) DO UPDATE
SET
    label = EXCLUDED.label,
    description_text = EXCLUDED.description_text;

WITH unknown_creator AS (
    SELECT id AS user_id
    FROM profiles
    ORDER BY created_at ASC
    LIMIT 1
),
target_categories AS (
    SELECT c.id AS category_id, c.app_variant_id
    FROM categories c
    WHERE c.parent_category_id IS NULL
      AND c.slug = 'other'
),
inserted_items AS (
    INSERT INTO category_items (
        app_variant_id,
        category_id,
        canonical_key,
        created_by_user_id,
        owner_type,
        visibility_state,
        approval_state,
        promoted_to_admin,
        image_url
    )
    SELECT
        tc.app_variant_id,
        tc.category_id,
        'unknown',
        uc.user_id,
        'admin',
        'visible',
        'approved',
        TRUE,
        NULL
    FROM target_categories tc
    CROSS JOIN unknown_creator uc
    WHERE uc.user_id IS NOT NULL
      AND NOT EXISTS (
          SELECT 1
          FROM category_items ci
          WHERE ci.category_id = tc.category_id
            AND ci.canonical_key = 'unknown'
      )
    RETURNING id
)
INSERT INTO category_item_translations (
    item_id,
    language_code,
    title,
    description_text
)
SELECT ii.id, l.language_code, l.title, 'Fallback item for the Other category.'
FROM inserted_items ii
CROSS JOIN (
    VALUES
        ('sk', 'Neznáme'),
        ('cs', 'Neznámé'),
        ('en', 'Unknown'),
        ('de', 'Unbekannt'),
        ('pl', 'Nieznane'),
        ('hu', 'Ismeretlen')
) AS l(language_code, title)
ON CONFLICT (item_id, language_code) DO UPDATE
SET
    title = EXCLUDED.title,
    description_text = EXCLUDED.description_text;
