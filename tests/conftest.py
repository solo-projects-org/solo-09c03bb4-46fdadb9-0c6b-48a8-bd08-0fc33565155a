import os
import sys
import tempfile

import pytest
from fastapi.testclient import TestClient

# 必须在导入 app 之前指定独立的测试数据库
_tmp_dir = tempfile.mkdtemp(prefix="stats_test_")
os.environ["STATS_DB_PATH"] = os.path.join(_tmp_dir, "test.db")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


@pytest.fixture(scope="session", autouse=True)
def _lifespan():
    # 进入 TestClient 上下文以触发 FastAPI lifespan(建库建表)
    from app.main import app

    with TestClient(app):
        yield
