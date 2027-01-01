import importlib
import os
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from fastapi.testclient import TestClient
from jose import jwt


# Force mock mode for test runs to avoid DB dependency in CI/local smoke checks.
os.environ["DATA_SOURCE_MODE"] = "mock"
os.environ["ENVIRONMENT"] = "development"
os.environ["JWT_SECRET_KEY"] = "test-secret-key"
os.environ["JWT_ALGORITHMS"] = "HS256"

sys.modules.pop("config", None)
sys.modules.pop("main", None)

main = importlib.import_module("main")
client = TestClient(main.app)


def auth_headers(user_id: str = "00000000-0000-0000-0000-000000000001"):
    token = jwt.encode({"sub": user_id}, os.environ["JWT_SECRET_KEY"], algorithm="HS256")
    return {"Authorization": f"Bearer {token}"}


def test_health_endpoint_returns_ok():
    response = client.get("/api/health")

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "ok"
    assert payload["dataSourceMode"] == "mock"


def test_fetch_rejects_synthetic_tag_item_ids_before_database_query(monkeypatch):
    monkeypatch.setattr(main, "settings", SimpleNamespace(data_source_mode="db"))

    response = client.get(
        "/api/finds/public",
        params={"tagItemIds": ["unknown-wildlife"]},
    )

    assert response.status_code == 400, response.text
    assert response.json()["error"] == "Invalid category item ID; expected a UUID."


def test_create_find_rejects_invalid_period():
    response = client.post(
        "/api/finds",
        headers=auth_headers(),
        json={
            "date": "2026-03-25T10:00:00Z",
            "categoryPaths": [["nature", "forest"]],
            "description": "Smoke test record",
            "location": {"latitude": 48.14, "longitude": 17.11},
            "clusterHash": "48.14_17.11",
            "tagItemIds": ["unknown-mushrooms"],
            "period": "INVALID_PERIOD",
        },
    )

    assert response.status_code == 422


def test_create_and_update_can_set_or_clear_identification_help_request():
    response = client.post(
        "/api/finds",
        headers=auth_headers(),
        json={
            "date": "2026-03-25T10:00:00Z",
            "categoryPaths": [["mushrooms"]],
            "description": "Help identify this find",
            "location": {"latitude": 48.14, "longitude": 17.11},
            "clusterHash": "48.14_17.11",
            "identificationHelpRequested": True,
        },
    )

    assert response.status_code == 201, response.text
    record = response.json()
    assert record["identificationHelpRequested"] is True

    updated = client.put(
        f"/api/finds/{record['id']}",
        headers=auth_headers(),
        json={"identificationHelpRequested": False},
    )

    assert updated.status_code == 200, updated.text
    assert updated.json()["identificationHelpRequested"] is False


def test_private_endpoint_requires_authentication():
    response = client.get("/api/finds/private")
    assert response.status_code == 401


def test_message_endpoints_require_authentication():
    assert client.get("/api/messages/conversations").status_code == 401
    assert client.get("/api/messages/unread-count").status_code == 401
    assert client.post(
        "/api/messages/conversations",
        json={
            "recipientUserId": "00000000-0000-0000-0000-000000000002",
            "text": "Hi",
        },
    ).status_code == 401


def test_moderation_admin_endpoints_require_server_verified_role(monkeypatch):
    monkeypatch.setattr(main, "settings", SimpleNamespace(data_source_mode="db"))
    monkeypatch.setattr(main, "user_has_role", AsyncMock(return_value=False))
    load = AsyncMock()
    audit = AsyncMock()
    act = AsyncMock()
    resolve = AsyncMock()
    monkeypatch.setattr(main, "list_moderation_reports", load)
    monkeypatch.setattr(main, "list_moderation_audit", audit)
    monkeypatch.setattr(main, "moderate_content", act)
    monkeypatch.setattr(main, "resolve_moderation_report", resolve)
    item = "00000000-0000-0000-0000-000000000002"
    assert client.get("/api/admin/reports").status_code == 401
    assert client.get("/api/admin/reports", headers=auth_headers()).status_code == 403
    assert client.get("/api/admin/audit", headers=auth_headers()).status_code == 403
    assert client.post(
        f"/api/admin/content/find/{item}/hide",
        headers=auth_headers(), json={"reason": "reason"},
    ).status_code == 403
    assert client.post(
        f"/api/admin/reports/{item}/resolve",
        headers=auth_headers(), json={"reason": "reason"},
    ).status_code == 403
    load.assert_not_awaited()
    audit.assert_not_awaited()
    act.assert_not_awaited()
    resolve.assert_not_awaited()


def test_reporting_and_moderation_contract(monkeypatch):
    monkeypatch.setattr(main, "settings", SimpleNamespace(data_source_mode="db"))
    monkeypatch.setattr(main, "user_has_role", AsyncMock(return_value=True))
    report = AsyncMock(return_value=True)
    action = AsyncMock(return_value=True)
    monkeypatch.setattr(main, "create_moderation_report", report)
    monkeypatch.setattr(main, "moderate_content", action)
    find_id = "00000000-0000-0000-0000-000000000002"
    comment_id = "00000000-0000-0000-0000-000000000003"
    response = client.post(
        "/api/reports", headers=auth_headers(),
        json={"findId": find_id, "commentId": comment_id, "reason": "  spam  "},
    )
    assert response.status_code == 201
    report.assert_awaited_once_with(
        "00000000-0000-0000-0000-000000000001", find_id, comment_id, "spam",
    )
    assert client.post(
        f"/api/admin/content/comment/{comment_id}/hide",
        headers=auth_headers(), json={"reason": " spam "},
    ).status_code == 204
    action.assert_awaited_once_with(
        "00000000-0000-0000-0000-000000000001",
        "comment", comment_id, "hide", "spam",
    )
    assert client.post(
        "/api/reports", headers=auth_headers(),
        json={"findId": find_id, "reason": "  "},
    ).status_code == 422


def test_admin_audit_response_is_role_protected_and_paginated(monkeypatch):
    monkeypatch.setattr(main, "settings", SimpleNamespace(data_source_mode="db"))
    monkeypatch.setattr(main, "user_has_role", AsyncMock(return_value=True))
    audit = AsyncMock(return_value=[{
        "id": "00000000-0000-0000-0000-000000000003",
        "adminId": "00000000-0000-0000-0000-000000000001",
        "action": "hide",
        "findId": "00000000-0000-0000-0000-000000000002",
        "commentId": None,
        "reportId": None,
        "reason": "spam",
        "createdAt": "2027-01-01T10:00:00Z",
    }])
    monkeypatch.setattr(main, "list_moderation_audit", audit)
    response = client.get(
        "/api/admin/audit?limit=10&offset=2", headers=auth_headers(),
    )
    assert response.status_code == 200
    assert response.json()[0]["action"] == "hide"
    audit.assert_awaited_once_with(10, 2)


def test_active_variant_endpoint_is_removed():
    assert client.get(
        "/api/variants/active",
        headers=auth_headers(),
    ).status_code == 404


def test_admin_messaging_requires_server_verified_admin_role(monkeypatch):
    monkeypatch.setattr(main, "settings", SimpleNamespace(data_source_mode="db"))
    monkeypatch.setattr(
        main,
        "user_has_role",
        AsyncMock(return_value=False),
    )
    search = AsyncMock(return_value=[])
    create = AsyncMock(return_value="conversation-id")
    monkeypatch.setattr(main, "search_message_recipients", search)
    monkeypatch.setattr(main, "create_message_conversation", create)
    headers = auth_headers()

    search_response = client.get(
        "/api/messages/admin/recipients?q=person",
        headers=headers,
    )
    create_response = client.post(
        "/api/messages/admin/conversations",
        headers=headers,
        json={
            "recipientUserId": "00000000-0000-0000-0000-000000000002",
            "text": "Hello",
        },
    )

    assert search_response.status_code == 403
    assert create_response.status_code == 403
    search.assert_not_awaited()
    create.assert_not_awaited()


def test_admin_can_start_admin_conversation_and_message_is_trimmed(monkeypatch):
    user_id = "00000000-0000-0000-0000-000000000001"
    recipient_id = "00000000-0000-0000-0000-000000000002"
    monkeypatch.setattr(main, "settings", SimpleNamespace(data_source_mode="db"))
    monkeypatch.setattr(
        main,
        "user_has_role",
        AsyncMock(return_value=True),
    )
    create = AsyncMock(return_value="00000000-0000-0000-0000-000000000003")
    monkeypatch.setattr(main, "create_message_conversation", create)

    response = client.post(
        "/api/messages/admin/conversations",
        headers=auth_headers(user_id),
        json={"recipientUserId": recipient_id, "text": "  Hello there  "},
    )

    assert response.status_code == 201
    assert response.json()["conversationId"] == "00000000-0000-0000-0000-000000000003"
    create.assert_awaited_once_with(
        user_id=user_id,
        recipient_user_id=recipient_id,
        text="Hello there",
        conversation_type="admin",
    )


def test_message_text_cannot_exceed_limit():
    response = client.post(
        "/api/messages/conversations",
        headers=auth_headers(),
        json={
            "recipientUserId": "00000000-0000-0000-0000-000000000002",
            "text": "x" * (main.MAX_MESSAGE_LENGTH + 1),
        },
    )
    assert response.status_code == 422


def test_share_endpoints_require_authentication():
    find_id = "00000000-0000-0000-0000-000000000001"
    assert client.post("/api/shares/resolve", json={"token": "secret"}).status_code == 401
    assert client.post(f"/api/finds/{find_id}/shares", json={"scope": "find"}).status_code == 401
    assert client.delete(f"/api/finds/{find_id}/shares?scope=group").status_code == 401


def test_single_public_find_requires_auth_and_never_returns_location(monkeypatch):
    find_id = "00000000-0000-0000-0000-000000000003"
    viewer = "00000000-0000-0000-0000-000000000002"
    path = f"/api/finds/public/{find_id}"
    assert client.get(path).status_code == 401
    monkeypatch.setattr(main, "settings", SimpleNamespace(data_source_mode="db"))
    query = AsyncMock(return_value=[{
        "id": find_id, "userId": viewer, "date": "2026-01-01T00:00:00Z",
        "categoryPaths": [], "description": "Test",
        "clusterHash": "48.14_17.11#center_48.14_17.11",
        "location": {"latitude": 48.1, "longitude": 17.1},
    }])
    monkeypatch.setattr(main, "query_public_finds", query)

    response = client.get(path, headers=auth_headers(viewer))
    assert response.status_code == 200
    assert response.json()["id"] == find_id
    assert "location" not in response.json()
    assert response.json()["clusterHash"] == "178_63"
    assert response.headers["cache-control"] == "no-store"
    query.assert_awaited_once_with(find_id=find_id, current_user_id=viewer)

    query.return_value[0]["clusterHash"] = "not-a-cluster"
    assert client.get(path, headers=auth_headers(viewer)).status_code == 500
    query.return_value = []
    assert client.get(path, headers=auth_headers(viewer)).status_code == 404


def test_share_creation_stores_hash_and_revoke_is_owner_scoped(monkeypatch):
    import hashlib

    find_id = "00000000-0000-0000-0000-000000000001"
    user_id = "00000000-0000-0000-0000-000000000002"
    monkeypatch.setattr(main, "settings", SimpleNamespace(data_source_mode="db"))
    create = AsyncMock(return_value=True)
    revoke = AsyncMock(return_value=True)
    monkeypatch.setattr(main, "create_find_share", create)
    monkeypatch.setattr(main, "revoke_find_shares", revoke)

    response = client.post(
        f"/api/finds/{find_id}/shares", json={"scope": "group"}, headers=auth_headers(user_id)
    )
    assert response.status_code == 201
    token = response.json()["token"]
    create.assert_awaited_once_with(find_id, user_id, "group", hashlib.sha256(token.encode()).hexdigest())
    assert response.headers["cache-control"] == "no-store"

    response = client.delete(
        f"/api/finds/{find_id}/shares?scope=group", headers=auth_headers(user_id)
    )
    assert response.status_code == 204
    revoke.assert_awaited_once_with(find_id, user_id, "group")


def test_resolve_share_returns_all_exact_locations_or_404(monkeypatch):
    import hashlib

    owner = "00000000-0000-0000-0000-000000000001"
    viewer = "00000000-0000-0000-0000-000000000002"
    records = [
        {
            "id": f"00000000-0000-0000-0000-00000000000{i}",
            "userId": owner, "date": "2026-01-01T00:00:00Z",
            "categoryPaths": [], "description": "", "clusterHash": "1_1",
            "location": {"latitude": 48 + i, "longitude": 17},
        }
        for i in (3, 4)
    ]
    monkeypatch.setattr(main, "settings", SimpleNamespace(data_source_mode="db"))
    resolve = AsyncMock(return_value=records)
    monkeypatch.setattr(main, "resolve_find_share", resolve)
    response = client.post("/api/shares/resolve", json={"token": "secret"}, headers=auth_headers(viewer))
    assert response.status_code == 200
    assert [r["location"]["latitude"] for r in response.json()] == [51, 52]
    resolve.assert_awaited_once_with(hashlib.sha256(b"secret").hexdigest(), viewer)
    assert response.headers["cache-control"] == "no-store"

    resolve.return_value = None
    assert client.post("/api/shares/resolve", json={"token": "revoked"}, headers=auth_headers(viewer)).status_code == 404


def test_non_owner_cannot_create_or_revoke_share(monkeypatch):
    find_id = "00000000-0000-0000-0000-000000000001"
    monkeypatch.setattr(main, "settings", SimpleNamespace(data_source_mode="db"))
    monkeypatch.setattr(main, "create_find_share", AsyncMock(return_value=False))
    monkeypatch.setattr(main, "revoke_find_shares", AsyncMock(return_value=False))
    assert client.post(
        f"/api/finds/{find_id}/shares", json={"scope": "find"}, headers=auth_headers()
    ).status_code == 404
    assert client.delete(
        f"/api/finds/{find_id}/shares?scope=find", headers=auth_headers()
    ).status_code == 404


def test_comment_report_flag_defaults_to_false():
    request = main.CreateCommentRequest(text="Useful note")
    assert request.isMisidentificationReport is False


def test_delete_comment_requires_authentication():
    response = client.delete(
        "/api/finds/00000000-0000-0000-0000-000000000001/comments/"
        "00000000-0000-0000-0000-000000000002",
    )

    assert response.status_code == 401


def test_delete_comment_calls_soft_delete_query(monkeypatch):
    find_id = "00000000-0000-0000-0000-000000000001"
    comment_id = "00000000-0000-0000-0000-000000000002"
    user_id = "00000000-0000-0000-0000-000000000003"
    monkeypatch.setattr(main, "settings", SimpleNamespace(data_source_mode="db"))
    delete_comment = AsyncMock(return_value=True)
    monkeypatch.setattr(main, "delete_find_comment", delete_comment)

    response = client.delete(
        f"/api/finds/{find_id}/comments/{comment_id}",
        headers=auth_headers(user_id),
    )

    assert response.status_code == 204
    delete_comment.assert_awaited_once_with(
        find_id=find_id,
        comment_id=comment_id,
        user_id=user_id,
    )


def test_delete_comment_returns_not_found_without_permission(monkeypatch):
    monkeypatch.setattr(main, "settings", SimpleNamespace(data_source_mode="db"))
    monkeypatch.setattr(main, "delete_find_comment", AsyncMock(return_value=False))

    response = client.delete(
        "/api/finds/00000000-0000-0000-0000-000000000001/comments/"
        "00000000-0000-0000-0000-000000000002",
        headers=auth_headers(),
    )

    assert response.status_code == 404


def test_delete_image_soft_deletes_and_purges_r2(monkeypatch):
    find_id = "00000000-0000-0000-0000-000000000001"
    image_id = "00000000-0000-0000-0000-000000000002"
    user_id = "00000000-0000-0000-0000-000000000003"
    monkeypatch.setattr(main, "settings", SimpleNamespace(data_source_mode="db"))
    monkeypatch.setattr(main, "is_r2_configured", lambda: True)
    soft_delete = AsyncMock(return_value={"storageRef": f"finds/{user_id}/{find_id}/img"})
    delete_objects = MagicMock()
    monkeypatch.setattr(main, "soft_delete_find_image", soft_delete)
    monkeypatch.setattr(main, "delete_find_image_objects", delete_objects)

    response = client.delete(
        f"/api/finds/{find_id}/images/{image_id}",
        headers=auth_headers(user_id),
    )

    assert response.status_code == 204
    soft_delete.assert_awaited_once_with(
        find_id=find_id,
        image_id=image_id,
        user_id=user_id,
    )
    delete_objects.assert_called_once_with(
        user_id=user_id,
        find_id=find_id,
        storage_ref=f"finds/{user_id}/{find_id}/img",
    )


def test_presign_rejects_adding_more_than_three_find_images(monkeypatch):
    find_id = "00000000-0000-0000-0000-000000000001"
    user_id = "00000000-0000-0000-0000-000000000002"
    monkeypatch.setattr(main, "settings", SimpleNamespace(data_source_mode="db"))
    monkeypatch.setattr(
        main,
        "get_find_by_id",
        AsyncMock(return_value={"images": [{}, {}]}),
    )
    create_plans = MagicMock()
    monkeypatch.setattr(main, "generate_find_image_upload_plans", create_plans)

    response = client.post(
        f"/api/finds/{find_id}/images/presign",
        headers=auth_headers(user_id),
        json={"imageIds": ["image-3", "image-4"]},
    )

    assert response.status_code == 400
    create_plans.assert_not_called()


def test_attach_rejects_image_objects_over_ten_megabytes(monkeypatch):
    find_id = "00000000-0000-0000-0000-000000000001"
    user_id = "00000000-0000-0000-0000-000000000002"
    monkeypatch.setattr(main, "settings", SimpleNamespace(data_source_mode="db"))
    monkeypatch.setattr(main, "is_r2_configured", lambda: True)
    monkeypatch.setattr(
        main,
        "get_find_by_id",
        AsyncMock(return_value={"images": []}),
    )
    monkeypatch.setattr(
        main,
        "get_find_image_object_sizes",
        MagicMock(
            return_value={
                "thumbnail": 1024,
                "full": main.MAX_FIND_IMAGE_SIZE_BYTES + 1,
            }
        ),
    )
    insert_images = AsyncMock()
    monkeypatch.setattr(main, "insert_find_images", insert_images)

    response = client.post(
        f"/api/finds/{find_id}/images",
        headers=auth_headers(user_id),
        json={
            "images": [
                {
                    "thumbnailUrl": "https://example.test/thumb.jpg",
                    "fullUrl": "https://example.test/full.jpg",
                    "storageRef": f"finds/{user_id}/{find_id}/image-1",
                }
            ]
        },
    )

    assert response.status_code == 413
    insert_images.assert_not_awaited()


def test_public_records_accept_optional_auth_for_like_state(monkeypatch):
    user_id = "00000000-0000-0000-0000-000000000666"
    monkeypatch.setattr(main, "settings", SimpleNamespace(data_source_mode="db"))
    query = AsyncMock(return_value=[])
    monkeypatch.setattr(main, "query_public_finds", query)

    response = client.get("/api/finds/public", headers=auth_headers(user_id))

    assert response.status_code == 200
    assert query.await_args.kwargs["current_user_id"] == user_id


def test_like_endpoint_returns_current_like_state(monkeypatch):
    monkeypatch.setattr(main, "settings", SimpleNamespace(data_source_mode="db"))
    set_like = AsyncMock(return_value={"likeCount": 2, "likedByMe": True})
    monkeypatch.setattr(main, "set_find_like", set_like)

    response = client.put(
        "/api/finds/find-1/like",
        headers=auth_headers(),
    )

    assert response.status_code == 200
    assert response.json() == {"likeCount": 2, "likedByMe": True}


def test_duplicate_misidentification_report_returns_conflict(monkeypatch):
    monkeypatch.setattr(main, "settings", SimpleNamespace(data_source_mode="db"))
    monkeypatch.setattr(
        main,
        "insert_find_comment",
        AsyncMock(side_effect=ValueError("misidentification_already_reported")),
    )

    response = client.post(
        "/api/finds/find-1/comments",
        headers=auth_headers(),
        json={
            "text": "Wrong identification",
            "isMisidentificationReport": True,
        },
    )

    assert response.status_code == 409


GROUP_FIND_ID = "00000000-0000-0000-0000-0000000000f1"


def test_add_member_endpoint_passes_anchor_and_allows_optional_species(monkeypatch):
    monkeypatch.setattr(main, "settings", SimpleNamespace(data_source_mode="db"))
    monkeypatch.setattr(main, "get_find_owner", AsyncMock(return_value=None))
    insert = AsyncMock(return_value={
        "id": "00000000-0000-0000-0000-0000000000f2",
        "userId": "00000000-0000-0000-0000-000000000001",
        "date": "2026-03-25T10:00:00Z",
        "categoryPaths": [],
        "description": "",
        "clusterHash": "48_17",
        "location": {"latitude": 48.1, "longitude": 17.1},
        "groupId": "00000000-0000-0000-0000-0000000000aa",
        "groupSeq": 2,
        "groupCount": 2,
    })
    monkeypatch.setattr(main, "insert_find", insert)
    body = {
        "id": "00000000-0000-0000-0000-0000000000f2",
        "date": "2026-03-25T10:00:00Z",
        "description": "",
        "clusterHash": "48_17",
        "location": {"latitude": 48.1, "longitude": 17.1},
    }
    response = client.post(
        f"/api/finds/{GROUP_FIND_ID}/group/members", json=body, headers=auth_headers()
    )
    assert response.status_code == 201, response.text
    assert response.json()["groupCount"] == 2
    assert insert.await_args.kwargs["group_anchor_id"] == GROUP_FIND_ID
    assert insert.await_args.kwargs["group_seq"] is None


def test_add_member_retry_is_idempotent_only_for_same_group(monkeypatch):
    monkeypatch.setattr(main, "settings", SimpleNamespace(data_source_mode="db"))
    monkeypatch.setattr(main, "get_find_owner", AsyncMock(
        return_value="00000000-0000-0000-0000-000000000001"
    ))
    member_id = "00000000-0000-0000-0000-0000000000f2"
    member = {
        "id": member_id,
        "userId": "00000000-0000-0000-0000-000000000001",
        "date": "2026-03-25T10:00:00Z",
        "categoryPaths": [],
        "description": "",
        "clusterHash": "48_17",
        "location": {"latitude": 48.1, "longitude": 17.1},
        "groupId": "00000000-0000-0000-0000-0000000000aa",
        "groupSeq": 2,
        "groupCount": 2,
    }
    get_find = AsyncMock(side_effect=[member, {"groupId": member["groupId"]}])
    monkeypatch.setattr(main, "get_find_by_id", get_find)
    body = {
        "id": member_id, "date": "2026-03-25T10:00:00Z", "description": "",
        "clusterHash": "48_17", "location": {"latitude": 48.1, "longitude": 17.1},
    }
    response = client.post(
        f"/api/finds/{GROUP_FIND_ID}/group/members", json=body, headers=auth_headers()
    )
    assert response.status_code == 200
    assert response.json()["id"] == member_id

    get_find.side_effect = [member, {"groupId": None}]
    response = client.post(
        f"/api/finds/{GROUP_FIND_ID}/group/members", json=body, headers=auth_headers()
    )
    assert response.status_code == 409


def test_find_group_endpoint_returns_members(monkeypatch):
    monkeypatch.setattr(main, "settings", SimpleNamespace(data_source_mode="db"))
    member = {
        "id": GROUP_FIND_ID,
        "userId": "00000000-0000-0000-0000-000000000001",
        "date": "2026-03-25T10:00:00Z",
        "clusterHash": "48_17",
        "categoryPaths": [["nature", "forest"]],
        "description": "x",
        "groupId": "00000000-0000-0000-0000-0000000000aa",
        "groupSeq": 1,
        "groupCount": 2,
    }
    mocked = AsyncMock(return_value=[member])
    monkeypatch.setattr(main, "get_find_group_members", mocked)

    response = client.get(f"/api/finds/{GROUP_FIND_ID}/group")

    assert response.status_code == 200, response.text
    assert response.json()[0]["groupSeq"] == 1
    assert mocked.await_args.args[1] is None


def test_find_group_endpoint_404_and_invalid_id(monkeypatch):
    monkeypatch.setattr(main, "settings", SimpleNamespace(data_source_mode="db"))
    monkeypatch.setattr(main, "get_find_group_members", AsyncMock(return_value=None))

    assert client.get(f"/api/finds/{GROUP_FIND_ID}/group").status_code == 404
    assert client.get("/api/finds/not-a-uuid/group").status_code == 404


def test_dissolve_group_requires_auth_and_maps_result(monkeypatch):
    monkeypatch.setattr(main, "settings", SimpleNamespace(data_source_mode="db"))
    dissolve = AsyncMock(return_value=True)
    monkeypatch.setattr(main, "dissolve_find_group", dissolve)

    assert client.delete(f"/api/finds/{GROUP_FIND_ID}/group").status_code == 401
    assert (
        client.delete(f"/api/finds/{GROUP_FIND_ID}/group", headers=auth_headers()).status_code
        == 204
    )

    dissolve.return_value = False
    assert (
        client.delete(f"/api/finds/{GROUP_FIND_ID}/group", headers=auth_headers()).status_code
        == 404
    )


def test_create_find_rejects_group_seq_without_group():
    response = client.post(
        "/api/finds",
        headers=auth_headers(),
        json={
            "date": "2026-03-25T10:00:00Z",
            "categoryPaths": [["nature", "forest"]],
            "location": {"latitude": 48.14, "longitude": 17.11},
            "clusterHash": "48.14_17.11",
            "tagItemIds": ["unknown-mushrooms"],
            "period": "MAR_2",
            "groupSeq": 2,
        },
    )

    assert response.status_code == 422


def test_create_find_rejects_invalid_group_id():
    response = client.post(
        "/api/finds",
        headers=auth_headers(),
        json={
            "date": "2026-03-25T10:00:00Z",
            "categoryPaths": [["nature", "forest"]],
            "location": {"latitude": 48.14, "longitude": 17.11},
            "clusterHash": "48.14_17.11",
            "tagItemIds": ["unknown-mushrooms"],
            "period": "MAR_2",
            "groupId": "nope",
        },
    )

    assert response.status_code == 422


def test_auth_me_returns_subject_from_token():
    user_id = "00000000-0000-0000-0000-000000000222"
    response = client.get("/api/auth/me", headers=auth_headers(user_id))

    assert response.status_code == 200
    assert response.json()["userId"] == user_id


def test_create_and_list_private_finds_with_valid_jwt():
    user_id = "00000000-0000-0000-0000-000000000111"
    expected_title = "Hríb pod bukom"
    create_response = client.post(
        "/api/finds",
        headers=auth_headers(user_id),
        json={
            "date": "2026-03-25T10:00:00Z",
            "categoryPaths": [["nature", "forest"]],
            "title": expected_title,
            "description": "Smoke test record",
            "location": {"latitude": 48.14, "longitude": 17.11},
            "clusterHash": "48.14_17.11",
            "tagItemIds": ["unknown-mushrooms", "boletus-edulis"],
            "period": "MAR_2",
        },
    )

    assert create_response.status_code == 201
    created_id = create_response.json()["id"]
    assert create_response.json()["title"] == expected_title
    assert create_response.json()["tagItemIds"] == ["unknown-mushrooms", "boletus-edulis"]

    list_response = client.get("/api/finds/private", headers=auth_headers(user_id))
    assert list_response.status_code == 200
    records = list_response.json()
    ids = [item["id"] for item in records]
    assert created_id in ids
    created_record = next(item for item in records if item["id"] == created_id)
    assert created_record["title"] == expected_title


def test_profile_endpoint_requires_authentication():
    response = client.get("/api/profile")
    assert response.status_code == 401


def test_get_profile_creates_default_profile_for_user():
    user_id = "00000000-0000-0000-0000-000000000333"
    response = client.get("/api/profile", headers=auth_headers(user_id))

    assert response.status_code == 200
    payload = response.json()
    assert payload["userId"] == user_id
    assert payload["accountTier"] == "free"
    assert payload["languageCode"] == "sk"
    assert payload["mapZoom"] == 11.0
    assert "displayNickname" in payload
    assert "badges" in payload


def test_update_profile_persists_changes():
    user_id = "00000000-0000-0000-0000-000000000444"
    
    initial = client.get("/api/profile", headers=auth_headers(user_id))
    assert initial.status_code == 200

    update_response = client.patch(
        "/api/profile",
        headers=auth_headers(user_id),
        json={
            "displayNickname": "updated_nick",
            "displayName": "Updated Display Name",
            "languageCode": "en",
            "mapZoom": 12.5,
        },
    )

    assert update_response.status_code == 200
    updated = update_response.json()
    assert updated["displayNickname"] == "updated_nick"
    assert updated["displayName"] == "Updated Display Name"
    assert updated["languageCode"] == "en"
    assert updated["mapZoom"] == 12.5


def test_update_profile_rejects_invalid_zoom():
    user_id = "00000000-0000-0000-0000-000000000555"
    _ = client.get("/api/profile", headers=auth_headers(user_id))

    response = client.patch(
        "/api/profile",
        headers=auth_headers(user_id),
        json={
            "displayNickname": "nick",
            "mapZoom": 25.0,
        },
    )

    assert response.status_code == 422
