"""Database query helpers for ForaGo Backend."""

from typing import Any, Dict, List, Optional, Tuple
from datetime import datetime, timezone
import re
import unicodedata
import uuid
from database import get_db_connection, release_db_connection

_ACCENTED_CHARS = "áäčďéěíĺľňóôöŕřšťúůüýž"
_PLAIN_CHARS = "aacdeeillnooorrstuuuyz"


def strip_diacritics(value: str) -> str:
    """Lowercase text and remove diacritics (e.g. 'Jaseň' -> 'jasen')."""
    decomposed = unicodedata.normalize("NFKD", value.lower())
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch))


def sql_fold(expr: str) -> str:
    """SQL expression that lowercases and strips diacritics, matching strip_diacritics()."""
    return f"translate(LOWER({expr}), '{_ACCENTED_CHARS}', '{_PLAIN_CHARS}')"


def _period_for_date(value: datetime) -> str:
    """Return the persisted half-month period code for a find date."""
    month_codes = (
        "JAN", "FEB", "MAR", "APR", "MAY", "JUN",
        "JUL", "AUG", "SEP", "OCT", "NOV", "DEC",
    )
    return f"{month_codes[value.month - 1]}_{1 if value.day <= 15 else 2}"


MAX_FIND_GROUP_SIZE = 200
MAX_FIND_IMAGES = 3
MAX_MESSAGE_LENGTH = 2000
MAX_MESSAGES_PER_MINUTE = 20


class FindImageLimitError(Exception):
    """Raised when an image attachment would exceed the per-find limit."""


class MessageError(Exception):
    """Raised when a messaging operation violates an access or rate limit."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


_GROUP_COLUMNS = "group_id, group_seq, captured_at"
# Public queries intentionally never select the exact coordinates.
_PUBLIC_FIND_COLUMNS = (
    "id, user_id, date, title, description, cluster_hash, period, "
    f"find_item_id, identification_help_requested, created_at, {_GROUP_COLUMNS}"
)
_PRIVATE_FIND_COLUMNS = (
    "id, user_id, date, title, description, cluster_hash, latitude, longitude, "
    f"period, find_item_id, identification_help_requested, created_at, {_GROUP_COLUMNS}"
)


class FindGroupError(Exception):
    """Raised when a find-group operation violates a group rule.

    code is one of: group_not_found, group_full, group_seq_conflict, find_id_conflict.
    """

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _unique_violation_error(exc: Exception) -> Optional[FindGroupError]:
    """Map an asyncpg unique violation on finds to a FindGroupError."""
    if getattr(exc, "sqlstate", None) != "23505":
        return None
    constraint = getattr(exc, "constraint_name", None) or ""
    if "group_seq" in constraint:
        return FindGroupError("group_seq_conflict")
    return FindGroupError("find_id_conflict")

# These models are imported from main.py to avoid circular imports
# We'll use them in responses


async def _fetch_images_and_comments(conn: Any, find_uuids: List[Any]) -> Tuple[Dict[str, list], Dict[str, list]]:
    """Batch-fetch images and comments for a list of find UUID objects."""
    if not find_uuids:
        return {}, {}

    img_rows = await conn.fetch(
        "SELECT id, find_id, thumbnail_url, full_url, storage_ref "
        "FROM find_images WHERE find_id = ANY($1::uuid[]) AND deleted = FALSE",
        find_uuids,
    )
    cmt_rows = await conn.fetch(
        "SELECT id, find_id, user_id, text, created_at, is_misidentification_report "
        "FROM find_comments WHERE find_id = ANY($1::uuid[]) AND deleted = FALSE "
        "ORDER BY created_at ASC",
        find_uuids,
    )
    comment_user_ids = [row["user_id"] for row in cmt_rows]
    comment_nicknames = await _fetch_display_nicknames(conn, comment_user_ids)

    images_by_id: Dict[str, list] = {}
    for r in img_rows:
        fid = str(r["find_id"])
        images_by_id.setdefault(fid, []).append({
            "id": str(r["id"]),
            "thumbnailUrl": r["thumbnail_url"],
            "fullUrl": r["full_url"],
            "storageRef": r["storage_ref"],
        })

    comments_by_id: Dict[str, list] = {}
    for r in cmt_rows:
        fid = str(r["find_id"])
        comments_by_id.setdefault(fid, []).append({
            "id": str(r["id"]),
            "userId": str(r["user_id"]),
            "displayNickname": comment_nicknames.get(str(r["user_id"])),
            "text": r["text"],
            "createdAt": r["created_at"],
            "isMisidentificationReport": r["is_misidentification_report"],
        })

    return images_by_id, comments_by_id


async def _fetch_like_data(
    conn: Any,
    find_uuids: List[Any],
    current_user_id: Optional[str] = None,
) -> Dict[str, Dict[str, Any]]:
    """Batch-fetch like counts and whether the current user liked each find."""
    if not find_uuids:
        return {}

    rows = await conn.fetch(
        """
        SELECT find_id, COUNT(*) AS like_count,
               COALESCE(BOOL_OR(user_id = $2::uuid), FALSE) AS liked_by_me
        FROM find_likes
        WHERE find_id = ANY($1::uuid[])
        GROUP BY find_id
        """,
        find_uuids,
        current_user_id,
    )
    return {
        str(row["find_id"]): {
            "likeCount": row["like_count"],
            "likedByMe": row["liked_by_me"],
        }
        for row in rows
    }


async def _fetch_find_tag_item_ids(conn: Any, find_uuids: List[Any]) -> Dict[str, List[str]]:
    """Batch-fetch category item tag ids for a list of finds."""
    if not find_uuids:
        return {}

    rows = await conn.fetch(
        "SELECT find_id, category_item_id "
        "FROM find_tag_items "
        "WHERE find_id = ANY($1::uuid[]) "
        "ORDER BY created_at ASC, category_item_id ASC",
        find_uuids,
    )

    tag_item_ids_by_find_id: Dict[str, List[str]] = {}
    for row in rows:
        fid = str(row["find_id"])
        tag_item_ids_by_find_id.setdefault(fid, []).append(str(row["category_item_id"]))

    return tag_item_ids_by_find_id


async def _fetch_item_titles(
    conn: Any,
    item_ids: List[str],
    language_code: str = "sk",
) -> Dict[str, str]:
    """Batch-fetch category item titles for a list of item ids (single language)."""
    unique_ids = [i for i in dict.fromkeys(item_ids) if i]
    if not unique_ids:
        return {}

    rows = await conn.fetch(
        """
        SELECT ci.id, COALESCE(cit.title, cit_fallback.title) AS title
        FROM category_items ci
        LEFT JOIN category_item_translations cit
          ON cit.item_id = ci.id AND cit.language_code = $2
        LEFT JOIN category_item_translations cit_fallback
          ON cit_fallback.item_id = ci.id AND cit_fallback.language_code = 'sk'
        WHERE ci.id = ANY($1::uuid[])
        """,
        unique_ids,
        language_code,
    )

    return {str(row["id"]): row["title"] for row in rows if row["title"] is not None}


async def _fetch_record_item_titles(
    conn: Any,
    row: Any,
    find_id: str,
    tag_item_ids_by_find_id: Dict[str, List[str]],
) -> Dict[str, str]:
    """Fetch display titles for one find's primary item and tag items."""
    find_item_id = row.get("find_item_id")
    item_ids = [str(find_item_id)] if find_item_id is not None else []
    item_ids.extend(tag_item_ids_by_find_id.get(find_id, []))
    return await _fetch_item_titles(conn, item_ids)


async def _replace_find_tag_items(conn: Any, find_id: Any, tag_item_ids: List[str]) -> None:
    """Replace item-tag rows for one find."""
    await conn.execute("DELETE FROM find_tag_items WHERE find_id = $1::uuid", find_id)

    if not tag_item_ids:
        return

    await conn.executemany(
        """
        INSERT INTO find_tag_items (find_id, category_item_id)
        VALUES ($1::uuid, $2::uuid)
        ON CONFLICT (find_id, category_item_id) DO NOTHING
        """,
        [(find_id, tag_item_id) for tag_item_id in tag_item_ids],
    )


async def _fetch_find_category_slugs(conn: Any, find_uuids: List[Any]) -> Dict[str, List[str]]:
    """Batch-fetch top-level category slugs for a list of finds."""
    if not find_uuids:
        return {}

    rows = await conn.fetch(
        "SELECT fc.find_id, c.slug "
        "FROM find_categories fc "
        "JOIN categories c ON c.id = fc.category_id "
        "WHERE fc.find_id = ANY($1::uuid[]) "
        "ORDER BY c.sort_order ASC, c.slug ASC",
        find_uuids,
    )

    category_slugs_by_find_id: Dict[str, List[str]] = {}
    for row in rows:
        fid = str(row["find_id"])
        category_slugs_by_find_id.setdefault(fid, []).append(row["slug"])

    return category_slugs_by_find_id


async def _replace_find_categories(conn: Any, find_id: Any, category_ids: List[str]) -> None:
    """Replace category membership rows for one find."""
    await conn.execute("DELETE FROM find_categories WHERE find_id = $1::uuid", find_id)

    if not category_ids:
        return

    await conn.executemany(
        """
        INSERT INTO find_categories (find_id, category_id)
        VALUES ($1::uuid, $2::uuid)
        ON CONFLICT (find_id, category_id) DO NOTHING
        """,
        [(find_id, category_id) for category_id in category_ids],
    )


async def resolve_category_ids(
    category_slugs: List[str],
) -> List[str]:
    """Resolve active top-level category slugs."""
    if not category_slugs:
        return []

    conn = await get_db_connection()
    try:
        rows = await conn.fetch(
            """
            SELECT id, slug
            FROM categories
            WHERE parent_category_id IS NULL
              AND is_active = TRUE
              AND slug = ANY($1::text[])
            """,
            category_slugs,
        )
        ids_by_slug = {row["slug"]: str(row["id"]) for row in rows}
        return [ids_by_slug[slug] for slug in category_slugs if slug in ids_by_slug]
    finally:
        await release_db_connection(conn)


async def _fetch_display_nicknames(conn: Any, user_ids: List[Any]) -> Dict[str, str]:
    """Fetch display nicknames for a set of user UUIDs."""
    if not user_ids:
        return {}

    rows = await conn.fetch(
        "SELECT id, display_nickname FROM profiles WHERE id = ANY($1::uuid[])",
        user_ids,
    )
    return {str(row["id"]): row["display_nickname"] for row in rows}


async def _fetch_group_counts(conn: Any, rows: List[Any]) -> Dict[str, int]:
    """Batch-fetch member counts for the groups referenced by the given rows."""
    group_ids = list({row["group_id"] for row in rows if row.get("group_id") is not None})
    if not group_ids:
        return {}

    count_rows = await conn.fetch(
        "SELECT group_id, COUNT(*) AS member_count FROM finds "
        "WHERE group_id = ANY($1::uuid[]) AND deleted = FALSE GROUP BY group_id",
        group_ids,
    )
    return {str(r["group_id"]): r["member_count"] for r in count_rows}


async def _fetch_group_identification_help(
    conn: Any, rows: List[Any]
) -> Dict[str, bool]:
    group_ids = list(
        {row["group_id"] for row in rows if row.get("group_id") is not None}
    )
    if not group_ids:
        return {}

    help_rows = await conn.fetch(
        "SELECT group_id, BOOL_OR(identification_help_requested) AS has_request "
        "FROM finds WHERE group_id = ANY($1::uuid[]) AND deleted = FALSE "
        "GROUP BY group_id",
        group_ids,
    )
    return {str(row["group_id"]): row["has_request"] for row in help_rows}


async def _collapse_groups_to_main(
    conn: Any,
    rows: List[Any],
    columns: str,
    access_clause: str,
    access_params: Tuple[Any, ...] = (),
) -> List[Any]:
    """Replace grouped rows by the main find (lowest group_seq) of their group.

    Filters are evaluated on every find, so a group is returned when any of its
    members matches. access_clause/access_params repeat the visibility rule
    (public flag or owner) for the main find; its parameters start at $2.
    """
    group_ids = list({row["group_id"] for row in rows if row.get("group_id") is not None})
    if not group_ids:
        return list(rows)

    mains = await conn.fetch(
        f"SELECT {columns} FROM finds f "
        "WHERE f.group_id = ANY($1::uuid[]) AND f.deleted = FALSE "
        "AND f.group_seq = (SELECT MIN(g.group_seq) FROM finds g "
        "WHERE g.group_id = f.group_id AND g.deleted = FALSE) "
        f"AND {access_clause}",
        group_ids,
        *access_params,
    )
    collapsed = {row["id"]: row for row in rows if row.get("group_id") is None}
    for main_row in mains:
        collapsed[main_row["id"]] = main_row
    return sorted(collapsed.values(), key=lambda row: row["date"], reverse=True)


def _apply_find_filters(
    query: str,
    params: List[Any],
    cluster: Optional[str],
    category: Optional[str],
    from_date: Optional[datetime],
    to_date: Optional[datetime],
    period: Optional[str],
    periods: Optional[List[str]],
    top_category_slug: Optional[str],
    item_id: Optional[str],
    tag_item_ids: Optional[List[str]] = None,
    search_query: Optional[str] = None,
    identification_help_requested: bool = False,
) -> Tuple[str, List[Any]]:
    """Apply common filters used by public/private find queries."""
    if cluster:
        query += f" AND cluster_hash = ${len(params) + 1}"
        params.append(cluster)

    if from_date:
        query += f" AND date >= ${len(params) + 1}"
        params.append(from_date)

    if to_date:
        query += f" AND date <= ${len(params) + 1}"
        params.append(to_date)

    if identification_help_requested:
        query += " AND identification_help_requested = TRUE"

    if category:
        segments = [seg for seg in category.split("/") if seg]
        if segments:
            idx = len(params) + 1
            query += (
                f" AND EXISTS (SELECT 1 FROM find_categories fc "
                f"JOIN categories c ON c.id = fc.category_id "
                f"WHERE fc.find_id = finds.id AND c.slug = ${idx})"
            )
            params.append(segments[0])

    effective_periods = list(dict.fromkeys(
        ([period] if period else []) + list(periods or [])
    ))
    if effective_periods:
        query += f" AND period = ANY(${len(params) + 1}::varchar[])"
        params.append(effective_periods)

    if top_category_slug:
        idx = len(params) + 1
        query += (
            f" AND EXISTS (SELECT 1 FROM find_categories fc "
            f"JOIN categories c ON c.id = fc.category_id "
            f"WHERE fc.find_id = finds.id AND c.slug = ${idx})"
        )
        params.append(top_category_slug)

    if item_id:
        query += (
            f" AND (find_item_id = ${len(params) + 1}::uuid "
            f"OR EXISTS (SELECT 1 FROM find_tag_items fti "
            f"WHERE fti.find_id = finds.id AND fti.category_item_id = ${len(params) + 1}::uuid))"
        )
        params.append(item_id)

    if tag_item_ids:
        query += (
            f" AND (find_item_id = ANY(${len(params) + 1}::uuid[]) "
            f"OR EXISTS (SELECT 1 FROM find_tag_items fti "
            f"WHERE fti.find_id = finds.id AND fti.category_item_id = ANY(${len(params) + 1}::uuid[])))"
        )
        params.append(tag_item_ids)

    if search_query:
        idx = len(params) + 1
        like = f"LIKE '%' || ${idx + 1} || '%'"
        find_text = sql_fold("COALESCE(finds.title, '') || ' ' || COALESCE(finds.description, '')")
        item_text = sql_fold("COALESCE(cit.title, '') || ' ' || COALESCE(cit.description_text, '')")
        cat_label = sql_fold("ct.label")
        cat_desc = sql_fold("COALESCE(ct.description_text, '')")
        nickname = sql_fold("p.display_nickname")
        query += (
            " AND ("
            f"to_tsvector('simple', COALESCE(finds.title, '') || ' ' || COALESCE(finds.description, '')) "
            f"@@ websearch_to_tsquery('simple', ${idx}) "
            f"OR {find_text} {like} "
            f"OR EXISTS (SELECT 1 FROM find_tag_items fti "
            f"JOIN category_item_translations cit ON cit.item_id = fti.category_item_id "
            f"WHERE fti.find_id = finds.id AND ("
            f"cit.search_tsv @@ websearch_to_tsquery('simple', ${idx}) "
            f"OR {item_text} {like}) ) "
            f"OR EXISTS (SELECT 1 FROM find_categories fc "
            f"JOIN category_translations ct ON ct.category_id = fc.category_id "
            f"WHERE fc.find_id = finds.id AND ("
            f"{cat_label} {like} "
            f"OR {cat_desc} {like})) "
            f"OR EXISTS (SELECT 1 FROM profiles p "
            f"WHERE p.id = finds.user_id AND {nickname} {like})"
            ")"
        )
        params.append(search_query)
        params.append(strip_diacritics(search_query))

    return query, params


def _build_find_record(
    row: Any,
    fid: str,
    nicknames_by_user_id: Dict[str, str],
    images_by_id: Dict[str, list],
    comments_by_id: Dict[str, list],
    tag_item_ids_by_find_id: Dict[str, List[str]],
    category_slugs_by_find_id: Dict[str, List[str]],
    item_titles_by_id: Dict[str, str],
    include_location: bool,
    like_data_by_find_id: Optional[Dict[str, Dict[str, Any]]] = None,
    group_counts_by_group_id: Optional[Dict[str, int]] = None,
    group_identification_help_by_group_id: Optional[Dict[str, bool]] = None,
) -> Dict[str, Any]:
    """Build API record payload from a DB row."""
    category_slugs = category_slugs_by_find_id.get(fid, [])
    item_id = str(row["find_item_id"]) if row.get("find_item_id") is not None else None
    tag_item_ids = tag_item_ids_by_find_id.get(fid, [])
    group_id = str(row["group_id"]) if row.get("group_id") is not None else None
    payload: Dict[str, Any] = {
        "id": fid,
        "groupId": group_id,
        "groupSeq": row.get("group_seq") if group_id else None,
        "groupCount": (group_counts_by_group_id or {}).get(group_id, 1) if group_id else 1,
        "userId": str(row["user_id"]),
        "displayNickname": nicknames_by_user_id.get(str(row["user_id"])),
        "date": row["date"],
        "title": row.get("title") if hasattr(row, "get") else row["title"],
        "description": row["description"],
        "clusterHash": row["cluster_hash"],
        "categoryPaths": [[slug] for slug in category_slugs],
        "period": row["period"],
        "identificationHelpRequested": row.get(
            "identification_help_requested", False
        ),
        "groupHasIdentificationHelpRequested": (
            (group_identification_help_by_group_id or {}).get(group_id, False)
            if group_id
            else False
        ),
        "topCategorySlug": category_slugs[0] if len(category_slugs) == 1 else None,
        "itemId": item_id,
        "tagItemIds": tag_item_ids,
        "itemLabel": item_titles_by_id.get(item_id) if item_id else None,
        "itemLabels": [
            item_titles_by_id[tid] for tid in tag_item_ids if tid in item_titles_by_id
        ],
        "images": images_by_id.get(fid, []),
        "comments": comments_by_id.get(fid, []),
        "likeCount": (like_data_by_find_id or {}).get(fid, {}).get("likeCount", 0),
        "likedByMe": (like_data_by_find_id or {}).get(fid, {}).get("likedByMe", False),
        "misidentificationCount": sum(
            1
            for comment in comments_by_id.get(fid, [])
            if comment.get("isMisidentificationReport", False)
        ),
    }

    if include_location:
        payload["location"] = {
            "latitude": row["latitude"],
            "longitude": row["longitude"],
        }
        payload["capturedAt"] = row.get("captured_at")

    return payload


async def query_public_finds(
    cluster: Optional[str] = None,
    category: Optional[str] = None,
    from_date: Optional[datetime] = None,
    to_date: Optional[datetime] = None,
    period: Optional[str] = None,
    periods: Optional[List[str]] = None,
    top_category_slug: Optional[str] = None,
    item_id: Optional[str] = None,
    tag_item_ids: Optional[List[str]] = None,
    search_query: Optional[str] = None,
    current_user_id: Optional[str] = None,
    find_id: Optional[str] = None,
    identification_help_requested: bool = False,
) -> List[dict]:
    """Query public finds with shared filters."""
    conn = await get_db_connection()
    try:
        query = f"""
            SELECT {_PUBLIC_FIND_COLUMNS}
            FROM finds
            WHERE allow_public = TRUE AND deleted = FALSE
        """
        params: List[Any] = []
        if find_id is not None:
            query += " AND id = $1::uuid"
            params.append(find_id)
        query, params = _apply_find_filters(
            query=query,
            params=params,
            cluster=cluster,
            category=category,
            from_date=from_date,
            to_date=to_date,
            period=period,
            periods=periods,
            top_category_slug=top_category_slug,
            item_id=item_id,
            tag_item_ids=tag_item_ids,
            search_query=search_query,
            identification_help_requested=identification_help_requested,
        )

        query += " ORDER BY date DESC"

        rows = await conn.fetch(query, *params)
        if find_id is None:
            rows = await _collapse_groups_to_main(
                conn, rows, _PUBLIC_FIND_COLUMNS, "f.allow_public = TRUE"
            )

        find_uuids = [row["id"] for row in rows]
        owner_ids = [row["user_id"] for row in rows]
        group_counts = await _fetch_group_counts(conn, rows)
        group_identification_help = (
            await _fetch_group_identification_help(conn, rows)
            if find_id is None
            else {}
        )
        images_by_id, comments_by_id = await _fetch_images_and_comments(conn, find_uuids)
        like_data_by_find_id = await _fetch_like_data(conn, find_uuids, current_user_id)
        tag_item_ids_by_find_id = await _fetch_find_tag_item_ids(conn, find_uuids)
        category_slugs_by_find_id = await _fetch_find_category_slugs(conn, find_uuids)
        nicknames_by_user_id = await _fetch_display_nicknames(conn, owner_ids)
        all_item_ids = [str(row["find_item_id"]) for row in rows if row.get("find_item_id") is not None]
        for ids in tag_item_ids_by_find_id.values():
            all_item_ids.extend(ids)
        item_titles_by_id = await _fetch_item_titles(conn, all_item_ids)

        results = []
        for row in rows:
            fid = str(row["id"])
            results.append(
                _build_find_record(
                    row=row,
                    fid=fid,
                    nicknames_by_user_id=nicknames_by_user_id,
                    images_by_id=images_by_id,
                    comments_by_id=comments_by_id,
                    tag_item_ids_by_find_id=tag_item_ids_by_find_id,
                    category_slugs_by_find_id=category_slugs_by_find_id,
                    item_titles_by_id=item_titles_by_id,
                    include_location=False,
                    like_data_by_find_id=like_data_by_find_id,
                    group_counts_by_group_id=group_counts,
                    group_identification_help_by_group_id=group_identification_help,
                )
            )

        return results
    finally:
        await release_db_connection(conn)


async def query_private_finds(
    user_id: str,
    cluster: Optional[str] = None,
    category: Optional[str] = None,
    from_date: Optional[datetime] = None,
    to_date: Optional[datetime] = None,
    period: Optional[str] = None,
    periods: Optional[List[str]] = None,
    top_category_slug: Optional[str] = None,
    item_id: Optional[str] = None,
    tag_item_ids: Optional[List[str]] = None,
    search_query: Optional[str] = None,
    identification_help_requested: bool = False,
) -> List[dict]:
    """Query private finds for a specific user with shared filters."""
    conn = await get_db_connection()
    try:
        query = f"""
            SELECT {_PRIVATE_FIND_COLUMNS}
            FROM finds
            WHERE user_id = $1 AND deleted = FALSE
        """
        params: List[Any] = [user_id]
        query, params = _apply_find_filters(
            query=query,
            params=params,
            cluster=cluster,
            category=category,
            from_date=from_date,
            to_date=to_date,
            period=period,
            periods=periods,
            top_category_slug=top_category_slug,
            item_id=item_id,
            tag_item_ids=tag_item_ids,
            search_query=search_query,
            identification_help_requested=identification_help_requested,
        )

        query += " ORDER BY date DESC"

        rows = await conn.fetch(query, *params)
        rows = await _collapse_groups_to_main(
            conn, rows, _PRIVATE_FIND_COLUMNS, "f.user_id = $2::uuid", (user_id,)
        )

        find_uuids = [row["id"] for row in rows]
        owner_ids = [row["user_id"] for row in rows]
        group_counts = await _fetch_group_counts(conn, rows)
        group_identification_help = await _fetch_group_identification_help(
            conn, rows
        )
        images_by_id, comments_by_id = await _fetch_images_and_comments(conn, find_uuids)
        like_data_by_find_id = await _fetch_like_data(conn, find_uuids, user_id)
        tag_item_ids_by_find_id = await _fetch_find_tag_item_ids(conn, find_uuids)
        category_slugs_by_find_id = await _fetch_find_category_slugs(conn, find_uuids)
        nicknames_by_user_id = await _fetch_display_nicknames(conn, owner_ids)
        all_item_ids = [str(row["find_item_id"]) for row in rows if row.get("find_item_id") is not None]
        for ids in tag_item_ids_by_find_id.values():
            all_item_ids.extend(ids)
        item_titles_by_id = await _fetch_item_titles(conn, all_item_ids)

        results = []
        for row in rows:
            fid = str(row["id"])
            results.append(
                _build_find_record(
                    row=row,
                    fid=fid,
                    nicknames_by_user_id=nicknames_by_user_id,
                    images_by_id=images_by_id,
                    comments_by_id=comments_by_id,
                    tag_item_ids_by_find_id=tag_item_ids_by_find_id,
                    category_slugs_by_find_id=category_slugs_by_find_id,
                    item_titles_by_id=item_titles_by_id,
                    include_location=True,
                    like_data_by_find_id=like_data_by_find_id,
                    group_counts_by_group_id=group_counts,
                    group_identification_help_by_group_id=group_identification_help,
                )
            )

        return results
    finally:
        await release_db_connection(conn)


async def query_finds_nearby(
    cluster: str,
    category: Optional[str] = None,
    from_date: Optional[datetime] = None,
    to_date: Optional[datetime] = None,
    period: Optional[str] = None,
    periods: Optional[List[str]] = None,
    top_category_slug: Optional[str] = None,
    item_id: Optional[str] = None,
    tag_item_ids: Optional[List[str]] = None,
    search_query: Optional[str] = None,
    current_user_id: Optional[str] = None,
    identification_help_requested: bool = False,
) -> List[dict]:
    """
    Query finds in a specific cluster (public view, no exact location)
    """
    return await query_public_finds(
        cluster=cluster,
        category=category,
        from_date=from_date,
        to_date=to_date,
        period=period,
        periods=periods,
        top_category_slug=top_category_slug,
        item_id=item_id,
        tag_item_ids=tag_item_ids,
        search_query=search_query,
        current_user_id=current_user_id,
        identification_help_requested=identification_help_requested,
    )


async def insert_find(
    user_id: str,
    date: datetime,
    title: Optional[str],
    description: str,
    cluster_hash: str,
    latitude: float,
    longitude: float,
    category_ids: Optional[List[str]] = None,
    period: Optional[str] = None,
    find_item_id: Optional[str] = None,
    tag_item_ids: Optional[List[str]] = None,
    find_id: Optional[str] = None,
    group_id: Optional[str] = None,
    start_group: bool = False,
    group_seq: Optional[int] = None,
    captured_at: Optional[datetime] = None,
    group_anchor_id: Optional[str] = None,
    identification_help_requested: bool = False,
) -> dict:
    """Insert a new find record into database and return API payload.

    With group_id/start_group the find joins a group of the same user. A member
    inherits title, date, period and categories from the main find (the one
    with the lowest group_seq); the first find of a group is the main find.
    """
    derived_period = _period_for_date(date)
    in_group = group_id is not None or start_group or group_anchor_id is not None
    if in_group and captured_at is None:
        captured_at = datetime.now(timezone.utc)
    conn = await get_db_connection()
    try:
        insert_sql = f"""
            INSERT INTO finds (
                id, user_id, date, title, description, cluster_hash,
                latitude, longitude, period, find_item_id, group_id, group_seq, captured_at,
                allow_public, identification_help_requested
            )
            VALUES (
                COALESCE($10::uuid, gen_random_uuid()), $1, $2, $3, $4, $5,
                $6, $7, $8, $9::uuid, $11::uuid, $12, $13, $14, $15
            )
            RETURNING {_PRIVATE_FIND_COLUMNS}
        """

        if not in_group:
            try:
                row = await conn.fetchrow(
                    insert_sql,
                    user_id,
                    date,
                    title,
                    description,
                    cluster_hash,
                    latitude,
                    longitude,
                    derived_period,
                    find_item_id,
                    find_id,
                    None,
                    None,
                    captured_at,
                    True,
                    identification_help_requested,
                )
            except Exception as exc:
                mapped = _unique_violation_error(exc)
                if mapped is not None:
                    raise mapped from exc
                raise
        else:
            try:
                async with conn.transaction():
                    if group_anchor_id is not None:
                        anchor = await conn.fetchrow(
                            "SELECT group_id FROM finds "
                            "WHERE id = $1::uuid AND user_id = $2::uuid "
                            "AND deleted = FALSE FOR UPDATE",
                            group_anchor_id,
                            user_id,
                        )
                        if anchor is None:
                            raise FindGroupError("group_not_found")
                        group_id = anchor["group_id"]
                        if group_id is None:
                            group_id = str(uuid.uuid4())
                            await conn.execute(
                                "INSERT INTO find_groups (id, user_id) VALUES ($1::uuid, $2::uuid)",
                                group_id,
                                user_id,
                            )
                            await conn.execute(
                                "UPDATE finds SET group_id = $1::uuid, group_seq = 1, updated_at = now() "
                                "WHERE id = $2::uuid AND user_id = $3::uuid AND deleted = FALSE",
                                group_id,
                                group_anchor_id,
                                user_id,
                            )
                    if start_group:
                        group_id = group_id or str(uuid.uuid4())
                        await conn.execute(
                            "INSERT INTO find_groups (id, user_id) VALUES ($1::uuid, $2::uuid) "
                            "ON CONFLICT (id) DO NOTHING",
                            group_id,
                            user_id,
                        )
                    group = await conn.fetchrow(
                        "SELECT id, user_id FROM find_groups WHERE id = $1::uuid FOR UPDATE",
                        group_id,
                    )
                    if group is None or str(group["user_id"]) != str(user_id):
                        raise FindGroupError("group_not_found")

                    stats = await conn.fetchrow(
                        "SELECT COUNT(*) FILTER (WHERE deleted = FALSE) AS member_count, "
                        "COALESCE(MAX(group_seq), 0) AS max_seq "
                        "FROM finds WHERE group_id = $1::uuid",
                        group_id,
                    )
                    if stats["member_count"] >= MAX_FIND_GROUP_SIZE:
                        raise FindGroupError("group_full")
                    if group_seq is None:
                        group_seq = stats["max_seq"] + 1

                    main_row = await conn.fetchrow(
                        "SELECT id, title, date, period, allow_public FROM finds "
                        "WHERE group_id = $1::uuid AND deleted = FALSE "
                        "ORDER BY group_seq ASC LIMIT 1",
                        group_id,
                    )
                    if main_row is not None:
                        title = main_row["title"]
                        date = main_row["date"]
                        derived_period = main_row["period"]
                        category_rows = await conn.fetch(
                            "SELECT category_id FROM find_categories WHERE find_id = $1::uuid",
                            main_row["id"],
                        )
                        category_ids = [str(r["category_id"]) for r in category_rows]

                    row = await conn.fetchrow(
                        insert_sql,
                        user_id,
                        date,
                        title,
                        description,
                        cluster_hash,
                        latitude,
                        longitude,
                        derived_period,
                        find_item_id,
                        find_id,
                        group_id,
                        group_seq,
                        captured_at,
                        main_row["allow_public"] if main_row is not None else True,
                        identification_help_requested,
                    )
                    effective_tag_item_ids = tag_item_ids or ([find_item_id] if find_item_id else [])
                    if effective_tag_item_ids:
                        await _replace_find_tag_items(conn, row["id"], effective_tag_item_ids)
                    await _replace_find_categories(conn, row["id"], category_ids or [])
            except FindGroupError:
                raise
            except Exception as exc:
                mapped = _unique_violation_error(exc)
                if mapped is not None:
                    raise mapped from exc
                raise

        if not in_group:
            effective_tag_item_ids = tag_item_ids or ([find_item_id] if find_item_id else [])
            if effective_tag_item_ids:
                await _replace_find_tag_items(conn, row["id"], effective_tag_item_ids)
            await _replace_find_categories(conn, row["id"], category_ids or [])

        fid = str(row["id"])
        group_counts = await _fetch_group_counts(conn, [row])
        images_by_id, comments_by_id = await _fetch_images_and_comments(conn, [row["id"]])
        tag_item_ids_by_find_id = await _fetch_find_tag_item_ids(conn, [row["id"]])
        category_slugs_by_find_id = await _fetch_find_category_slugs(conn, [row["id"]])
        nicknames_by_user_id = await _fetch_display_nicknames(conn, [row["user_id"]])
        item_titles_by_id = await _fetch_record_item_titles(
            conn, row, fid, tag_item_ids_by_find_id
        )
        return _build_find_record(
            row=row,
            fid=fid,
            nicknames_by_user_id=nicknames_by_user_id,
            images_by_id=images_by_id,
            comments_by_id=comments_by_id,
            tag_item_ids_by_find_id=tag_item_ids_by_find_id,
            category_slugs_by_find_id=category_slugs_by_find_id,
            item_titles_by_id=item_titles_by_id,
            include_location=True,
            group_counts_by_group_id=group_counts,
        )
    finally:
        await release_db_connection(conn)


async def get_find_owner(find_id: str) -> Optional[str]:
    """Return the owner user id of a find, or None if it does not exist."""
    conn = await get_db_connection()
    try:
        owner = await conn.fetchval(
            "SELECT user_id FROM finds WHERE id = $1::uuid AND deleted = FALSE",
            find_id,
        )
        return str(owner) if owner is not None else None
    finally:
        await release_db_connection(conn)


async def get_find_by_id(find_id: str, user_id: str) -> Optional[dict]:
    """Fetch a single find with images and comments by ID."""
    conn = await get_db_connection()
    try:
        row = await conn.fetchrow(
            f"""
            SELECT {_PRIVATE_FIND_COLUMNS}
            FROM finds WHERE id = $1::uuid AND user_id = $2::uuid
              AND deleted = FALSE
            """,
            find_id,
            user_id,
        )
        if row is None:
            return None

        fid = str(row["id"])
        group_counts = await _fetch_group_counts(conn, [row])
        images_by_id, comments_by_id = await _fetch_images_and_comments(conn, [row["id"]])
        like_data_by_find_id = await _fetch_like_data(conn, [row["id"]], user_id)
        tag_item_ids_by_find_id = await _fetch_find_tag_item_ids(conn, [row["id"]])
        category_slugs_by_find_id = await _fetch_find_category_slugs(conn, [row["id"]])
        nicknames_by_user_id = await _fetch_display_nicknames(conn, [row["user_id"]])
        item_titles_by_id = await _fetch_record_item_titles(
            conn, row, fid, tag_item_ids_by_find_id
        )
        return _build_find_record(
            row=row,
            fid=fid,
            nicknames_by_user_id=nicknames_by_user_id,
            images_by_id=images_by_id,
            comments_by_id=comments_by_id,
            tag_item_ids_by_find_id=tag_item_ids_by_find_id,
            category_slugs_by_find_id=category_slugs_by_find_id,
            item_titles_by_id=item_titles_by_id,
            include_location=True,
            like_data_by_find_id=like_data_by_find_id,
            group_counts_by_group_id=group_counts,
        )
    finally:
        await release_db_connection(conn)


async def get_find_group_members(
    find_id: str,
    viewer_user_id: Optional[str],
    limit: int = MAX_FIND_GROUP_SIZE,
    offset: int = 0,
) -> Optional[List[dict]]:
    """Return the members of the group a find belongs to, ordered by group_seq.

    The owner receives exact locations; other users only see public groups and
    never receive coordinates. A find without a group returns just itself.
    Returns None if the find does not exist or is not visible to the viewer.
    """
    conn = await get_db_connection()
    try:
        anchor = await conn.fetchrow(
            "SELECT id, user_id, group_id, allow_public FROM finds "
            "WHERE id = $1::uuid AND deleted = FALSE",
            find_id,
        )
        if anchor is None:
            return None
        is_owner = viewer_user_id is not None and str(anchor["user_id"]) == str(viewer_user_id)
        if not is_owner and not anchor["allow_public"]:
            return None

        columns = _PRIVATE_FIND_COLUMNS if is_owner else _PUBLIC_FIND_COLUMNS
        if anchor["group_id"] is None:
            rows = await conn.fetch(
                f"SELECT {columns} FROM finds WHERE id = $1::uuid AND deleted = FALSE",
                find_id,
            )
        else:
            rows = await conn.fetch(
                f"SELECT {columns} FROM finds WHERE group_id = $1::uuid "
                "AND deleted = FALSE AND ($4::boolean OR allow_public = TRUE) "
                "ORDER BY group_seq ASC LIMIT $2 OFFSET $3",
                anchor["group_id"],
                limit,
                offset,
                is_owner,
            )

        find_uuids = [row["id"] for row in rows]
        group_counts = await _fetch_group_counts(conn, rows)
        images_by_id, comments_by_id = await _fetch_images_and_comments(conn, find_uuids)
        like_data_by_find_id = await _fetch_like_data(conn, find_uuids, viewer_user_id)
        tag_item_ids_by_find_id = await _fetch_find_tag_item_ids(conn, find_uuids)
        category_slugs_by_find_id = await _fetch_find_category_slugs(conn, find_uuids)
        nicknames_by_user_id = await _fetch_display_nicknames(
            conn, [row["user_id"] for row in rows]
        )
        all_item_ids = [str(row["find_item_id"]) for row in rows if row.get("find_item_id") is not None]
        for ids in tag_item_ids_by_find_id.values():
            all_item_ids.extend(ids)
        item_titles_by_id = await _fetch_item_titles(conn, all_item_ids)

        return [
            _build_find_record(
                row=row,
                fid=str(row["id"]),
                nicknames_by_user_id=nicknames_by_user_id,
                images_by_id=images_by_id,
                comments_by_id=comments_by_id,
                tag_item_ids_by_find_id=tag_item_ids_by_find_id,
                category_slugs_by_find_id=category_slugs_by_find_id,
                item_titles_by_id=item_titles_by_id,
                include_location=is_owner,
                like_data_by_find_id=like_data_by_find_id,
                group_counts_by_group_id=group_counts,
            )
            for row in rows
        ]
    finally:
        await release_db_connection(conn)


async def create_find_share(find_id: str, user_id: str, scope: str, token_hash: str) -> bool:
    conn = await get_db_connection()
    try:
        share_id = await conn.fetchval(
            """
            INSERT INTO find_shares (owner_user_id, find_id, group_id, token_hash)
            SELECT user_id,
                   CASE WHEN $3 = 'find' THEN id ELSE NULL END,
                   CASE WHEN $3 = 'group' THEN group_id ELSE NULL END,
                   $4
            FROM finds
            WHERE id = $1::uuid AND user_id = $2::uuid AND deleted = FALSE
              AND ($3 = 'find' OR group_id IS NOT NULL)
            RETURNING id
            """,
            find_id, user_id, scope, token_hash,
        )
        return share_id is not None
    finally:
        await release_db_connection(conn)


async def revoke_find_shares(find_id: str, user_id: str, scope: str) -> bool:
    conn = await get_db_connection()
    try:
        anchor = await conn.fetchrow(
            "SELECT id, group_id FROM finds "
            "WHERE id = $1::uuid AND user_id = $2::uuid AND deleted = FALSE",
            find_id, user_id,
        )
        if anchor is None or (scope == "group" and anchor["group_id"] is None):
            return False
        if scope == "group":
            await conn.execute(
                "DELETE FROM find_shares WHERE owner_user_id = $1::uuid AND group_id = $2::uuid",
                user_id, anchor["group_id"],
            )
        else:
            await conn.execute(
                "DELETE FROM find_shares WHERE owner_user_id = $1::uuid AND find_id = $2::uuid",
                user_id, anchor["id"],
            )
        return True
    finally:
        await release_db_connection(conn)


async def resolve_find_share(token_hash: str, viewer_user_id: str) -> Optional[List[dict]]:
    conn = await get_db_connection()
    try:
        rows = await conn.fetch(
            """
            SELECT f.id, f.user_id, f.date, f.title, f.description, f.cluster_hash,
                   f.latitude, f.longitude, f.period, f.find_item_id, f.created_at,
                   f.group_id, f.group_seq, f.captured_at
            FROM find_shares s JOIN finds f
              ON (s.find_id = f.id OR s.group_id = f.group_id)
             AND s.owner_user_id = f.user_id
            WHERE s.token_hash = $1 AND f.deleted = FALSE
            ORDER BY f.group_seq ASC NULLS FIRST
            """,
            token_hash,
        )
        if not rows:
            return None
        find_ids = [row["id"] for row in rows]
        group_counts = await _fetch_group_counts(conn, rows)
        images, comments = await _fetch_images_and_comments(conn, find_ids)
        likes = await _fetch_like_data(conn, find_ids, viewer_user_id)
        tags = await _fetch_find_tag_item_ids(conn, find_ids)
        categories = await _fetch_find_category_slugs(conn, find_ids)
        nicknames = await _fetch_display_nicknames(conn, [row["user_id"] for row in rows])
        item_ids = [str(row["find_item_id"]) for row in rows if row.get("find_item_id") is not None]
        item_ids.extend(item for values in tags.values() for item in values)
        titles = await _fetch_item_titles(conn, item_ids)
        return [
            _build_find_record(
                row=row, fid=str(row["id"]), nicknames_by_user_id=nicknames,
                images_by_id=images, comments_by_id=comments,
                tag_item_ids_by_find_id=tags, category_slugs_by_find_id=categories,
                item_titles_by_id=titles, include_location=True,
                like_data_by_find_id=likes, group_counts_by_group_id=group_counts,
            )
            for row in rows
        ]
    finally:
        await release_db_connection(conn)


async def dissolve_find_group(find_id: str, user_id: str) -> bool:
    """Turn the members of the find's group into solo finds and remove the group.

    Returns False if the find is not owned by the user or is not in a group.
    """
    conn = await get_db_connection()
    try:
        group_id = await conn.fetchval(
            "SELECT group_id FROM finds WHERE id = $1::uuid AND user_id = $2::uuid "
            "AND deleted = FALSE",
            find_id,
            user_id,
        )
        if group_id is None:
            return False
        async with conn.transaction():
            await _dissolve_group(conn, group_id)
        return True
    finally:
        await release_db_connection(conn)


async def _dissolve_group(conn: Any, group_id: Any) -> None:
    await conn.execute(
        "UPDATE finds SET group_id = NULL, group_seq = NULL, updated_at = now() "
        "WHERE group_id = $1::uuid",
        group_id,
    )
    await conn.execute("DELETE FROM find_groups WHERE id = $1::uuid", group_id)


async def insert_find_comment(
    find_id: str,
    user_id: str,
    text: str,
    is_misidentification_report: bool = False,
) -> Optional[dict]:
    """Insert a comment only when its find is publicly visible."""
    conn = await get_db_connection()
    try:
        if is_misidentification_report:
            is_owner = await conn.fetchval(
                "SELECT EXISTS(SELECT 1 FROM finds "
                "WHERE id = $1::uuid AND user_id = $2::uuid "
                "AND allow_public = TRUE AND deleted = FALSE)",
                find_id,
                user_id,
            )
            if is_owner:
                raise ValueError("misidentification_own_find")
            already_reported = await conn.fetchval(
                "SELECT EXISTS(SELECT 1 FROM find_comments "
                "WHERE find_id = $1::uuid AND user_id = $2::uuid "
                "AND is_misidentification_report = TRUE AND deleted = FALSE)",
                find_id,
                user_id,
            )
            if already_reported:
                raise ValueError("misidentification_already_reported")

        row = await conn.fetchrow(
            """
            INSERT INTO find_comments (
                find_id,
                user_id,
                text,
                language_code,
                is_misidentification_report
            )
            SELECT $1::uuid, $2::uuid, $3, 'sk', $4
            FROM finds f
            WHERE f.id = $1::uuid AND f.allow_public = TRUE AND f.deleted = FALSE
              AND (NOT $4 OR f.user_id <> $2::uuid)
            RETURNING id, user_id, text, created_at, is_misidentification_report
            """,
            find_id,
            user_id,
            text,
            is_misidentification_report,
        )
        if row is None:
            return None

        nicknames = await _fetch_display_nicknames(conn, [row["user_id"]])
        return {
            "id": str(row["id"]),
            "userId": str(row["user_id"]),
            "displayNickname": nicknames.get(str(row["user_id"])),
            "text": row["text"],
            "createdAt": row["created_at"],
            "isMisidentificationReport": row.get(
                "is_misidentification_report",
                False,
            ),
        }
    finally:
        await release_db_connection(conn)


async def delete_find_comment(
    find_id: str,
    comment_id: str,
    user_id: str,
) -> bool:
    """Soft-delete a comment by its author or the owner of its active find."""
    conn = await get_db_connection()
    try:
        result = await conn.execute(
            """
            UPDATE find_comments AS comment
            SET deleted = TRUE, updated_at = now()
            FROM finds AS find
            WHERE comment.id = $1::uuid
              AND comment.find_id = $2::uuid
              AND comment.find_id = find.id
              AND comment.deleted = FALSE
              AND find.deleted = FALSE
              AND (comment.user_id = $3::uuid OR find.user_id = $3::uuid)
            """,
            comment_id,
            find_id,
            user_id,
        )
        return result == "UPDATE 1"
    finally:
        await release_db_connection(conn)


async def set_find_like(
    find_id: str,
    user_id: str,
    liked: bool,
) -> Optional[dict]:
    """Set or remove a like on a public find; return None if it is unavailable."""
    conn = await get_db_connection()
    try:
        find = await conn.fetchrow(
            "SELECT user_id FROM finds WHERE id = $1::uuid "
            "AND allow_public = TRUE AND deleted = FALSE",
            find_id,
        )
        if find is None:
            return None
        if str(find["user_id"]) == user_id:
            raise ValueError("like_own_find")

        if liked:
            await conn.execute(
                """
                INSERT INTO find_likes (find_id, user_id)
                VALUES ($1::uuid, $2::uuid)
                ON CONFLICT (find_id, user_id) DO NOTHING
                """,
                find_id,
                user_id,
            )
        else:
            await conn.execute(
                "DELETE FROM find_likes WHERE find_id = $1::uuid AND user_id = $2::uuid",
                find_id,
                user_id,
            )

        like_count = await conn.fetchval(
            "SELECT COUNT(*) FROM find_likes WHERE find_id = $1::uuid",
            find_id,
        )
        return {"likeCount": like_count, "likedByMe": liked}
    finally:
        await release_db_connection(conn)


async def search_message_recipients(
    *,
    user_id: str,
    search_query: str,
    admin_search: bool = False,
) -> List[dict]:
    """Search active users who are eligible message recipients."""
    normalized = search_query.strip()
    if len(normalized) < 2:
        return []

    escaped = normalized.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    pattern = f"%{escaped}%"
    conn = await get_db_connection()
    try:
        if admin_search:
            rows = await conn.fetch(
                """
                SELECT p.id, p.display_nickname
                FROM profiles p
                WHERE p.id <> $1::uuid
                  AND p.display_nickname ILIKE $2
                ORDER BY p.display_nickname
                LIMIT 20
                """,
                user_id,
                pattern,
            )
        else:
            rows = await conn.fetch(
                """
                SELECT p.id, p.display_nickname
                FROM profiles p
                WHERE p.id <> $1::uuid
                  AND p.display_nickname ILIKE $2
                  AND EXISTS (
                      SELECT 1 FROM finds f
                      WHERE f.user_id = p.id
                        AND f.allow_public = TRUE
                        AND f.deleted = FALSE
                  )
                ORDER BY p.display_nickname
                LIMIT 20
                """,
                user_id,
                pattern,
            )
        return [
            {"userId": str(row["id"]), "displayNickname": row["display_nickname"]}
            for row in rows
        ]
    finally:
        await release_db_connection(conn)


async def create_message_conversation(
    *,
    user_id: str,
    recipient_user_id: str,
    text: str,
    conversation_type: str = "direct",
) -> str:
    """Create or reuse a direct/admin conversation and send its first message."""
    if user_id == recipient_user_id:
        raise MessageError("message_self")

    participant_low_id, participant_high_id = sorted(
        (user_id, recipient_user_id)
    )
    admin_sender_id = user_id if conversation_type == "admin" else None

    conn = await get_db_connection()
    try:
        async with conn.transaction():
            existing_users = await conn.fetchval(
                """
                SELECT COUNT(DISTINCT id)
                FROM profiles
                WHERE id = ANY($1::uuid[])
                """,
                [user_id, recipient_user_id],
            )
            if existing_users != 2:
                raise MessageError("message_recipient_unavailable")

            if conversation_type == "admin":
                is_admin = await conn.fetchval(
                    """
                    SELECT EXISTS (
                        SELECT 1 FROM user_roles
                        WHERE user_id = $1::uuid
                          AND role = 'admin'
                    )
                    """,
                    user_id,
                )
                if not is_admin:
                    raise MessageError("message_admin_required")
            else:
                recipient_is_discoverable = await conn.fetchval(
                    """
                    SELECT EXISTS (
                        SELECT 1 FROM finds
                        WHERE user_id = $1::uuid
                          AND allow_public = TRUE
                          AND deleted = FALSE
                    )
                    """,
                    recipient_user_id,
                )
                if not recipient_is_discoverable:
                    raise MessageError("message_recipient_unavailable")
                blocked = await conn.fetchval(
                    """
                    SELECT EXISTS (
                        SELECT 1 FROM user_message_blocks
                        WHERE (
                            (blocker_user_id = $1::uuid AND blocked_user_id = $2::uuid)
                            OR
                            (blocker_user_id = $2::uuid AND blocked_user_id = $1::uuid)
                          )
                    )
                    """,
                    user_id,
                    recipient_user_id,
                )
                if blocked:
                    raise MessageError("message_blocked")

            sent_recently = await conn.fetchval(
                """
                SELECT COUNT(*)
                FROM messages
                WHERE sender_id = $1::uuid
                  AND created_at > now() - interval '1 minute'
                """,
                user_id,
            )
            if sent_recently >= MAX_MESSAGES_PER_MINUTE:
                raise MessageError("message_rate_limited")

            conversation = await conn.fetchrow(
                """
                INSERT INTO message_conversations (
                    participant_low_id,
                    participant_high_id,
                    conversation_type,
                    admin_sender_id,
                    low_last_read_at,
                    high_last_read_at
                )
                VALUES (
                    $1::uuid, $2::uuid, $3, $4::uuid,
                    CASE WHEN $1::uuid = $5::uuid THEN now() END,
                    CASE WHEN $2::uuid = $5::uuid THEN now() END
                )
                ON CONFLICT DO NOTHING
                RETURNING id
                """,
                participant_low_id,
                participant_high_id,
                conversation_type,
                admin_sender_id,
                user_id,
            )
            if conversation is None:
                conversation = await conn.fetchrow(
                    """
                    SELECT id
                    FROM message_conversations
                    WHERE participant_low_id = $1::uuid
                      AND participant_high_id = $2::uuid
                      AND conversation_type = $3
                      AND admin_sender_id IS NOT DISTINCT FROM $4::uuid
                    """,
                    participant_low_id,
                    participant_high_id,
                    conversation_type,
                    admin_sender_id,
                )
            if conversation is None:
                raise MessageError("message_conversation_unavailable")

            conversation_id = str(conversation["id"])
            sender_role = "admin" if conversation_type == "admin" else "user"
            await conn.execute(
                """
                INSERT INTO messages (conversation_id, sender_id, sender_role, body)
                VALUES ($1::uuid, $2::uuid, $3, $4)
                """,
                conversation_id,
                user_id,
                sender_role,
                text,
            )
            await conn.execute(
                """
                UPDATE message_conversations
                SET low_last_read_at = CASE
                        WHEN participant_low_id = $2::uuid THEN now()
                        ELSE low_last_read_at
                    END,
                    high_last_read_at = CASE
                        WHEN participant_high_id = $2::uuid THEN now()
                        ELSE high_last_read_at
                    END
                WHERE id = $1::uuid
                """,
                conversation_id,
                user_id,
            )
            return conversation_id
    finally:
        await release_db_connection(conn)


async def send_message(
    *,
    conversation_id: str,
    user_id: str,
    text: str,
) -> dict:
    """Send a message if the sender is allowed in the conversation."""
    conn = await get_db_connection()
    try:
        async with conn.transaction():
            conversation = await conn.fetchrow(
                """
                SELECT participant_low_id, participant_high_id,
                       conversation_type, admin_sender_id
                FROM message_conversations
                WHERE id = $1::uuid
                FOR UPDATE
                """,
                conversation_id,
            )
            if conversation is None:
                raise MessageError("message_conversation_not_found")

            participant_low_id = str(conversation["participant_low_id"])
            participant_high_id = str(conversation["participant_high_id"])
            if user_id not in {participant_low_id, participant_high_id}:
                raise MessageError("message_forbidden")

            conversation_type = conversation["conversation_type"]
            if conversation_type == "direct":
                blocked = await conn.fetchval(
                    """
                    SELECT EXISTS (
                        SELECT 1 FROM user_message_blocks
                        WHERE (
                            (blocker_user_id = $1::uuid AND blocked_user_id = $2::uuid)
                            OR
                            (blocker_user_id = $2::uuid AND blocked_user_id = $1::uuid)
                          )
                    )
                    """,
                    participant_low_id,
                    participant_high_id,
                )
                if blocked:
                    raise MessageError("message_blocked")
                sender_role = "user"
            elif str(conversation["admin_sender_id"]) == user_id:
                is_admin = await conn.fetchval(
                    """
                    SELECT EXISTS (
                        SELECT 1 FROM user_roles
                        WHERE user_id = $1::uuid
                          AND role = 'admin'
                    )
                    """,
                    user_id,
                )
                if not is_admin:
                    raise MessageError("message_admin_required")
                sender_role = "admin"
            else:
                sender_role = "user"

            sent_recently = await conn.fetchval(
                """
                SELECT COUNT(*)
                FROM messages
                WHERE sender_id = $1::uuid
                  AND created_at > now() - interval '1 minute'
                """,
                user_id,
            )
            if sent_recently >= MAX_MESSAGES_PER_MINUTE:
                raise MessageError("message_rate_limited")

            row = await conn.fetchrow(
                """
                INSERT INTO messages (conversation_id, sender_id, sender_role, body)
                VALUES ($1::uuid, $2::uuid, $3, $4)
                RETURNING id, created_at
                """,
                conversation_id,
                user_id,
                sender_role,
                text,
            )
            await conn.execute(
                """
                UPDATE message_conversations
                SET low_last_read_at = CASE
                        WHEN participant_low_id = $2::uuid THEN now()
                        ELSE low_last_read_at
                    END,
                    high_last_read_at = CASE
                        WHEN participant_high_id = $2::uuid THEN now()
                        ELSE high_last_read_at
                    END
                WHERE id = $1::uuid
                """,
                conversation_id,
                user_id,
            )
            return {
                "id": str(row["id"]),
                "conversationId": conversation_id,
                "senderUserId": user_id,
                "senderRole": sender_role,
                "text": text,
                "createdAt": row["created_at"],
            }
    finally:
        await release_db_connection(conn)


async def list_message_conversations(
    *,
    user_id: str,
) -> List[dict]:
    """List conversations visible to a user with last message and unread count."""
    conn = await get_db_connection()
    try:
        rows = await conn.fetch(
            """
            SELECT c.id, c.conversation_type,
                   CASE WHEN c.participant_low_id = $1::uuid
                        THEN c.participant_high_id ELSE c.participant_low_id
                   END AS peer_user_id,
                   COALESCE(
                       peer.display_nickname,
                       CASE WHEN c.participant_low_id = $1::uuid
                            THEN c.participant_high_id::text
                            ELSE c.participant_low_id::text
                       END
                   ) AS peer_nickname,
                   latest.body AS last_message,
                   latest.created_at AS last_message_at,
                   (
                       SELECT COUNT(*)
                       FROM messages unread
                       WHERE unread.conversation_id = c.id
                         AND unread.sender_id <> $1::uuid
                         AND unread.created_at > COALESCE(
                             CASE WHEN c.participant_low_id = $1::uuid
                                  THEN c.low_last_read_at
                                  ELSE c.high_last_read_at
                             END,
                             '-infinity'::timestamptz
                         )
                   ) AS unread_count,
                   EXISTS (
                       SELECT 1 FROM user_message_blocks b
                       WHERE b.blocker_user_id = $1::uuid
                         AND b.blocked_user_id = CASE
                             WHEN c.participant_low_id = $1::uuid
                             THEN c.participant_high_id
                             ELSE c.participant_low_id
                         END
                   ) AS blocked_by_me,
                   EXISTS (
                       SELECT 1 FROM user_message_blocks b
                       WHERE b.blocker_user_id = CASE
                           WHEN c.participant_low_id = $1::uuid
                             THEN c.participant_high_id
                             ELSE c.participant_low_id
                         END
                         AND b.blocked_user_id = $1::uuid
                   ) AS blocked_by_peer,
                   (
                       c.conversation_type = 'admin'
                       OR NOT EXISTS (
                           SELECT 1 FROM user_message_blocks b
                           WHERE (
                               (b.blocker_user_id = c.participant_low_id
                                AND b.blocked_user_id = c.participant_high_id)
                               OR
                               (b.blocker_user_id = c.participant_high_id
                                AND b.blocked_user_id = c.participant_low_id)
                             )
                       )
                   ) AS can_send
            FROM message_conversations c
            LEFT JOIN profiles peer ON peer.id = CASE
                WHEN c.participant_low_id = $1::uuid
                THEN c.participant_high_id ELSE c.participant_low_id
            END
            LEFT JOIN LATERAL (
                SELECT body, created_at
                FROM messages
                WHERE conversation_id = c.id
                ORDER BY created_at DESC, id DESC
                LIMIT 1
            ) latest ON TRUE
            WHERE $1::uuid IN (c.participant_low_id, c.participant_high_id)
            ORDER BY latest.created_at DESC NULLS LAST, c.created_at DESC
            """,
            user_id,
        )
        return [
            {
                "conversationId": str(row["id"]),
                "conversationType": row["conversation_type"],
                "peerUserId": str(row["peer_user_id"]),
                "peerNickname": row["peer_nickname"],
                "lastMessage": row["last_message"],
                "lastMessageAt": row["last_message_at"],
                "unreadCount": int(row["unread_count"]),
                "blockedByMe": row["blocked_by_me"],
                "blockedByPeer": row["blocked_by_peer"],
                "canSend": row["can_send"],
            }
            for row in rows
        ]
    finally:
        await release_db_connection(conn)


async def get_message_unread_count(*, user_id: str) -> int:
    """Count unread incoming messages across the user's conversations."""
    conn = await get_db_connection()
    try:
        count = await conn.fetchval(
            """
            SELECT COUNT(*)
            FROM messages m
            JOIN message_conversations c ON c.id = m.conversation_id
            WHERE $1::uuid IN (c.participant_low_id, c.participant_high_id)
              AND m.sender_id <> $1::uuid
              AND m.created_at > COALESCE(
                  CASE WHEN c.participant_low_id = $1::uuid
                       THEN c.low_last_read_at
                       ELSE c.high_last_read_at
                  END,
                  '-infinity'::timestamptz
              )
            """,
            user_id,
        )
        return int(count)
    finally:
        await release_db_connection(conn)


async def list_conversation_messages(
    *,
    conversation_id: str,
    user_id: str,
    limit: int = 50,
) -> List[dict]:
    """Fetch the newest messages visible to a conversation participant."""
    conn = await get_db_connection()
    try:
        rows = await conn.fetch(
            """
            SELECT m.id, m.sender_id, m.sender_role, m.body, m.created_at,
                   p.display_nickname
            FROM messages m
            JOIN message_conversations c ON c.id = m.conversation_id
            LEFT JOIN profiles p ON p.id = m.sender_id
            WHERE m.conversation_id = $1::uuid
              AND $2::uuid IN (c.participant_low_id, c.participant_high_id)
            ORDER BY m.created_at DESC, m.id DESC
            LIMIT $3
            """,
            conversation_id,
            user_id,
            limit,
        )
        return [
            {
                "id": str(row["id"]),
                "senderUserId": str(row["sender_id"]),
                "senderRole": row["sender_role"],
                "senderNickname": row["display_nickname"],
                "text": row["body"],
                "createdAt": row["created_at"],
            }
            for row in reversed(rows)
        ]
    finally:
        await release_db_connection(conn)


async def mark_conversation_read(
    *,
    conversation_id: str,
    user_id: str,
) -> bool:
    """Move the participant's unread cursor to the current time."""
    conn = await get_db_connection()
    try:
        result = await conn.execute(
            """
            UPDATE message_conversations
            SET low_last_read_at = CASE
                    WHEN participant_low_id = $2::uuid THEN now()
                    ELSE low_last_read_at
                END,
                high_last_read_at = CASE
                    WHEN participant_high_id = $2::uuid THEN now()
                    ELSE high_last_read_at
                END
            WHERE id = $1::uuid
              AND $2::uuid IN (participant_low_id, participant_high_id)
            """,
            conversation_id,
            user_id,
        )
        return result == "UPDATE 1"
    finally:
        await release_db_connection(conn)


async def block_message_user(
    *,
    blocker_user_id: str,
    blocked_user_id: str,
) -> None:
    """Block a messaging peer."""
    if blocker_user_id == blocked_user_id:
        raise MessageError("message_self")
    conn = await get_db_connection()
    try:
        recipient_exists = await conn.fetchval(
            """
            SELECT EXISTS (
                SELECT 1 FROM profiles WHERE id = $1::uuid
            )
            """,
            blocked_user_id,
        )
        if not recipient_exists:
            raise MessageError("message_recipient_unavailable")
        await conn.execute(
            """
            INSERT INTO user_message_blocks (
                blocker_user_id, blocked_user_id
            )
            VALUES ($1::uuid, $2::uuid)
            ON CONFLICT DO NOTHING
            """,
            blocker_user_id,
            blocked_user_id,
        )
    finally:
        await release_db_connection(conn)


async def unblock_message_user(
    *,
    blocker_user_id: str,
    blocked_user_id: str,
) -> None:
    """Remove a messaging block owned by the current user."""
    conn = await get_db_connection()
    try:
        await conn.execute(
            """
            DELETE FROM user_message_blocks
            WHERE blocker_user_id = $1::uuid
              AND blocked_user_id = $2::uuid
            """,
            blocker_user_id,
            blocked_user_id,
        )
    finally:
        await release_db_connection(conn)


async def list_blocked_message_users(
    *,
    blocker_user_id: str,
) -> List[dict]:
    conn = await get_db_connection()
    try:
        rows = await conn.fetch(
            """
            SELECT b.blocked_user_id, p.display_nickname
            FROM user_message_blocks b
            LEFT JOIN profiles p ON p.id = b.blocked_user_id
            WHERE b.blocker_user_id = $1::uuid
            ORDER BY p.display_nickname NULLS LAST, b.created_at DESC
            """,
            blocker_user_id,
        )
        return [
            {
                "userId": str(row["blocked_user_id"]),
                "displayNickname": row["display_nickname"],
            }
            for row in rows
        ]
    finally:
        await release_db_connection(conn)


async def get_user_profile(user_id: str) -> Optional[dict]:
    """Fetch profile data for a user including earned badge codes."""
    conn = await get_db_connection()
    try:
        row = await conn.fetchrow(
            """
            SELECT
                p.id,
                p.account_tier,
                p.badge,
                p.last_action_at,
                p.language_code,
                p.map_center_lat,
                p.map_center_lng,
                p.map_zoom,
                p.default_category,
                p.display_nickname,
                p.display_name,
                p.avatar_url,
                p.created_at,
                p.updated_at,
                COALESCE(
                    ARRAY_AGG(ub.badge_code) FILTER (WHERE ub.badge_code IS NOT NULL),
                    ARRAY[]::text[]
                ) AS badges
            FROM profiles p
            LEFT JOIN user_badges ub ON ub.user_id = p.id
            WHERE p.id = $1::uuid
            GROUP BY p.id
            """,
            user_id,
        )

        if row is None:
            return None

        return {
            "userId": str(row["id"]),
            "accountTier": row["account_tier"],
            "badge": row["badge"],
            "lastActionAt": row["last_action_at"],
            "languageCode": row["language_code"],
            "mapCenterLat": float(row["map_center_lat"]),
            "mapCenterLng": float(row["map_center_lng"]),
            "mapZoom": float(row["map_zoom"]),
            "defaultCategory": row["default_category"],
            "displayNickname": row["display_nickname"],
            "displayName": row["display_name"],
            "avatarUrl": row["avatar_url"],
            "createdAt": row["created_at"],
            "updatedAt": row["updated_at"],
            "badges": list(row["badges"] or []),
        }
    finally:
        await release_db_connection(conn)


async def ensure_user_profile(
    user_id: str,
    fallback_nickname: str,
    fallback_display_name: str,
    fallback_language_code: str = "sk",
) -> dict:
    """Ensure user has a profile row, then return profile payload."""
    conn = await get_db_connection()
    try:
        await conn.execute(
            """
            INSERT INTO profiles (
                id,
                display_nickname,
                display_name,
                language_code
            )
            VALUES ($1::uuid, $2, $3, $4)
            ON CONFLICT (id) DO NOTHING
            """,
            user_id,
            fallback_nickname,
            fallback_display_name,
            fallback_language_code,
        )
    finally:
        await release_db_connection(conn)

    profile = await get_user_profile(user_id)
    if profile is None:
        raise RuntimeError("Failed to load profile after ensure")
    return profile


async def update_user_profile(
    user_id: str,
    display_nickname: Optional[str] = None,
    display_name: Optional[str] = None,
    avatar_url: Optional[str] = None,
    language_code: Optional[str] = None,
    map_center_lat: Optional[float] = None,
    map_center_lng: Optional[float] = None,
    map_zoom: Optional[float] = None,
    default_category: Optional[str] = None,
) -> Optional[dict]:
    """Update editable profile fields for the given user."""
    conn = await get_db_connection()
    try:
        set_parts: List[str] = []
        params: List[Any] = []

        if display_nickname is not None:
            params.append(display_nickname)
            set_parts.append(f"display_nickname = ${len(params)}")
        if display_name is not None:
            params.append(display_name)
            set_parts.append(f"display_name = ${len(params)}")
        if avatar_url is not None:
            params.append(avatar_url)
            set_parts.append(f"avatar_url = ${len(params)}")
        if language_code is not None:
            params.append(language_code)
            set_parts.append(f"language_code = ${len(params)}")
        if map_center_lat is not None:
            params.append(map_center_lat)
            set_parts.append(f"map_center_lat = ${len(params)}")
        if map_center_lng is not None:
            params.append(map_center_lng)
            set_parts.append(f"map_center_lng = ${len(params)}")
        if map_zoom is not None:
            params.append(map_zoom)
            set_parts.append(f"map_zoom = ${len(params)}")
        if default_category is not None:
            params.append(default_category)
            set_parts.append(f"default_category = ${len(params)}")

        if set_parts:
            set_parts.append("updated_at = now()")
            params.append(user_id)
            await conn.execute(
                f"UPDATE profiles SET {', '.join(set_parts)} WHERE id = ${len(params)}::uuid",
                *params,
            )
    finally:
        await release_db_connection(conn)

    return await get_user_profile(user_id)


async def insert_find_images(find_id: str, images: List[dict]) -> List[dict]:
    """Persist uploaded image metadata for a find."""
    if not images:
        return []

    conn = await get_db_connection()
    try:
        saved_images = []
        async with conn.transaction():
            await conn.fetchrow(
                "SELECT id FROM finds WHERE id = $1::uuid FOR UPDATE",
                find_id,
            )
            current_count = await conn.fetchval(
                "SELECT COUNT(*) FROM find_images "
                "WHERE find_id = $1::uuid AND deleted = FALSE",
                find_id,
            )
            if current_count + len(images) > MAX_FIND_IMAGES:
                raise FindImageLimitError()

            for image in images:
                row = await conn.fetchrow(
                    """
                    INSERT INTO find_images (find_id, thumbnail_url, full_url, storage_ref)
                    VALUES ($1::uuid, $2, $3, $4)
                    RETURNING id
                    """,
                    find_id,
                    image["thumbnailUrl"],
                    image["fullUrl"],
                    image.get("storageRef"),
                )
                saved_images.append({**image, "id": str(row["id"])})
        return saved_images
    finally:
        await release_db_connection(conn)


async def soft_delete_find_image(
    find_id: str,
    image_id: str,
    user_id: str,
) -> Optional[dict]:
    """Mark an image deleted and return its storage ref for R2 cleanup.

    Already-deleted images are returned as well so a failed R2 cleanup can be
    retried safely by the owner.
    """
    conn = await get_db_connection()
    try:
        async with conn.transaction():
            row = await conn.fetchrow(
                """
                SELECT image.storage_ref
                FROM find_images AS image
                JOIN finds AS find ON find.id = image.find_id
                WHERE image.id = $1::uuid
                  AND image.find_id = $2::uuid
                  AND find.user_id = $3::uuid
                  AND find.deleted = FALSE
                FOR UPDATE OF image
                """,
                image_id,
                find_id,
                user_id,
            )
            if row is None:
                return None

            await conn.execute(
                "UPDATE find_images SET deleted = TRUE "
                "WHERE id = $1::uuid AND deleted = FALSE",
                image_id,
            )
            return {"storageRef": row["storage_ref"]}
    finally:
        await release_db_connection(conn)


async def update_find(
    find_id: str,
    user_id: str,
    date: Optional[datetime] = None,
    title: Optional[str] = None,
    description: Optional[str] = None,
    latitude: Optional[float] = None,
    longitude: Optional[float] = None,
    category_ids: Optional[List[str]] = None,
    period: Optional[str] = None,
    find_item_id: Optional[str] = None,
    tag_item_ids: Optional[List[str]] = None,
    identification_help_requested: Optional[bool] = None,
) -> Optional[dict]:
    """Update mutable fields of a find. Returns None if find does not exist.

    Edits of the main find of a group (title, date, period, categories) are copied
    to the other members; a member cannot change those inherited fields itself.
    """
    conn = await get_db_connection()
    try:
        group_info = await conn.fetchrow(
            """
            SELECT f.group_id,
                   (f.group_id IS NOT NULL AND f.group_seq = (
                       SELECT MIN(g.group_seq) FROM finds g
                       WHERE g.group_id = f.group_id AND g.deleted = FALSE
                   )) AS is_main
            FROM finds f
            WHERE f.id = $1::uuid AND f.user_id = $2::uuid AND f.deleted = FALSE
            """,
            find_id,
            user_id,
        )
        if group_info is None:
            return None
        group_id = group_info["group_id"]
        is_group_main = bool(group_info["is_main"])
        if group_id is not None and not is_group_main:
            date = title = period = None
            category_ids = None

        set_parts: List[str] = []
        params: List[Any] = []

        if date is not None:
            params.append(date)
            set_parts.append(f"date = ${len(params)}")
            params.append(_period_for_date(date))
            set_parts.append(f"period = ${len(params)}")
        if title is not None:
            params.append(title)
            set_parts.append(f"title = ${len(params)}")
        if description is not None:
            params.append(description)
            set_parts.append(f"description = ${len(params)}")
        if latitude is not None:
            params.append(latitude)
            set_parts.append(f"latitude = ${len(params)}")
        if longitude is not None:
            params.append(longitude)
            set_parts.append(f"longitude = ${len(params)}")
        if period is not None and date is None:
            params.append(period)
            set_parts.append(f"period = ${len(params)}")
        if find_item_id is not None:
            params.append(find_item_id)
            set_parts.append(f"find_item_id = ${len(params)}::uuid")
        if identification_help_requested is not None:
            params.append(identification_help_requested)
            set_parts.append(f"identification_help_requested = ${len(params)}")

        if not set_parts and tag_item_ids is None and category_ids is None:
            return await get_find_by_id(find_id, user_id)

        if set_parts:
            set_parts.append("updated_at = now()")
        params.append(find_id)
        params.append(user_id)

        async def _write() -> Optional[Any]:
            if set_parts:
                query = f"""
                    UPDATE finds SET {', '.join(set_parts)}
                                WHERE id = ${len(params) - 1}::uuid
                                    AND user_id = ${len(params)}::uuid
                                    AND deleted = FALSE
                    RETURNING {_PRIVATE_FIND_COLUMNS}
                """
                updated = await conn.fetchrow(query, *params)
            else:
                updated = await conn.fetchrow(
                    f"""
                    SELECT {_PRIVATE_FIND_COLUMNS}
                    FROM finds
                    WHERE id = $1::uuid AND user_id = $2::uuid AND deleted = FALSE
                    """,
                    find_id,
                    user_id,
                )
            if updated is None:
                return None

            if tag_item_ids is not None:
                await _replace_find_tag_items(conn, updated["id"], tag_item_ids)
            if category_ids is not None:
                await _replace_find_categories(conn, updated["id"], category_ids)

            if group_id is not None and is_group_main:
                await conn.execute(
                    "UPDATE finds SET title = $2, date = $3, period = $4, updated_at = now() "
                    "WHERE group_id = $1::uuid AND id <> $5::uuid AND deleted = FALSE",
                    group_id,
                    updated["title"],
                    updated["date"],
                    updated["period"],
                    updated["id"],
                )
                if category_ids is not None:
                    members = await conn.fetch(
                        "SELECT id FROM finds WHERE group_id = $1::uuid "
                        "AND id <> $2::uuid AND deleted = FALSE",
                        group_id,
                        updated["id"],
                    )
                    for member in members:
                        await _replace_find_categories(conn, member["id"], category_ids)
            return updated

        if group_id is not None:
            async with conn.transaction():
                row = await _write()
        else:
            row = await _write()
        if row is None:
            return None

        fid = str(row["id"])
        group_counts = await _fetch_group_counts(conn, [row])
        images_by_id, comments_by_id = await _fetch_images_and_comments(conn, [row["id"]])
        like_data_by_find_id = await _fetch_like_data(conn, [row["id"]], user_id)
        tag_item_ids_by_find_id = await _fetch_find_tag_item_ids(conn, [row["id"]])
        category_slugs_by_find_id = await _fetch_find_category_slugs(conn, [row["id"]])
        nicknames_by_user_id = await _fetch_display_nicknames(conn, [row["user_id"]])
        item_titles_by_id = await _fetch_record_item_titles(
            conn, row, fid, tag_item_ids_by_find_id
        )
        return _build_find_record(
            row=row,
            fid=fid,
            nicknames_by_user_id=nicknames_by_user_id,
            images_by_id=images_by_id,
            comments_by_id=comments_by_id,
            tag_item_ids_by_find_id=tag_item_ids_by_find_id,
            category_slugs_by_find_id=category_slugs_by_find_id,
            item_titles_by_id=item_titles_by_id,
            include_location=True,
            like_data_by_find_id=like_data_by_find_id,
            group_counts_by_group_id=group_counts,
        )
    finally:
        await release_db_connection(conn)


async def delete_find(find_id: str, user_id: str) -> bool:
    """Soft-delete a find by ID. Returns True if an active row was deleted.

    Deleting a find from a group keeps the group consistent: the next lowest
    group_seq becomes the main find, and a group left with a single find is dissolved.
    """
    conn = await get_db_connection()
    try:
        group_id = await conn.fetchval(
            "SELECT group_id FROM finds WHERE id = $1::uuid AND user_id = $2::uuid "
            "AND deleted = FALSE",
            find_id,
            user_id,
        )
        if group_id is None:
            result = await conn.execute(
                "UPDATE finds SET deleted = TRUE, updated_at = now() "
                "WHERE id = $1::uuid AND user_id = $2::uuid AND deleted = FALSE",
                find_id,
                user_id,
            )
            return result == "UPDATE 1"

        async with conn.transaction():
            await conn.fetchrow(
                "SELECT id FROM find_groups WHERE id = $1::uuid FOR UPDATE", group_id
            )
            result = await conn.execute(
                "UPDATE finds SET deleted = TRUE, updated_at = now() "
                "WHERE id = $1::uuid AND user_id = $2::uuid AND deleted = FALSE",
                find_id,
                user_id,
            )
            if result != "UPDATE 1":
                return False
            remaining = await conn.fetchval(
                "SELECT COUNT(*) FROM finds "
                "WHERE group_id = $1::uuid AND deleted = FALSE",
                group_id,
            )
            if remaining <= 1:
                await _dissolve_group(conn, group_id)
        return True
    finally:
        await release_db_connection(conn)


async def user_has_role(user_id: str, role: str) -> bool:
    """Check whether a user has a global application role."""
    conn = await get_db_connection()
    try:
        has_role = await conn.fetchval(
            """
            SELECT EXISTS (
                SELECT 1 FROM user_roles
                WHERE user_id = $1::uuid AND role = $2
            )
            """,
            user_id,
            role,
        )
        return bool(has_role)
    finally:
        await release_db_connection(conn)


async def create_moderation_report(
    user_id: str, find_id: str, comment_id: Optional[str], reason: str,
) -> bool:
    conn = await get_db_connection()
    try:
        async with conn.transaction():
            find = await conn.fetchrow(
                "SELECT id FROM finds WHERE id = $1::uuid "
                "AND allow_public = TRUE AND deleted = FALSE FOR UPDATE",
                find_id,
            )
            if find is None:
                return False
            if comment_id is not None:
                comment = await conn.fetchrow(
                    "SELECT id FROM find_comments WHERE id = $1::uuid "
                    "AND find_id = $2::uuid AND deleted = FALSE FOR UPDATE",
                    comment_id, find_id,
                )
                if comment is None:
                    return False
            await conn.execute(
                "INSERT INTO moderation_reports"
                "(reporter_id, find_id, comment_id, reason) "
                "VALUES($1::uuid, $2::uuid, $3::uuid, $4)",
                user_id, find_id, comment_id, reason,
            )
            return True
    finally:
        await release_db_connection(conn)


async def list_moderation_reports(status: str, limit: int, offset: int) -> List[dict]:
    conn = await get_db_connection()
    try:
        rows = await conn.fetch(
            """
            SELECT r.id, r.reporter_id, r.find_id, r.comment_id, r.reason,
                   r.status, r.created_at, f.title, f.description,
                   f.user_id AS find_author, f.latitude, f.longitude,
                   c.text AS comment_text, c.user_id AS comment_author,
                   EXISTS (SELECT 1 FROM moderation_hidden_content h
                           WHERE h.restored_at IS NULL
                           AND ((r.comment_id IS NULL AND h.find_id = r.find_id)
                             OR h.comment_id = r.comment_id)) AS hidden
            FROM moderation_reports r
            JOIN finds f ON f.id = r.find_id
            LEFT JOIN find_comments c ON c.id = r.comment_id
            WHERE r.status = $1
            ORDER BY r.created_at DESC, r.id DESC
            LIMIT $2 OFFSET $3
            """,
            status, limit, offset,
        )
        images_by_find, _ = await _fetch_images_and_comments(
            conn, [row["find_id"] for row in rows],
        )
        return [
            {
                "id": str(row["id"]), "reporterId": str(row["reporter_id"]),
                "findId": str(row["find_id"]),
                "commentId": str(row["comment_id"]) if row["comment_id"] else None,
                "reason": row["reason"], "status": row["status"],
                "createdAt": row["created_at"], "title": row["title"],
                "description": row["description"],
                "findAuthor": str(row["find_author"]),
                "latitude": row["latitude"], "longitude": row["longitude"],
                "commentText": row["comment_text"],
                "commentAuthor": str(row["comment_author"]) if row["comment_author"] else None,
                "hidden": row["hidden"],
                "images": images_by_find.get(str(row["find_id"]), []),
            }
            for row in rows
        ]
    finally:
        await release_db_connection(conn)


async def moderate_content(
    admin_id: str, kind: str, content_id: str, action: str, reason: str,
) -> bool:
    conn = await get_db_connection()
    try:
        async with conn.transaction():
            if kind == "find":
                row = await conn.fetchrow(
                    "SELECT id, deleted FROM finds WHERE id = $1::uuid FOR UPDATE",
                    content_id,
                )
            else:
                row = await conn.fetchrow(
                    "SELECT id, deleted FROM find_comments WHERE id = $1::uuid FOR UPDATE",
                    content_id,
                )
            if row is None:
                return False
            hidden = await conn.fetchrow(
                "SELECT id FROM moderation_hidden_content WHERE restored_at IS NULL "
                "AND (($1 = 'find' AND find_id = $2::uuid) "
                "OR ($1 = 'comment' AND comment_id = $2::uuid)) FOR UPDATE",
                kind, content_id,
            )
            if action == "hide":
                if row["deleted"] or hidden is not None:
                    return False
                if kind == "find":
                    await conn.execute(
                        "UPDATE finds SET deleted = TRUE, updated_at = now() WHERE id = $1::uuid",
                        content_id,
                    )
                else:
                    await conn.execute(
                        "UPDATE find_comments SET deleted = TRUE, updated_at = now() WHERE id = $1::uuid",
                        content_id,
                    )
                await conn.execute(
                    "INSERT INTO moderation_hidden_content(find_id, comment_id) "
                    "VALUES($1::uuid, $2::uuid)",
                    content_id if kind == "find" else None,
                    content_id if kind == "comment" else None,
                )
            else:
                if hidden is None or not row["deleted"]:
                    return False
                if kind == "find":
                    await conn.execute(
                        "UPDATE finds SET deleted = FALSE, updated_at = now() WHERE id = $1::uuid",
                        content_id,
                    )
                else:
                    await conn.execute(
                        "UPDATE find_comments SET deleted = FALSE, updated_at = now() WHERE id = $1::uuid",
                        content_id,
                    )
                await conn.execute(
                    "UPDATE moderation_hidden_content SET restored_at = now() WHERE id = $1",
                    hidden["id"],
                )
            await conn.execute(
                "INSERT INTO moderation_audit(admin_id, action, find_id, comment_id, reason) "
                "VALUES($1::uuid, $2, $3::uuid, $4::uuid, $5)",
                admin_id, action, content_id if kind == "find" else None,
                content_id if kind == "comment" else None, reason,
            )
            return True
    finally:
        await release_db_connection(conn)


async def resolve_moderation_report(admin_id: str, report_id: str, reason: str) -> bool:
    conn = await get_db_connection()
    try:
        async with conn.transaction():
            row = await conn.fetchrow(
                "UPDATE moderation_reports SET status = 'resolved', "
                "resolved_at = now(), resolved_by = $1::uuid "
                "WHERE id = $2::uuid AND status = 'open' RETURNING id",
                admin_id, report_id,
            )
            if row is None:
                return False
            await conn.execute(
                "INSERT INTO moderation_audit(admin_id, action, report_id, reason) "
                "VALUES($1::uuid, 'resolve_report', $2::uuid, $3)",
                admin_id, report_id, reason,
            )
            return True
    finally:
        await release_db_connection(conn)


async def list_moderation_audit(limit: int, offset: int) -> List[dict]:
    conn = await get_db_connection()
    try:
        rows = await conn.fetch(
            "SELECT id, admin_id, action, find_id, comment_id, report_id, "
            "reason, created_at FROM moderation_audit "
            "ORDER BY created_at DESC, id DESC LIMIT $1 OFFSET $2",
            limit, offset,
        )
        return [
            {
                "id": str(row["id"]), "adminId": str(row["admin_id"]),
                "action": row["action"],
                "findId": str(row["find_id"]) if row["find_id"] else None,
                "commentId": str(row["comment_id"]) if row["comment_id"] else None,
                "reportId": str(row["report_id"]) if row["report_id"] else None,
                "reason": row["reason"], "createdAt": row["created_at"],
            }
            for row in rows
        ]
    finally:
        await release_db_connection(conn)


async def list_top_categories(language_code: str) -> List[dict]:
    """List top-level categories with localized labels."""
    conn = await get_db_connection()
    try:
        rows = await conn.fetch(
            """
            SELECT c.id, c.slug, c.icon_key, c.sort_order,
                   COALESCE(ct.label, c.slug) AS label
            FROM categories c
            LEFT JOIN category_translations ct
              ON ct.category_id = c.id
             AND ct.language_code = $1
            WHERE c.parent_category_id IS NULL
              AND c.is_active = TRUE
            ORDER BY c.sort_order ASC, c.slug ASC
            """,
            language_code,
        )
        return [
            {
                "id": str(r["id"]),
                "slug": r["slug"],
                "iconKey": r["icon_key"],
                "label": r["label"],
                "sortOrder": r["sort_order"],
            }
            for r in rows
        ]
    finally:
        await release_db_connection(conn)


async def list_category_items(
    user_id: str,
    language_code: str,
    top_category_slug: Optional[str] = None,
    q: Optional[str] = None,
    limit: int = 200,
    offset: int = 0,
) -> List[dict]:
    """List category items in one feed (admin + approved + own items)."""
    conn = await get_db_connection()
    try:
        sql = """
            SELECT ci.id,
                   ci.category_id,
                   ci.canonical_key,
                   ci.owner_type,
                   ci.visibility_state,
                   ci.approval_state,
                   ci.promoted_to_admin,
                   ci.image_url,
                   ci.created_by_user_id,
                   c.slug AS category_slug,
                   COALESCE(p.slug, c.slug) AS top_category_slug,
                   COALESCE(ct_top.label, COALESCE(p.slug, c.slug)) AS top_category_label,
                   COALESCE(cit.title, ci.canonical_key, c.slug) AS title,
                   cit.description_text
            FROM category_items ci
            JOIN categories c ON c.id = ci.category_id
            LEFT JOIN categories p ON p.id = c.parent_category_id
            LEFT JOIN category_item_translations cit
              ON cit.item_id = ci.id
             AND cit.language_code = $2
            LEFT JOIN category_translations ct_top
              ON ct_top.category_id = COALESCE(p.id, c.id)
             AND ct_top.language_code = $2
            WHERE ci.visibility_state = 'visible'
              AND (
                    ci.owner_type = 'admin'
                 OR ci.approval_state = 'approved'
                 OR ci.created_by_user_id = $1::uuid
              )
        """
        params: List[Any] = [user_id, language_code]

        if top_category_slug:
            sql += f" AND COALESCE(p.slug, c.slug) = ${len(params) + 1}"
            params.append(top_category_slug)

        if q:
            title_fold = sql_fold("COALESCE(cit.title, '')")
            sql += (
                f" AND (cit.search_tsv @@ websearch_to_tsquery('simple', ${len(params) + 1}) "
                f"OR {title_fold} LIKE ${len(params) + 2})"
            )
            params.append(q)
            params.append(f"%{strip_diacritics(q)}%")

        sql += f" ORDER BY COALESCE(p.slug, c.slug), cit.title NULLS LAST, ci.created_at DESC LIMIT ${len(params) + 1} OFFSET ${len(params) + 2}"
        params.append(limit)
        params.append(offset)

        rows = await conn.fetch(sql, *params)
        return [
            {
                "id": str(r["id"]),
                "categoryId": str(r["category_id"]),
                "categorySlug": r["category_slug"],
                "topCategorySlug": r["top_category_slug"],
                "topCategoryLabel": r["top_category_label"],
                "canonicalKey": r["canonical_key"],
                "title": r["title"],
                "descriptionText": r["description_text"],
                "imageUrl": r["image_url"],
                "ownerType": r["owner_type"],
                "approvalState": r["approval_state"],
                "promotedToAdmin": r["promoted_to_admin"],
                "createdByUserId": str(r["created_by_user_id"]),
            }
            for r in rows
        ]
    finally:
        await release_db_connection(conn)


def _canonicalize_item_title(title: str) -> str:
    """Normalize item title to a stable canonical key for deduplication."""
    normalized = re.sub(r"\s+", " ", title.strip().lower())
    normalized = re.sub(r"[^a-z0-9]+", "-", normalized)
    normalized = re.sub(r"-+", "-", normalized).strip("-")
    return normalized


async def create_category_item(
    user_id: str,
    language_code: str,
    top_category_slug: str,
    category_slug: str,
    title: str,
    description_text: Optional[str] = None,
) -> dict:
    """Create a user-owned category item or return an already-visible canonical match."""
    normalized_title = title.strip()
    if len(normalized_title) < 2:
        raise ValueError("category_item_error_title_too_short")

    canonical_key = _canonicalize_item_title(normalized_title)
    if not canonical_key:
        raise ValueError("category_item_error_title_invalid")

    normalized_description = description_text.strip() if isinstance(description_text, str) else None

    conn = await get_db_connection()
    try:
        existing = await conn.fetchrow(
            """
            WITH target_category AS (
                SELECT c.id AS category_id
                FROM categories c
                LEFT JOIN categories p ON p.id = c.parent_category_id
                WHERE c.slug = $1
                  AND COALESCE(p.slug, c.slug) = $2
                LIMIT 1
            )
            SELECT ci.id,
                   ci.category_id,
                   c.slug AS category_slug,
                   COALESCE(p.slug, c.slug) AS top_category_slug,
                   COALESCE(ct_top.label, COALESCE(p.slug, c.slug)) AS top_category_label,
                   ci.canonical_key,
                   COALESCE(cit.title, ci.canonical_key, c.slug) AS title,
                   cit.description_text,
                   ci.image_url,
                   ci.owner_type,
                   ci.approval_state,
                   ci.promoted_to_admin,
                   ci.created_by_user_id
            FROM category_items ci
            JOIN target_category tc ON tc.category_id = ci.category_id
            JOIN categories c ON c.id = ci.category_id
            LEFT JOIN categories p ON p.id = c.parent_category_id
            LEFT JOIN category_item_translations cit
              ON cit.item_id = ci.id
             AND cit.language_code = $5
            LEFT JOIN category_translations ct_top
              ON ct_top.category_id = COALESCE(p.id, c.id)
             AND ct_top.language_code = $5
            WHERE ci.canonical_key = $3
              AND ci.visibility_state = 'visible'
              AND (
                    ci.owner_type = 'admin'
                 OR ci.approval_state = 'approved'
                 OR ci.created_by_user_id = $4::uuid
              )
            ORDER BY (ci.owner_type = 'admin') DESC,
                     (ci.created_by_user_id = $4::uuid) DESC,
                     ci.id
            LIMIT 1
            """,
            category_slug,
            top_category_slug,
            canonical_key,
            user_id,
            language_code,
        )
        if existing is not None:
            return {
                "id": str(existing["id"]),
                "categoryId": str(existing["category_id"]),
                "categorySlug": existing["category_slug"],
                "topCategorySlug": existing["top_category_slug"],
                "topCategoryLabel": existing["top_category_label"],
                "canonicalKey": existing["canonical_key"],
                "title": existing["title"],
                "descriptionText": existing["description_text"],
                "imageUrl": existing["image_url"],
                "ownerType": existing["owner_type"],
                "approvalState": existing["approval_state"],
                "promotedToAdmin": existing["promoted_to_admin"],
                "createdByUserId": str(existing["created_by_user_id"]),
            }

        inserted = await conn.fetchrow(
            """
            WITH target_category AS (
                SELECT c.id AS category_id
                FROM categories c
                LEFT JOIN categories p ON p.id = c.parent_category_id
                WHERE c.slug = $1
                  AND COALESCE(p.slug, c.slug) = $2
                LIMIT 1
            ), upserted AS (
                INSERT INTO category_items (
                    category_id,
                    canonical_key,
                    created_by_user_id,
                    owner_type,
                    visibility_state,
                    approval_state
                )
                SELECT tc.category_id, $3, $4::uuid,
                       'user', 'visible', 'none'
                FROM target_category tc
                ON CONFLICT (category_id, canonical_key, created_by_user_id)
                    WHERE canonical_key IS NOT NULL AND owner_type = 'user'
                DO UPDATE SET canonical_key = EXCLUDED.canonical_key
                    WHERE category_items.visibility_state = 'visible'
                RETURNING id, category_id
            ), inserted_translation AS (
                INSERT INTO category_item_translations
                    (item_id, language_code, title, description_text)
                SELECT id, $5, $6, $7 FROM upserted
                ON CONFLICT (item_id, language_code) DO NOTHING
            )
            SELECT upserted.id, tc.category_id
            FROM target_category tc
            LEFT JOIN upserted ON upserted.category_id = tc.category_id
            """,
            category_slug,
            top_category_slug,
            canonical_key,
            user_id,
            language_code,
            normalized_title,
            normalized_description,
        )

        if inserted is None:
            raise ValueError("category_item_error_invalid_category")
        if inserted["id"] is None:
            raise ValueError("category_item_error_duplicate_inaccessible")

        row = await conn.fetchrow(
            """
            SELECT ci.id,
                   ci.category_id,
                   c.slug AS category_slug,
                   COALESCE(p.slug, c.slug) AS top_category_slug,
                   COALESCE(ct_top.label, COALESCE(p.slug, c.slug)) AS top_category_label,
                   ci.canonical_key,
                   COALESCE(cit.title, ci.canonical_key, c.slug) AS title,
                   cit.description_text,
                   ci.image_url,
                   ci.owner_type,
                   ci.approval_state,
                   ci.promoted_to_admin,
                   ci.created_by_user_id
            FROM category_items ci
            JOIN categories c ON c.id = ci.category_id
            LEFT JOIN categories p ON p.id = c.parent_category_id
            LEFT JOIN category_item_translations cit
              ON cit.item_id = ci.id
             AND cit.language_code = $2
            LEFT JOIN category_translations ct_top
              ON ct_top.category_id = COALESCE(p.id, c.id)
             AND ct_top.language_code = $2
            WHERE ci.id = $1::uuid
            LIMIT 1
            """,
            inserted["id"],
            language_code,
        )

        if row is None:
            raise ValueError("category_item_error_invalid_category")

        return {
            "id": str(row["id"]),
            "categoryId": str(row["category_id"]),
            "categorySlug": row["category_slug"],
            "topCategorySlug": row["top_category_slug"],
            "topCategoryLabel": row["top_category_label"],
            "canonicalKey": row["canonical_key"],
            "title": row["title"],
            "descriptionText": row["description_text"],
            "imageUrl": row["image_url"],
            "ownerType": row["owner_type"],
            "approvalState": row["approval_state"],
            "promotedToAdmin": row["promoted_to_admin"],
            "createdByUserId": str(row["created_by_user_id"]),
        }
    finally:
        await release_db_connection(conn)


async def resolve_item_context(
    user_id: str,
    item_id: str,
    language_code: str,
) -> Optional[dict]:
    """Validate item visibility and return top/category context for find creation."""
    conn = await get_db_connection()
    try:
        row = await conn.fetchrow(
            """
            SELECT ci.id,
                   ci.canonical_key,
                   c.slug AS category_slug,
                   COALESCE(p.slug, c.slug) AS top_category_slug,
                   COALESCE(p.id, c.id) AS category_id,
                   COALESCE(cit.title, ci.canonical_key, c.slug) AS item_title
            FROM category_items ci
            JOIN categories c ON c.id = ci.category_id
            LEFT JOIN categories p ON p.id = c.parent_category_id
            LEFT JOIN category_item_translations cit
              ON cit.item_id = ci.id
             AND cit.language_code = $3
            WHERE ci.id = $2::uuid
              AND ci.visibility_state = 'visible'
              AND (
                    ci.owner_type = 'admin'
                 OR ci.approval_state = 'approved'
                 OR ci.created_by_user_id = $1::uuid
              )
            LIMIT 1
            """,
            user_id,
            item_id,
            language_code,
        )
        if row is None:
            return None

        item_key = row["canonical_key"] or str(row["id"])
        return {
            "itemId": str(row["id"]),
            "topCategorySlug": row["top_category_slug"],
            "categorySlug": row["category_slug"],
            "categoryId": str(row["category_id"]),
            "itemTitle": row["item_title"],
            "categoryPath": [[row["top_category_slug"], row["category_slug"], item_key]],
        }
    finally:
        await release_db_connection(conn)
