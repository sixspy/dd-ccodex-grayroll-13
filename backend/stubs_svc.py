"""题面空桩：远程推送 / 实验桥接。

远程推送正确性口径（grayroll-13，正式区互斥，禁止第三路）：
- 甲路径（use_shadow=false）：远端回执与同步令牌在同一事务双写——
  开关正式 sync_token + remote_push_tokens(confirmed=1) + 历史/审计同源；
  任一回写做不到则整笔回滚，正式区零增，接口返回 502 而不是假成功。
- 乙路径（use_shadow=true）：先落影子令牌草案（shadow_sync_token +
  remote_push_tokens(confirmed=0)），开关正式令牌字段零改；仅显式升正确认后，
  同事务把令牌转正。两路不得混用。
- 互斥资源「远程推送互斥」：败方只留 contention_marks 痕并 409，正式区零改。
"""
from __future__ import annotations

import secrets
import time

from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel

from audit_svc import write_audit, write_history
from auth import current_user, require_writer
from db import connect
from locks import acquire, release
from policies import describe_path
from validators import require_int

router = APIRouter(prefix="/api/stubs", tags=["stubs"])

REMOTE_PUSH_LOCK = "远程推送互斥"


class PushIn(BaseModel):
    flag_id: int
    env_id: int
    use_shadow: bool = False


def _new_sync_token() -> str:
    return f"rpt-{int(time.time())}-{secrets.token_hex(8)}"


def _remote_dispatch(conn, flag_id: int, env_id: int, token: str) -> dict:
    """远端调用：本地确定性回执。真实接入点，可被测试替身替换。"""
    return {"ok": True, "receipt": f"rcpt-{secrets.token_hex(6)}", "sync_token": token}


def _persist_remote_token(conn, *, flag_id: int, env_id: int, token: str, use_shadow: bool,
                          actor: str, now: float) -> int:
    """令牌落库接缝：测试可注入故障以验证同事务回滚（正式零增）。"""
    cur = conn.execute(
        "INSERT INTO remote_push_tokens(flag_id, env_id, sync_token, path_mode, confirmed, created_at, created_by) "
        "VALUES(?,?,?,?,?,?,?)",
        (flag_id, env_id, token, "shadow" if use_shadow else "official", 1 if not use_shadow else 0, now, actor),
    )
    return int(cur.lastrowid)


def _duel_seam(_conn) -> None:
    """争用放大缝：生产为空操作，测试可令胜方停在临界区内。"""
    return None


@router.get("/remote-push")
def remote_push_status(authorization: str | None = Header(default=None)):
    current_user(authorization)
    with connect() as conn:
        row = conn.execute("SELECT * FROM remote_push_stub WHERE id=1").fetchone()
        official_n = conn.execute(
            "SELECT COUNT(*) c FROM remote_push_tokens WHERE confirmed=1"
        ).fetchone()["c"]
        draft_n = conn.execute(
            "SELECT COUNT(*) c FROM remote_push_tokens WHERE confirmed=0"
        ).fetchone()["c"]
    return {
        "stub": "remote_push",
        "ready": True,
        "note": dict(row)["note"] if row else "未初始化",
        "confirmed_tokens": official_n,
        "shadow_drafts": draft_n,
    }


@router.post("/remote-push/run")
def remote_push_run(body: PushIn, authorization: str | None = Header(default=None)):
    user = current_user(authorization)
    require_writer(user)
    fid = require_int(body.flag_id, "开关", 1)
    eid = require_int(body.env_id, "环境", 1)
    with connect() as conn:
        # 争用与命运取舍分开：拿不到锁只留痕 409，不进入任何业务写
        acquire(conn, REMOTE_PUSH_LOCK, user["username"])
        try:
            fl = conn.execute("SELECT * FROM flags WHERE id=?", (fid,)).fetchone()
            if not fl:
                raise HTTPException(404, detail="开关不存在")
            if not conn.execute("SELECT 1 FROM environments WHERE id=?", (eid,)).fetchone():
                raise HTTPException(404, detail="环境不存在")
            now = time.time()
            token = _new_sync_token()

            # 远端回执：成功才允许谈令牌；失败直接报错，正式区零改
            try:
                receipt = _remote_dispatch(conn, fid, eid, token)
            except Exception as e:  # 远端不可用：不留假绿
                raise HTTPException(502, detail=f"远程推送失败，已回滚：{e}") from e
            if not receipt or not receipt.get("ok") or receipt.get("sync_token") != token:
                raise HTTPException(502, detail="远程推送回执无效，已回滚")

            _duel_seam(conn)

            try:
                record_id = _persist_remote_token(
                    conn, flag_id=fid, env_id=eid, token=token,
                    use_shadow=body.use_shadow, actor=user["username"], now=now,
                )
            except HTTPException:
                raise
            except Exception as e:
                # 甲/乙同口径：回写做不到整笔回滚，正式零增，绝不返回假成功
                raise HTTPException(502, detail=f"同步令牌回写失败，整笔回滚正式零增：{e}") from e

            if body.use_shadow:
                # 乙路径：只落影子草案，正式令牌字段零改
                conn.execute(
                    "UPDATE flags SET shadow_sync_token=? WHERE id=?", (token, fid)
                )
                write_audit(
                    conn, user["username"], "remote_push_shadow", "remote_push_token", record_id,
                    f"{describe_path('release', True)} token={token}",
                )
                write_history(
                    conn, user["username"], "remote_push_shadow",
                    f"远程推送影子草案待确认 token={token}",
                    flag_id=fid, env_id=eid, token_record_id=record_id,
                )
                conn.commit()
                return {
                    "ok": True, "path": "shadow", "mode": "shadow",
                    "sync_token": token, "token_record_id": record_id,
                    "confirmed": False, "receipt": receipt,
                }

            # 甲路径：成功回执与令牌双写在同一事务
            conn.execute("UPDATE flags SET sync_token=? WHERE id=?", (token, fid))
            write_audit(
                conn, user["username"], "remote_push", "remote_push_token", record_id,
                f"{describe_path('release', False)} token={token}",
            )
            write_history(
                conn, user["username"], "remote_push",
                f"远程推送已同步 token={token}",
                flag_id=fid, env_id=eid, token_record_id=record_id,
            )
            conn.commit()
            return {
                "ok": True, "path": "official", "mode": "official",
                "sync_token": token, "token_record_id": record_id,
                "confirmed": True, "receipt": receipt,
            }
        except Exception:
            # 404/409/502 或任何底层故障：本事务未提交写一律回滚，正式区零增、败方零业务写
            conn.rollback()
            raise
        finally:
            # 锁删除自身提交；不得再无条件 commit，避免把败方/失败路径的残留写落库
            release(conn, REMOTE_PUSH_LOCK, user["username"])


@router.post("/remote-push/tokens/{record_id}/promote")
def promote_remote_token(record_id: int, authorization: str | None = Header(default=None)):
    """乙路径升正：影子令牌草案原子转正，正式区此前零改。"""
    user = current_user(authorization)
    require_writer(user)
    with connect() as conn:
        rec = conn.execute("SELECT * FROM remote_push_tokens WHERE id=?", (record_id,)).fetchone()
        if not rec:
            raise HTTPException(404, detail="令牌草案不存在")
        if rec["path_mode"] != "shadow" or rec["confirmed"] != 0:
            raise HTTPException(400, detail="仅未升正的影子令牌草案可确认")
        fid, eid = rec["flag_id"], rec["env_id"]
        acquire(conn, REMOTE_PUSH_LOCK, user["username"])
        try:
            fl = conn.execute("SELECT * FROM flags WHERE id=?", (fid,)).fetchone()
            if not fl or fl["shadow_sync_token"] != rec["sync_token"]:
                raise HTTPException(400, detail="影子令牌与开关草案不一致，禁止升正")
            now = time.time()
            token = rec["sync_token"]
            conn.execute(
                "UPDATE remote_push_tokens SET confirmed=1, created_at=? WHERE id=?", (now, record_id)
            )
            # 同事务：正式字段落令牌、草案字段清空，甲乙两路不并存混用
            conn.execute(
                "UPDATE flags SET sync_token=?, shadow_sync_token='' WHERE id=?", (token, fid)
            )
            write_audit(
                conn, user["username"], "remote_push_promote", "remote_push_token", record_id,
                f"影子令牌升正 token={token}",
            )
            write_history(
                conn, user["username"], "remote_push_promote",
                f"远程推送影子令牌升正已同步 token={token}",
                flag_id=fid, env_id=eid, token_record_id=record_id,
            )
            conn.commit()
            return {
                "ok": True, "path": "official", "sync_token": token,
                "token_record_id": record_id, "confirmed": True,
            }
        except Exception:
            conn.rollback()
            raise
        finally:
            release(conn, REMOTE_PUSH_LOCK, user["username"])


@router.get("/experiment-bridge")
def experiment_status(authorization: str | None = Header(default=None)):
    current_user(authorization)
    with connect() as conn:
        row = conn.execute("SELECT * FROM experiment_bridge_stub WHERE id=1").fetchone()
    return {"stub": "experiment_bridge", "ready": False, "note": dict(row)["note"] if row else "未初始化"}


@router.post("/experiment-bridge/link")
def experiment_link(authorization: str | None = Header(default=None)):
    user = current_user(authorization)
    require_writer(user)
    raise HTTPException(501, detail="实验平台桥接空桩未接通")
