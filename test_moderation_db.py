"""Moderation integration tests using an explicitly configured isolated database."""

import os
from pathlib import Path
from uuid import uuid4

import asyncpg
import pytest

import queries


@pytest.mark.asyncio
async def test_reports_hide_restore_and_audit_in_one_transaction(monkeypatch):
    database_url = os.environ.get("FORAGO_TEST_DATABASE_URL")
    if not database_url:
        pytest.skip("Set FORAGO_TEST_DATABASE_URL to an isolated database")

    schema = f"test_moderation_{uuid4().hex}"
    admin = await asyncpg.connect(database_url)
    await admin.execute(f'CREATE SCHEMA "{schema}"')
    pool = None
    try:
        pool = await asyncpg.create_pool(
            database_url, min_size=1, max_size=3,
            server_settings={"search_path": schema},
        )
        async with pool.acquire() as conn:
            await conn.execute("""
                CREATE TABLE finds (
                    id uuid PRIMARY KEY, user_id uuid NOT NULL,
                    title text, description text, latitude double precision NOT NULL,
                    longitude double precision NOT NULL, allow_public boolean NOT NULL,
                    date timestamptz NOT NULL DEFAULT now(),
                    cluster_hash text NOT NULL DEFAULT '181_70',
                    period text, find_item_id uuid,
                    identification_help_requested boolean NOT NULL DEFAULT false,
                    created_at timestamptz NOT NULL DEFAULT now(),
                    group_id uuid, group_seq integer, captured_at timestamptz,
                    deleted boolean NOT NULL DEFAULT false,
                    updated_at timestamptz NOT NULL DEFAULT now()
                );
                CREATE TABLE find_comments (
                    id uuid PRIMARY KEY, find_id uuid NOT NULL REFERENCES finds(id),
                    user_id uuid NOT NULL, text text NOT NULL,
                    is_misidentification_report boolean NOT NULL DEFAULT false,
                    deleted boolean NOT NULL DEFAULT false,
                    created_at timestamptz NOT NULL DEFAULT now(),
                    updated_at timestamptz NOT NULL DEFAULT now()
                );
                CREATE TABLE find_images (
                    id uuid PRIMARY KEY, find_id uuid, thumbnail_url text,
                    full_url text, storage_ref text, deleted boolean NOT NULL DEFAULT false
                );
                CREATE TABLE profiles (id uuid PRIMARY KEY, display_nickname text);
                CREATE TABLE find_shares (
                    token_hash text NOT NULL, find_id uuid, group_id uuid,
                    owner_user_id uuid NOT NULL
                );
            """)
            migration = Path(__file__).parent / "migrations" / "029_create_moderation.sql"
            await conn.execute(migration.read_text(encoding="utf-8"))
            owner, reporter, moderator, find_id, comment_id = (uuid4() for _ in range(5))
            await conn.execute(
                "INSERT INTO finds(id, user_id, latitude, longitude, allow_public) "
                "VALUES($1, $2, 48, 17, true)", find_id, owner,
            )
            await conn.execute(
                "INSERT INTO find_comments(id, find_id, user_id, text) "
                "VALUES($1, $2, $3, 'comment')", comment_id, find_id, owner,
            )
            await conn.execute(
                "INSERT INTO find_shares(token_hash, find_id, owner_user_id) "
                "VALUES('token', $1, $2)", find_id, owner,
            )

        async def acquire():
            return await pool.acquire()

        async def release(conn):
            await pool.release(conn)

        monkeypatch.setattr(queries, "get_db_connection", acquire)
        monkeypatch.setattr(queries, "release_db_connection", release)

        assert await queries.create_moderation_report(
            str(reporter), str(find_id), str(comment_id), "spam",
        )
        with pytest.raises(asyncpg.UniqueViolationError):
            await queries.create_moderation_report(
                str(reporter), str(find_id), str(comment_id), "again",
            )
        reports = await queries.list_moderation_reports("open", 50, 0)
        assert len(reports) == 1
        assert reports[0]["commentText"] == "comment"
        assert reports[0]["latitude"] == 48
        assert await queries.moderate_content(
            str(moderator), "comment", str(comment_id), "hide", "spam",
        )
        async with pool.acquire() as conn:
            _, comments = await queries._fetch_images_and_comments(conn, [find_id])
            assert comments == {}
        assert not await queries.create_moderation_report(
            str(reporter), str(find_id), str(comment_id), "hidden",
        )
        assert (await queries.list_moderation_reports("open", 50, 0))[0]["hidden"]
        assert await queries.moderate_content(
            str(moderator), "comment", str(comment_id), "restore", "mistake",
        )
        async with pool.acquire() as conn:
            _, comments = await queries._fetch_images_and_comments(conn, [find_id])
            assert comments[str(find_id)][0]["text"] == "comment"
        assert not await queries.moderate_content(
            str(moderator), "comment", str(comment_id), "restore", "again",
        )
        assert await queries.resolve_moderation_report(
            str(moderator), reports[0]["id"], "done",
        )
        assert await queries.moderate_content(
            str(moderator), "find", str(find_id), "hide", "spam",
        )
        assert not await queries.create_moderation_report(
            str(reporter), str(find_id), None, "hidden",
        )
        assert await queries.query_public_finds(find_id=str(find_id)) == []
        assert await queries.query_private_finds(str(owner)) == []
        assert await queries.get_find_by_id(str(find_id), str(owner)) is None
        assert await queries.get_find_group_members(str(find_id), str(owner)) is None
        assert await queries.resolve_find_share("token", str(reporter)) is None
        assert await queries.moderate_content(
            str(moderator), "find", str(find_id), "restore", "mistake",
        )
        audit = await queries.list_moderation_audit(50, 0)
        assert len(audit) == 5
        assert audit[0]["action"] == "restore"
        assert audit[0]["adminId"] == str(moderator)
        async with pool.acquire() as conn:
            assert await conn.fetchval(
                "SELECT COUNT(*) FROM moderation_audit",
            ) == 5
            assert not await conn.fetchval(
                "SELECT deleted FROM finds WHERE id = $1", find_id,
            )
            await conn.execute(
                "UPDATE finds SET deleted = TRUE WHERE id = $1", find_id,
            )
        assert not await queries.moderate_content(
            str(moderator), "find", str(find_id), "restore", "user deleted",
        )
    finally:
        if pool:
            await pool.close()
        await admin.execute(f'DROP SCHEMA "{schema}" CASCADE')
        await admin.close()
