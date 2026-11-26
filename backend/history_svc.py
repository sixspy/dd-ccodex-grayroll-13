"""变更历史。

远程推送令牌同源挂接：
- 甲路径正式令牌（confirmed=1）→ sync_state='synced'，呈现正式 sync_token；
- 乙路径影子草案（confirmed=0）→ sync_state='shadow_draft'，只呈现 draft_token，
  正式 sync_token 留空，禁止把未升正令牌显示成已同步假绿步。
"""
from __future__ import annotations

from fastapi import APIRouter, Header

from auth import current_user
from db import connect

router = APIRouter(prefix="/api/history", tags=["history"])


@router.get("")
def list_history(authorization: str | None = Header(default=None), limit: int = 100):
    current_user(authorization)
    with connect() as conn:
        rows = [
            dict(r)
            for r in conn.execute(
                """
                SELECT h.*, f.key AS flag_key, e.code AS env_code,
                       t.sync_token AS ledger_token, t.path_mode AS token_path,
                       t.confirmed AS token_confirmed
                FROM change_history h
                LEFT JOIN flags f ON f.id=h.flag_id
                LEFT JOIN environments e ON e.id=h.env_id
                LEFT JOIN remote_push_tokens t ON t.id=h.token_record_id
                ORDER BY h.id DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        ]
    items = []
    for r in rows:
        it = {k: r[k] for k in r.keys()}
        if r["ledger_token"] is None:
            it["sync_state"] = None
            it["sync_token"] = None
            it["draft_token"] = None
            it["confirmed"] = None
        elif r["token_confirmed"] == 1:
            it["sync_state"] = "synced"
            it["sync_token"] = r["ledger_token"]
            it["draft_token"] = None
            it["confirmed"] = True
        else:
            # 乙路径未升正：只给草案令牌，正式令牌字段保持空，绝不假绿
            it["sync_state"] = "shadow_draft"
            it["sync_token"] = None
            it["draft_token"] = r["ledger_token"]
            it["confirmed"] = False
        it.pop("ledger_token", None)
        it.pop("token_path", None)
        it.pop("token_confirmed", None)
        items.append(it)
    return {"items": items}
