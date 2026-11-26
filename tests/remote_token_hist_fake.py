"""红测乙（tests/remote_token_hist_fake.py）

乙路径：远程推送先落影子令牌草案，开关正式令牌字段零改；
只有显式确认升正后，令牌才允许进入正式区。
失败测乙：历史服务不得把未升正的影子令牌显示成「已同步」假绿步。
"""
from __future__ import annotations

import sqlite3
import time

import pytest
from fastapi.testclient import TestClient

from app import app
from db import connect

FIXTURE_NAME = "推送假成功但令牌未回写"


def _headers(client: TestClient) -> dict[str, str]:
    r = client.post("/api/login", json={"username": "admin", "password": "admin123"})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


def _q_count(conn: sqlite3.Connection, sql: str, params: tuple = ()) -> int:
    try:
        return int(conn.execute(sql, params).fetchone()[0])
    except sqlite3.OperationalError:
        return 0


def _q_row(conn: sqlite3.Connection, sql: str, params: tuple = ()):
    try:
        return conn.execute(sql, params).fetchone()
    except sqlite3.OperationalError:
        return None


def _make_flag(client: TestClient, headers: dict[str, str], key: str) -> int:
    r = client.post(
        "/api/flags",
        headers=headers,
        json={"key": key, "title": key, "description": FIXTURE_NAME, "owner": "writer"},
    )
    assert r.status_code == 200, r.text
    return r.json()["id"]


def _publish_official_rule(client: TestClient, headers: dict[str, str], flag_id: int, env_id: int = 3) -> None:
    """漂移场景前置：正式规则板先有该行，升正后才能验证令牌进入求值板。"""
    r = client.post(
        "/api/releases/publish",
        headers=headers,
        json={
            "flag_id": flag_id,
            "env_id": env_id,
            "kind": "percent",
            "percent": 10,
            "summary": "红测前置正式规则",
            "use_shadow": False,
        },
    )
    assert r.status_code == 200, r.text


@pytest.fixture
def fixture_fake_success_push_without_token_writeback():
    """同一夹具「推送假成功但令牌未回写」，在历史服务侧复现假绿。"""
    with TestClient(app) as client:
        headers = _headers(client)
        key = f"rth.red.{int(time.time() * 1000)}"
        flag_id = _make_flag(client, headers, key)
        _publish_official_rule(client, headers, flag_id)
        yield {"client": client, "headers": headers, "flag_id": flag_id, "key": key, "env_id": 3}


def test_path_b_shadow_draft_keeps_official_token_untouched(fixture_fake_success_push_without_token_writeback):
    """乙路径推送：只落影子令牌草案，正式 sync_token 零改。"""
    ctx = fixture_fake_success_push_without_token_writeback
    r = ctx["client"].post(
        "/api/stubs/remote-push/run",
        headers=ctx["headers"],
        json={"flag_id": ctx["flag_id"], "env_id": ctx["env_id"], "use_shadow": True},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["path"] == "shadow"
    draft_token = body.get("sync_token")
    assert draft_token, "影子推送回执也必须带回草案令牌"
    assert body.get("confirmed") is False

    row = _q_row(
        _open_conn(),
        "SELECT sync_token, shadow_sync_token FROM flags WHERE id=?",
        (ctx["flag_id"],),
    )
    assert row is not None, "flags 表缺少双令牌列"
    assert not row["sync_token"], "乙路径正式令牌字段必须零改"
    assert row["shadow_sync_token"] == draft_token, "影子令牌应只落在草案字段"

    token_row = _q_row(
        _open_conn(),
        "SELECT * FROM remote_push_tokens WHERE flag_id=? AND env_id=? ORDER BY id DESC LIMIT 1",
        (ctx["flag_id"], ctx["env_id"]),
    )
    assert token_row is not None
    assert token_row["path_mode"] == "shadow"
    assert token_row["confirmed"] == 0


def test_history_must_not_show_unpromoted_shadow_as_synced_green(fixture_fake_success_push_without_token_writeback):
    """失败测乙：历史把未升正令牌显示成已同步假绿步即红。"""
    ctx = fixture_fake_success_push_without_token_writeback
    r = ctx["client"].post(
        "/api/stubs/remote-push/run",
        headers=ctx["headers"],
        json={"flag_id": ctx["flag_id"], "env_id": ctx["env_id"], "use_shadow": True},
    )
    assert r.status_code == 200, r.text
    draft_token = r.json()["sync_token"]

    items = ctx["client"].get("/api/history", headers=ctx["headers"]).json()["items"]
    mine = [it for it in items if it.get("sync_token") == draft_token or (draft_token in (it.get("detail") or ""))]
    assert mine, "历史服务未呈现该次远程推送步骤"
    for it in mine:
        assert it.get("sync_state") != "synced", "未升正影子令牌被历史显示成已同步（假绿步）"
        assert it.get("sync_state") == "shadow_draft"
        assert it.get("confirmed") is False
        # 未升正令牌不得以正式令牌身份出现在历史行
        assert not it.get("sync_token") or it.get("sync_token") == it.get("draft_token")

    # 开关服务同样不得把草案令牌当作正式令牌
    flag_view = ctx["client"].get(f"/api/flags/{ctx['flag_id']}", headers=ctx["headers"]).json()
    assert not flag_view.get("sync_token")
    assert flag_view.get("shadow_sync_token") == draft_token


def test_shadow_promote_atomically_moves_draft_into_official(fixture_fake_success_push_without_token_writeback):
    """升正确认：正式令牌、台账确认位、历史状态同事务转正，甲乙两路不得混用。"""
    ctx = fixture_fake_success_push_without_token_writeback
    r = ctx["client"].post(
        "/api/stubs/remote-push/run",
        headers=ctx["headers"],
        json={"flag_id": ctx["flag_id"], "env_id": ctx["env_id"], "use_shadow": True},
    )
    assert r.status_code == 200, r.text
    draft = r.json()
    record_id = draft["token_record_id"]

    p = ctx["client"].post(
        f"/api/stubs/remote-push/tokens/{record_id}/promote",
        headers=ctx["headers"],
        json={},
    )
    assert p.status_code == 200, p.text
    promoted_token = p.json()["sync_token"]
    assert promoted_token == draft["sync_token"]

    row = _q_row(
        _open_conn(),
        "SELECT sync_token, shadow_sync_token FROM flags WHERE id=?",
        (ctx["flag_id"],),
    )
    assert row["sync_token"] == promoted_token
    # 升正后草案字段清空，正式/影子两路不并存混用
    assert not row["shadow_sync_token"]

    token_row = _q_row(_open_conn(), "SELECT * FROM remote_push_tokens WHERE id=?", (record_id,))
    assert token_row["confirmed"] == 1
    assert token_row["path_mode"] == "shadow"

    items = ctx["client"].get("/api/history", headers=ctx["headers"]).json()["items"]
    hist = [it for it in items if it.get("token_record_id") == record_id]
    assert hist and hist[0]["sync_state"] == "synced" and hist[0]["confirmed"] is True
    assert hist[0]["sync_token"] == promoted_token

    board = ctx["client"].get("/api/evaluate/board", headers=ctx["headers"]).json()
    matched = [x for x in board["rules"] if x["flag_key"] == ctx["key"] and x["env_code"] == "prod"]
    assert matched and matched[0].get("sync_token") == promoted_token


def _open_conn():
    return connect()
