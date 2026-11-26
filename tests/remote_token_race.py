"""红测争用（tests/remote_token_race.py）

互斥资源「远程推送互斥」被两路争抢：
- 胜方持有锁完成成功回执与令牌同事务双写；
- 败方只留 contention_marks 痕，正式区零改，返回 409。
争用（谁拿锁）与命运取舍（成功双写 / 失败回滚）分开验证。
"""
from __future__ import annotations

import sqlite3
import threading
import time

import pytest
from fastapi.testclient import TestClient

from app import app
from db import connect

REMOTE_PUSH_LOCK = "远程推送互斥"
FIXTURE_NAME = "推送假成功但令牌未回写"


def _login(client: TestClient, username: str, password: str) -> dict[str, str]:
    r = client.post("/api/login", json={"username": username, "password": password})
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
    """漂移场景前置：让胜方的成功推送落在已有正式规则的开关上。"""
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
    """夹具「推送假成功但令牌未回写」：双会话 duel_remote_sync_token 争用基线。"""
    with TestClient(app) as client:
        admin_h = _login(client, "admin", "admin123")
        writer_h = _login(client, "writer", "writer123")
        key = f"rtr.red.{int(time.time() * 1000)}"
        flag_id = _make_flag(client, admin_h, key)
        _publish_official_rule(client, admin_h, flag_id)
        with connect() as conn:
            baseline = {
                "token_rows": _q_count(conn, "SELECT COUNT(*) FROM remote_push_tokens"),
                "history_rows": conn.execute("SELECT COUNT(*) FROM change_history").fetchone()[0],
                "marks": _q_count(
                    conn,
                    "SELECT COUNT(*) FROM contention_marks WHERE lock_key=?",
                    (REMOTE_PUSH_LOCK,),
                ),
            }
        yield {
            "client": client,
            "admin_h": admin_h,
            "writer_h": writer_h,
            "flag_id": flag_id,
            "key": key,
            "env_id": 3,
            "baseline": baseline,
        }


def test_loser_only_leaves_contention_mark_with_zero_official_change(fixture_fake_success_push_without_token_writeback):
    """确定性争用：锁已被他人持有时，败方 409 且只留痕，业务正式区零改。"""
    ctx = fixture_fake_success_push_without_token_writeback
    with connect() as conn:
        conn.execute(
            "INSERT INTO row_locks(lock_key, holder, expires_at) VALUES(?,?,?)",
            (REMOTE_PUSH_LOCK, "ghost-holder", time.time() + 60),
        )
        conn.commit()

    r = ctx["client"].post(
        "/api/stubs/remote-push/run",
        headers=ctx["writer_h"],
        json={"flag_id": ctx["flag_id"], "env_id": ctx["env_id"], "use_shadow": False},
    )
    assert r.status_code == 409, r.text

    with connect() as conn:
        mark = conn.execute(
            "SELECT * FROM contention_marks WHERE lock_key=? ORDER BY id DESC LIMIT 1",
            (REMOTE_PUSH_LOCK,),
        ).fetchone()
        assert mark is not None, "败方必须留下争用痕"
        assert mark["loser"] == "writer"
        assert mark["winner"] == "ghost-holder"
        # 败方不得抢写/覆盖锁
        holder = conn.execute(
            "SELECT holder FROM row_locks WHERE lock_key=?", (REMOTE_PUSH_LOCK,)
        ).fetchone()["holder"]
        assert holder == "ghost-holder"
        # 正式区零改
        assert _q_count(conn, "SELECT COUNT(*) FROM remote_push_tokens") == ctx["baseline"]["token_rows"]
        assert conn.execute("SELECT COUNT(*) FROM change_history").fetchone()[0] == ctx["baseline"]["history_rows"]
        flag_row = _q_row(conn, "SELECT sync_token FROM flags WHERE id=?", (ctx["flag_id"],))
        if flag_row is not None:
            assert not flag_row["sync_token"]
        loser_audit = conn.execute(
            "SELECT COUNT(*) c FROM audit_log WHERE actor='writer' AND action='remote_push'"
        ).fetchone()["c"]
        assert loser_audit == 0
        conn.execute("DELETE FROM row_locks WHERE lock_key=?", (REMOTE_PUSH_LOCK,))
        conn.commit()


def test_duel_remote_sync_token_two_sessions_only_one_wins(fixture_fake_success_push_without_token_writeback, monkeypatch):
    """duel_remote_sync_token：双会话同时抢「远程推送互斥」，禁止无锁双成。"""
    ctx = fixture_fake_success_push_without_token_writeback
    entered = threading.Event()
    release = threading.Event()

    def _hold_door(_conn):
        """并发放大缝：胜方拿锁后停在门内，确保败方真实撞锁而非排队补票。"""
        entered.set()
        if not release.wait(timeout=5):
            raise RuntimeError("duel seam timeout")

    monkeypatch.setattr("stubs_svc._duel_seam", _hold_door, raising=False)

    results: dict[str, object] = {}

    def _post(name: str, headers: dict[str, str]):
        results[name] = ctx["client"].post(
            "/api/stubs/remote-push/run",
            headers=headers,
            json={"flag_id": ctx["flag_id"], "env_id": ctx["env_id"], "use_shadow": False},
        )

    t_admin = threading.Thread(target=_post, args=("admin", ctx["admin_h"]))
    t_writer = threading.Thread(target=_post, args=("writer", ctx["writer_h"]))
    t_admin.start()
    assert entered.wait(timeout=5), "胜方未能进入临界区"
    t_writer.start()
    time.sleep(0.5)
    release.set()
    t_admin.join(timeout=10)
    t_writer.join(timeout=10)

    statuses = {name: resp.status_code for name, resp in results.items()}
    assert sorted(statuses.values()) == [200, 409], f"必须一成一争用失败，实际 {statuses}"

    winner = next(name for name, code in statuses.items() if code == 200)
    loser = next(name for name, code in statuses.items() if code == 409)
    winner_token = results[winner].json()["sync_token"]
    assert winner_token

    with connect() as conn:
        # 争用痕：败方留痕，胜方身份与痕一致
        marks = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM contention_marks WHERE lock_key=? ORDER BY id DESC",
                (REMOTE_PUSH_LOCK,),
            ).fetchall()
        ]
        assert marks, "双会话争用必须留痕"
        assert marks[0]["loser"] == loser and marks[0]["winner"] == winner
        # 胜方唯一一次正式双写：令牌台账只有一行且确认
        rows = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM remote_push_tokens WHERE flag_id=? AND env_id=?",
                (ctx["flag_id"], ctx["env_id"]),
            ).fetchall()
        ]
        assert len(rows) == 1, "禁止无锁双成：令牌台账只能有胜方一笔"
        assert rows[0]["sync_token"] == winner_token and rows[0]["confirmed"] == 1
        # 开关正式令牌只被胜方写一次
        flag_row = conn.execute("SELECT sync_token FROM flags WHERE id=?", (ctx["flag_id"],)).fetchone()
        assert flag_row["sync_token"] == winner_token
        # 败方零业务写：无其名下的远程推送历史/审计（种子历史里本就有 writer 其它动作，须限定动作）
        loser_hist = conn.execute(
            "SELECT COUNT(*) c FROM change_history WHERE actor=? AND action IN ('remote_push','remote_push_shadow','remote_push_promote')",
            (loser,),
        ).fetchone()["c"]
        loser_audit = conn.execute(
            "SELECT COUNT(*) c FROM audit_log WHERE actor=? AND action LIKE 'remote_push%'", (loser,)
        ).fetchone()["c"]
        assert loser_hist == 0 and loser_audit == 0
        # 锁在用完后释放
        assert not conn.execute(
            "SELECT 1 FROM row_locks WHERE lock_key=?", (REMOTE_PUSH_LOCK,)
        ).fetchone()
