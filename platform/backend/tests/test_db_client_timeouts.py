"""业务库连接的超时（质量与可靠性审计：业务库连接无超时）。

pymysql 默认 connect_timeout=10、读写不超时：被测业务库一旦慢查询 / 锁等待 /
网络黑洞，执行线程会永久阻塞在 cursor.execute 上，「终止」只在节点边界生效，
也就终止不了。
"""
from app.core.db_client import (
    CONNECT_TIMEOUT_SECONDS,
    READ_TIMEOUT_SECONDS,
    WRITE_TIMEOUT_SECONDS,
    DBClient,
)
import app.core.db_client as db_client_module


def test_connect_passes_timeouts(monkeypatch):
    captured = {}

    class _Conn:
        open = True

    def fake_connect(**kwargs):
        captured.update(kwargs)
        return _Conn()

    monkeypatch.setattr(db_client_module.pymysql, "connect", fake_connect)

    client = DBClient("10.0.0.1", 3306, "ro", "secret", "biz")
    client.connect()

    assert captured["connect_timeout"] == CONNECT_TIMEOUT_SECONDS
    assert captured["read_timeout"] == READ_TIMEOUT_SECONDS
    assert captured["write_timeout"] == WRITE_TIMEOUT_SECONDS
    assert client.conn is not None


def test_timeouts_are_bounded_and_generous():
    """连接超时短（连不上就快速失败），读写超时宽（给慢 SQL 留余地）但必须是有限值"""
    assert 0 < CONNECT_TIMEOUT_SECONDS <= 30
    assert 0 < READ_TIMEOUT_SECONDS >= 120
    assert 0 < WRITE_TIMEOUT_SECONDS >= 120


def test_connection_error_is_wrapped_as_db_query_error(monkeypatch):
    from app.core.exceptions import DBQueryError

    def fake_connect(**kwargs):
        raise OSError(2003, "Can't connect to MySQL server")

    monkeypatch.setattr(db_client_module.pymysql, "connect", fake_connect)

    client = DBClient("10.0.0.1", 3306, "ro", "secret", "biz")
    try:
        client.connect()
    except DBQueryError as e:
        assert "Can't connect" in str(e.error_msg)
    else:
        raise AssertionError("连接失败应抛 DBQueryError")
