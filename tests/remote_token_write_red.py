"""红测甲（tests/remote_token_write_red.py）

夹具「推送假成功但令牌未回写」：远程推送接口即使回执成功，
成功路径也必须在同一事务内把同步令牌双写回开关正式字段与令牌台账，
回写做不到就整笔回滚、正式区零增。
"""
from __future__ import annotations

import sqlite3
import time

import pytest
from fastapi.testclient import TestClient

from app import app
from db import connect

FIXTURE_NAME = "推送假成功但令牌未回写"


def _headers(client: TestClient, username: str = "admin", password: str = "admin123") -> dict[str, str]:
    r = client.post("/api/login", json={"username": username, "password": password})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


def _q_count(conn: sqlite3.Connection, sql: str, params: tuple = ()) -> int:
    """红阶段表/列尚未建立时按 0 计，保证失败点落在业务断言而不是夹具上。"""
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
    """漂移场景前置：开关在该环境先有一条正式规则，求值板才会呈现该行。"""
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
    """夹具「推送假成功但令牌未回写」：全新开关 + 正式区/台账/痕基线快照。"""
    with TestClient(app) as client:
        headers = _headers(client)
        key = f"rtw.red.{int(time.time() * 1000)}"
        flag_id = _make_flag(client, headers, key)
        _publish_official_rule(client, headers, flag_id)
        with connect() as conn:
            baseline = {
                "official_token_flags": _q_count(
                    conn,
                    "SELECT COUNT(*) FROM flags WHERE sync_token IS NOT NULL AND sync_token <> ''",
                ),
                "token_rows": _q_count(conn, "SELECT COUNT(*) FROM remote_push_tokens"),
                "history_rows": conn.execute("SELECT COUNT(*) FROM change_history").fetchone()[0],
                "audit_rows": conn.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0],
                "contention_marks": _q_count(conn, "SELECT COUNT(*) FROM contention_marks"),
            }
        yield {
            "client": client,
            "headers": headers,
            "flag_id": flag_id,
            "key": key,
            "env_id": 3,
            "baseline": baseline,
        }


def test_path_a_success_must_dual_write_sync_token_in_one_txn(fixture_fake_success_push_without_token_writeback):
    """失败测甲：接口 200 成功但开关正式 sync_token 仍空（假成功）即红。"""
    ctx = fixture_fake_success_push_without_token_writeback
    r = ctx["client"].post(
        "/api/stubs/remote-push/run",
        headers=ctx["headers"],
        json={"flag_id": ctx["flag_id"], "env_id": ctx["env_id"], "use_shadow": False},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["path"] == "official"
    token = body.get("sync_token")
    assert token, "成功回执必须携带同步令牌"

    # 开关正式字段：令牌必须与成功回执同事务落库
    flag_row = _q_row(
        _open_conn(),
        "SELECT sync_token, shadow_sync_token FROM flags WHERE id=?",
        (ctx["flag_id"],),
    )
    assert flag_row is not None, "flags 表缺少正式同步令牌列"
    assert flag_row["sync_token"] == token, "接口成功但正式 sync_token 未回写（假成功）"
    assert not flag_row["shadow_sync_token"], "甲路径不得混用影子令牌字段"

    # 令牌台账：正式且已确认
    token_row = _q_row(
        _open_conn(),
        "SELECT * FROM remote_push_tokens WHERE flag_id=? AND env_id=? ORDER BY id DESC LIMIT 1",
        (ctx["flag_id"], ctx["env_id"]),
    )
    assert token_row is not None, "远程推送令牌台账缺行"
    assert token_row["sync_token"] == token
    assert token_row["path_mode"] == "official"
    assert token_row["confirmed"] == 1

    # 历史与审计必须同源挂上该令牌，且状态为已同步
    hist_row = _q_row(
        _open_conn(),
        "SELECT * FROM change_history WHERE token_record_id=? ORDER BY id DESC LIMIT 1",
        (token_row["id"],),
    )
    assert hist_row is not None, "变更历史未挂接同步令牌"
    detail = hist_row["detail"]
    assert token in detail

    with connect() as conn:
        audit_hit = conn.execute(
            "SELECT 1 FROM audit_log WHERE action='remote_push' AND detail LIKE ? LIMIT 1",
            (f"%{token}%",),
        ).fetchone()
    assert audit_hit, "审计未记录远程推送令牌"

    # 开关服务必须把正式令牌带出来，页角标以外的正式字段可见
    gr = ctx["client"].get(f"/api/flags/{ctx['flag_id']}", headers=ctx["headers"])
    assert gr.status_code == 200
    assert gr.json().get("sync_token") == token

    # 求值服务必须暴露远端同步令牌，消除求值与远端配置漂移
    board = ctx["client"].get("/api/evaluate/board", headers=ctx["headers"]).json()
    matched = [x for x in board["rules"] if x["flag_key"] == ctx["key"] and x["env_code"] == "prod"]
    assert matched and matched[0].get("sync_token") == token, "正式规则板未呈现远端同步令牌"


def test_path_a_writeback_failure_rolls_back_with_zero_official_growth(
    monkeypatch, fixture_fake_success_push_without_token_writeback
):
    """grayroll-13：令牌回写失败必须整笔回滚，正式零增、失败不留假绿。"""
    ctx = fixture_fake_success_push_without_token_writeback

    def _boom(*_args, **_kwargs):
        raise RuntimeError("simulated token writeback disk fault")

    monkeypatch.setattr("stubs_svc._persist_remote_token", _boom, raising=False)

    r = ctx["client"].post(
        "/api/stubs/remote-push/run",
        headers=ctx["headers"],
        json={"flag_id": ctx["flag_id"], "env_id": ctx["env_id"], "use_shadow": False},
    )
    assert r.status_code == 502, r.text
    assert "回滚" in r.json()["detail"]

    base = ctx["baseline"]
    with connect() as conn:
        assert _q_count(
            conn, "SELECT COUNT(*) FROM flags WHERE sync_token IS NOT NULL AND sync_token <> ''"
        ) == base["official_token_flags"]
        assert _q_count(conn, "SELECT COUNT(*) FROM remote_push_tokens") == base["token_rows"]
        assert conn.execute("SELECT COUNT(*) FROM change_history").fetchone()[0] == base["history_rows"]
        assert conn.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0] == base["audit_rows"]
        flag_row = _q_row(conn, "SELECT sync_token FROM flags WHERE id=?", (ctx["flag_id"],))
    if flag_row is not None:
        assert not flag_row["sync_token"], "回滚后正式令牌字段必须仍为空"


def _open_conn():
    return connect()
