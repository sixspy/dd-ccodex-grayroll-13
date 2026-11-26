"""测试隔离：每个 pytest 会话从种子库干净起步。

所有接口共用 data/app.db（gitignore 的生成物），写路径会持久改变开关状态，
跨会话重复运行会被上一轮残留污染（如熔断恢复测试要求 flag 4 初始为 killed）。
会话开始前删除库文件，应用启动时 init_db 自动按 fixtures 重建。
"""
from __future__ import annotations

import pytest

from db import DB_PATH


@pytest.fixture(scope="session", autouse=True)
def _fresh_seed_db():
    for suffix in ("", "-wal", "-shm"):
        p = DB_PATH.with_name(DB_PATH.name + suffix)
        if p.exists():
            p.unlink()
    yield
