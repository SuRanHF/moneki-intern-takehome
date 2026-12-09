"""测试夹具。

使用隔离的临时 VAR_DIR 启动真实服务（不覆盖 Retriever.search），
避免伪造检索结果掩盖真实检索故障或污染同进程里的其它测试。
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


@pytest.fixture(scope="session")
def client(tmp_path_factory):
    os.environ["VAR_DIR"] = str(tmp_path_factory.mktemp("var"))
    for key in ("LLM_BASE_URL", "LLM_API_KEY", "LLM_MODEL"):
        os.environ.pop(key, None)

    from fastapi.testclient import TestClient

    from kbqa import server

    server._service = None
    with TestClient(server.app) as test_client:
        yield test_client
    if server._service is not None:
        server._service.tools.close()
        server._service = None
