"""环境路由（routers/environments.py）：增删改查、排序、复制，与四个连通性工具。

真实的 app.main:app 跑在一次性内存 SQLite 上，经 TestClient 调真实路由。出进程的边界各替换一处：
- 业务库连接（test-db）：只换掉 pymysql.connect，路由里真正的 DBClient 代码照常执行；
- 被测系统登录（test-login）：真 HttpClient + 真 login()，只把网络会话换成按脚本回响应的替身；
- 调度器（删除环境后的 job 移除）：只记录调用。
加解密自检（test-cipher）与回调验签（verify-callback）是纯计算：密钥对现场生成，什么也不替换。

环境里的凭证下发时脱敏（services/environment_secrets.py）：创建 / 列表 / 详情 / 复制的响应里
只能是占位符，库里存原值；把下发的脱敏副本原样回传也不能覆盖原值。
"""
import base64
import json
from copy import deepcopy
from datetime import datetime
from types import SimpleNamespace

import app.core.db_client as db_client_module
import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from app import models
from app.services import runtime_service
from app.services.environment_secrets import MASK, SECRET_FIELDS
from app.services.scheduler import scheduler_service
from app.services.token_cache import EnvTokenCache

TESTER = 1  # conftest 登录替身 tester 的 id
BASE_URL = "http://sut"

DB_CONFIG = {"host": "10.0.0.8", "port": 3307, "user": "ro", "password": "db-secret", "database": "biz"}
LOGIN_CONFIG = {
    "login_path": "/api/login",
    "login_body": {"username": "tester", "password": "login-secret"},
    "token_jsonpath": "$.token",
    "auth_header_name": "Authorization",
    "auth_header_value_template": "Bearer ${token}",
}
NOTIFY_CONFIG = {"wecom_webhook": "http://wecom.example/send?key=abc",
                 "email": {"smtp_host": "smtp.example.com", "auth_code": "mail-secret"}}
COMMON_HEADERS = {"Content-Type": "application/json", "Authorization": "Bearer static-token"}
RAW_SECRETS = ("db-secret", "login-secret", "wecom.example", "mail-secret", "static-token")

# 回调报文与它按对方规则重建的待签原串（原串在这里手写，不借助 app 的规范化函数）
CALLBACK = {"signType": "RSA2", "batchNo": "CUS-B-1000", "count": 3, "remark": None,
            "items": [{"taskStatus": 2, "bizNo": "BIZ-1"}]}
CANONICAL = 'batchNo=CUS-B-1000&count=3&items=[{"bizNo":"BIZ-1","taskStatus":2}]&remark='
ITEMS_JSON = '[{"bizNo":"BIZ-1","taskStatus":2}]'


# ==================== 夹具与造数 ====================
@pytest.fixture(autouse=True)
def _clean_token_cache():
    """环境级 token 缓存是进程级的，而每个用例的内存库自增 id 都从 1 开始：前后清空，避免串用。"""
    EnvTokenCache._tokens.clear()
    yield
    EnvTokenCache._tokens.clear()


@pytest.fixture()
def project(app_client):
    response = app_client.client.post("/api/projects", json={"name": "订单系统"})
    assert response.status_code == 200, response.text
    return response.json()


@pytest.fixture()
def tester(app_client):
    """登录替身在库里的用户行：创建人 / 更新人的显示名靠它回填。"""
    with app_client.factory() as db:
        db.add(models.User(id=TESTER, username="tester", name="测试员", role="admin", password_hash="x"))
        db.commit()
    return TESTER


@pytest.fixture(scope="module")
def keys():
    """两对现场生成的 2048 位 RSA 密钥（PEM），整个文件共用：生成一次要零点几秒。"""
    return SimpleNamespace(k1=_make_pair(2048), k2=_make_pair(2048))


def _make_pair(key_size):
    private = rsa.generate_private_key(public_exponent=65537, key_size=key_size)
    public_pem = private.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode()
    private_pem = private.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption()).decode()
    # PEM 里的换行在 JSON 文本里是转义过的，整段比对不上：拿私钥体的一行来断言「没有泄露」
    return SimpleNamespace(public=public_pem, private=private_pem, fragment=private_pem.splitlines()[1])


def _rsa2_sign(message, private_pem):
    """对方侧的 RSA2 签名（SHA256withRSA，Base64），只用 cryptography，不经过 app 的代码。"""
    key = serialization.load_pem_private_key(private_pem.encode(), password=None)
    return base64.b64encode(key.sign(message.encode("utf-8"), padding.PKCS1v15(), hashes.SHA256())).decode()


def _create(app_client, project_id, name="test", **config):
    payload = {"project_id": project_id, "name": name, "base_url": BASE_URL, **config}
    response = app_client.client.post("/api/environments", json=payload)
    assert response.status_code == 200, response.text
    return response.json()


def _full_config(pair):
    """五个配置列都带凭证的一份环境配置。"""
    return {
        "db_config": dict(DB_CONFIG),
        "login_config": deepcopy(LOGIN_CONFIG),
        "notify_config": deepcopy(NOTIFY_CONFIG),
        "common_headers": dict(COMMON_HEADERS),
        "cipher_config": {"key_pairs": [{"name": "k1", "public_key": pair.public, "private_key": pair.private}]},
    }


def _rows(app_client, model, *fields, **where):
    """把一张表的若干列取成列表（按 id 升序，可按列过滤；只取一列时直接给值）。"""
    with app_client.factory() as db:
        query = db.query(model)
        for column, value in where.items():
            query = query.filter(getattr(model, column) == value)
        rows = [[getattr(row, field) for field in fields] for row in query.order_by(model.id).all()]
    return [values[0] for values in rows] if len(fields) == 1 else [tuple(values) for values in rows]


def _stored(app_client):
    """库里各环境行的五个配置列（原值）。"""
    return _rows(app_client, models.Environment, *SECRET_FIELDS)


def _assert_masked(body, pair):
    """下发的是脱敏副本：密钥位是占位符，非密钥位原样。"""
    assert body["db_config"]["password"] == MASK
    assert body["db_config"]["host"] == DB_CONFIG["host"]
    assert body["login_config"]["login_body"]["password"] == MASK
    assert body["login_config"]["login_body"]["username"] == "tester"
    assert body["login_config"]["token_jsonpath"] == "$.token"
    assert body["notify_config"]["wecom_webhook"] == MASK
    assert body["notify_config"]["email"]["auth_code"] == MASK
    assert body["notify_config"]["email"]["smtp_host"] == "smtp.example.com"
    assert body["common_headers"]["Authorization"] == MASK
    assert body["common_headers"]["Content-Type"] == "application/json"
    assert body["cipher_config"]["key_pairs"][0]["private_key"] == MASK
    assert body["cipher_config"]["key_pairs"][0]["public_key"] == pair.public


def _assert_no_secret(text, *pairs):
    for secret in RAW_SECRETS + tuple(pair.fragment for pair in pairs):
        assert secret not in text


def _bind_case(app_client, project_id, env_id, *, at_node_level=False):
    """用例级绑定该环境的用例、一条在该环境上跑过的执行记录、一个绑定该环境的定时任务。
    at_node_level=True 时再加一条节点级绑定（跨系统编排）。"""
    with app_client.factory() as db:
        case = models.TestCase(project_id=project_id, name="冒烟-下单", env_id=env_id,
                               dag_config={"nodes": [], "edges": []})
        db.add(case)
        db.flush()
        if at_node_level:
            db.add(models.CaseNodeConfig(case_id=case.id, node_id="n2", env_id=env_id))
        schedule = models.TestSchedule(case_id=case.id, env_id=env_id, schedule_type="daily", daily_time="08:00")
        db.add(schedule)
        now = datetime.now()
        record = models.ExecutionRecord(case_id=case.id, env_id=env_id, status="failed", started_at=now, ended_at=now,
                                        summary={"total": 1, "passed": 0, "failed": 1})
        db.add(record)
        db.flush()
        db.add(models.StepRecord(execution_id=record.id, node_id="n1", status="failed", request_headers={},
                                 request_body={}, pre_process=None, post_extract=[], extracted_vars={},
                                 response_body={}, started_at=now, ended_at=now))
        db.commit()
        return SimpleNamespace(case_id=case.id, case_name=case.name, schedule_id=schedule.id, execution_id=record.id)


# ==================== 增删改查 ====================
class TestCreate:
    def test_stores_secrets_but_returns_only_masks(self, app_client, project, tester, keys):
        response = app_client.client.post("/api/environments", json={
            "project_id": project["id"], "name": "test", "base_url": BASE_URL, **_full_config(keys.k1),
            "timeout": 30, "success_codes": "200,0", "is_default": True})

        assert response.status_code == 200, response.text
        body = response.json()
        assert (body["project_id"], body["name"], body["base_url"]) == (project["id"], "test", BASE_URL)
        assert (body["timeout"], body["success_codes"], body["is_default"], body["sort_order"]) == (30, "200,0", True, 0)
        assert (body["created_by"], body["created_by_name"], body["updated_by"], body["updated_by_name"]) == (
            TESTER, "测试员", TESTER, "测试员")
        _assert_masked(body, keys.k1)
        _assert_no_secret(response.text, keys.k1)
        config = _full_config(keys.k1)
        assert _stored(app_client) == [tuple(config[field] for field in SECRET_FIELDS)]
        assert _rows(app_client, models.OperationLog, "action", "target_type", "target_id", "target_name") == [
            ("create", "project", project["id"], "订单系统"),
            ("create", "environment", body["id"], "test")]

    def test_a_clean_config_returns_no_warnings(self, app_client, project, tester, keys):
        body = _create(app_client, project["id"], **_full_config(keys.k1))
        assert body["config_warnings"] == []

    def test_config_warnings_travel_with_the_save_response_and_values_stay_raw(self, app_client, project):
        """类型不对 / 键名不认识只警告：警告随保存响应返回，值原样入库（先只警告不拦截）。"""
        response = app_client.client.post("/api/environments", json={
            "project_id": project["id"], "name": "test", "base_url": BASE_URL,
            "db_config": {"host": "h", "port": "abc", "passwd": "s"}})
        assert response.status_code == 200, response.text
        body = response.json()
        assert any("db_config.port" in w for w in body["config_warnings"])
        assert any("passwd" in w for w in body["config_warnings"])
        # 值原样入库：port 还是字符串 "abc"，未知键也在（警告不改数据）
        stored = _rows(app_client, models.Environment, "db_config")[0]
        assert stored["port"] == "abc" and stored["passwd"] == "s"

    def test_update_carries_warnings_for_the_restored_payload(self, app_client, project, keys):
        """更新时占位符已还原成库中原值再校验——警告的是真正会落库的内容。"""
        env = _create(app_client, project["id"], **_full_config(keys.k1))
        masked = app_client.client.get(f"/api/environments/{env['id']}").json()
        response = app_client.client.put(f"/api/environments/{env['id']}", json={
            "db_config": {**masked["db_config"], "port": "not-a-port", "typo_key": 1}})
        assert response.status_code == 200, response.text
        warnings = response.json()["config_warnings"]
        assert any("db_config.port" in w for w in warnings)
        assert any("typo_key" in w for w in warnings)
        # 密钥占位符照常还原成原值（password 未进警告，MASK 还原路径不受影响）
        assert _rows(app_client, models.Environment, "db_config")[0]["password"] == DB_CONFIG["password"]

    def test_listing_and_details_carry_no_warnings(self, app_client, project):
        env = _create(app_client, project["id"], db_config={"port": "abc"})
        assert app_client.client.get("/api/environments").json()[0]["config_warnings"] == []
        assert app_client.client.get(f"/api/environments/{env['id']}").json()["config_warnings"] == []

    def test_rejects_a_payload_without_base_url(self, app_client, project):
        response = app_client.client.post("/api/environments", json={"project_id": project["id"], "name": "test"})

        assert response.status_code == 422
        assert response.json() == {"code": "validation_error", "detail": "base_url: Field required"}
        assert _rows(app_client, models.Environment, "id") == []

    def test_rejects_a_project_that_does_not_exist(self, app_client):
        response = app_client.client.post("/api/environments", json={
            "project_id": 999, "name": "test", "base_url": BASE_URL})

        assert response.status_code == 409
        assert response.json()["code"] == "data_conflict"
        assert _rows(app_client, models.Environment, "id") == []


class TestList:
    def test_an_empty_database_lists_nothing(self, app_client):
        assert app_client.client.get("/api/environments").json() == []

    def test_same_sort_order_lists_the_newest_environment_first(self, app_client, project):
        ids = [_create(app_client, project["id"], f"env{i}")["id"] for i in range(3)]

        assert [e["id"] for e in app_client.client.get("/api/environments").json()] == ids[::-1]

    def test_masks_secrets(self, app_client, project, tester, keys):
        _create(app_client, project["id"], **_full_config(keys.k1))

        response = app_client.client.get("/api/environments")

        _assert_masked(response.json()[0], keys.k1)
        _assert_no_secret(response.text, keys.k1)

    def test_filters_by_project_creator_and_last_editor(self, app_client, project, tester):
        client = app_client.client
        other = client.post("/api/projects", json={"name": "别的项目"}).json()
        _create(app_client, project["id"], "甲")
        second = _create(app_client, project["id"], "乙")
        _create(app_client, other["id"], "丙")
        # 另一位登录用户（库里要有行，显示名才回填得了）改了「乙」
        with app_client.factory() as db:
            db.add(models.User(id=2, username="other", name="别人", role="member", password_hash="x"))
            db.commit()

        def as_other():
            app_client.app.dependency_overrides[app_client.get_current_user] = lambda: models.User(
                id=2, username="other", name="别人", role="member")

        def as_tester():
            app_client.app.dependency_overrides[app_client.get_current_user] = lambda: app_client.user

        as_other()
        edited = client.put(f"/api/environments/{second['id']}", json={"name": "乙-改"})
        as_tester()
        assert (edited.status_code, edited.json()["updated_by_name"]) == (200, "别人")

        def names(**params):
            return [e["name"] for e in client.get("/api/environments", params=params).json()]

        assert names(project_id=project["id"]) == ["乙-改", "甲"]
        assert names(project_id=other["id"]) == ["丙"]
        assert names(created_by=2) == []
        assert names(updated_by=2) == ["乙-改"]
        assert names(project_id=project["id"], updated_by=TESTER) == ["甲"]


class TestGetOne:
    def test_returns_the_environment_with_secrets_masked(self, app_client, project, tester, keys):
        created = _create(app_client, project["id"], **_full_config(keys.k1))

        response = app_client.client.get(f"/api/environments/{created['id']}")

        assert response.status_code == 200
        assert response.json() == created
        _assert_masked(response.json(), keys.k1)
        _assert_no_secret(response.text, keys.k1)

    def test_unknown_environment_is_404(self, app_client):
        response = app_client.client.get("/api/environments/999")

        assert response.status_code == 404
        assert response.json() == {"detail": "环境不存在"}

    def test_id_must_be_an_integer(self, app_client):
        response = app_client.client.get("/api/environments/prod")

        assert response.status_code == 422
        assert response.json()["code"] == "validation_error"


class TestUpdate:
    def test_renames_the_environment_and_drops_the_cached_login_token(self, app_client, project, tester):
        env = _create(app_client, project["id"])
        EnvTokenCache._tokens[env["id"]] = "stale-token"

        response = app_client.client.put(f"/api/environments/{env['id']}", json={"name": "预发"})

        assert response.status_code == 200, response.text
        body = response.json()
        assert (body["name"], body["updated_by"], body["updated_by_name"]) == ("预发", TESTER, "测试员")
        assert EnvTokenCache._tokens == {}, "登录配置可能已变：旧 token 不能留给下次执行"
        assert _rows(app_client, models.Environment, "name", "updated_by") == [("预发", TESTER)]
        assert _rows(app_client, models.OperationLog, "action", "target_type", "target_id", "target_name",
                     target_type="environment") == [("create", "environment", env["id"], "test"),
                                                    ("update", "environment", env["id"], "预发")]

    @pytest.mark.parametrize("field", SECRET_FIELDS)
    def test_echoing_the_masked_config_back_keeps_the_stored_secrets(self, app_client, project, tester, keys, field):
        """前端编辑页的保存 = 把下发的脱敏配置原样回传：占位符必须还原，不能把 ****** 存进库。"""
        env = _create(app_client, project["id"], **_full_config(keys.k1))
        before = dict(zip(SECRET_FIELDS, _stored(app_client)[0]))

        response = app_client.client.put(f"/api/environments/{env['id']}", json={field: env[field]})

        assert response.status_code == 200, response.text
        assert dict(zip(SECRET_FIELDS, _stored(app_client)[0])) == before

    def test_a_newly_typed_secret_replaces_the_stored_one(self, app_client, project):
        env = _create(app_client, project["id"], db_config=dict(DB_CONFIG))

        response = app_client.client.put(f"/api/environments/{env['id']}",
                                         json={"db_config": {**DB_CONFIG, "password": "rotated"}})

        assert response.status_code == 200
        assert response.json()["db_config"]["password"] == MASK
        assert _rows(app_client, models.Environment, "db_config") == [{**DB_CONFIG, "password": "rotated"}]

    def test_columns_left_out_of_the_payload_are_kept(self, app_client, project):
        env = _create(app_client, project["id"], db_config=dict(DB_CONFIG), timeout=30)

        response = app_client.client.put(f"/api/environments/{env['id']}", json={"name": "预发"})

        assert response.status_code == 200
        assert _rows(app_client, models.Environment, "name", "timeout") == [("预发", 30)]
        assert _rows(app_client, models.Environment, "db_config") == [DB_CONFIG]

    def test_unknown_environment_is_404(self, app_client):
        response = app_client.client.put("/api/environments/999", json={"name": "无主之地"})

        assert response.status_code == 404
        assert response.json() == {"detail": "环境不存在"}

    def test_rejects_a_field_of_the_wrong_type(self, app_client, project):
        _create(app_client, project["id"])

        response = app_client.client.put("/api/environments/1", json={"timeout": "soon"})

        assert response.status_code == 422
        assert response.json()["code"] == "validation_error"
        assert _rows(app_client, models.Environment, "timeout") == [15]


class TestDelete:
    def test_unbinds_cases_keeps_history_removes_the_schedule_job_and_drops_the_token(
            self, app_client, project, tester, monkeypatch):
        removed_jobs = []
        monkeypatch.setattr(scheduler_service, "remove", removed_jobs.append)
        client = app_client.client
        env = _create(app_client, project["id"])
        EnvTokenCache._tokens[env["id"]] = "stale-token"
        seeded = _bind_case(app_client, project["id"], env["id"])

        response = client.delete(f"/api/environments/{env['id']}")

        assert response.status_code == 200
        assert response.json() == {"message": "已删除"}
        assert _rows(app_client, models.Environment, "id") == []
        assert _rows(app_client, models.TestCase, "id", "env_id") == [(seeded.case_id, None)]
        assert _rows(app_client, models.TestSchedule, "id") == []
        # 历史执行记录留着：外键置空，环境名写进快照，报告照常显示
        assert _rows(app_client, models.ExecutionRecord, "id", "env_id", "summary") == [
            (seeded.execution_id, None, {"total": 1, "passed": 0, "failed": 1, "env_name": "test"})]
        assert _rows(app_client, models.StepRecord, "execution_id") == [seeded.execution_id]
        assert removed_jobs == [seeded.schedule_id]
        assert EnvTokenCache._tokens == {}
        assert _rows(app_client, models.OperationLog, "action", "target_type", "target_id", "target_name",
                     target_type="environment") == [("create", "environment", env["id"], "test"),
                                                    ("delete", "environment", env["id"], "test")]

    def test_refuses_while_a_node_is_bound_to_the_environment(self, app_client, project, tester, monkeypatch):
        removed_jobs = []
        monkeypatch.setattr(scheduler_service, "remove", removed_jobs.append)
        client = app_client.client
        env = _create(app_client, project["id"], name="pre")
        seeded = _bind_case(app_client, project["id"], env["id"], at_node_level=True)

        response = client.delete(f"/api/environments/{env['id']}")

        assert response.status_code == 409
        body = response.json()
        assert "pre" in body["detail"] and "冒烟-下单" in body["detail"] and "节点" in body["detail"]
        # 整笔拒绝：环境、绑定、定时任务原样都在，事务之外的收尾一步也没做
        assert _rows(app_client, models.Environment, "name") == ["pre"]
        assert _rows(app_client, models.TestCase, "id", "env_id") == [(seeded.case_id, env["id"])]
        assert _rows(app_client, models.CaseNodeConfig, "case_id", "env_id") == [(seeded.case_id, env["id"])]
        assert _rows(app_client, models.TestSchedule, "id") == [seeded.schedule_id]
        assert _rows(app_client, models.ExecutionRecord, "id", "env_id") == [(seeded.execution_id, env["id"])]
        assert removed_jobs == []
        assert _rows(app_client, models.OperationLog, "action", target_type="environment") == ["create"]

    def test_refuses_while_an_execution_is_still_running_on_it(self, app_client, project, tester, monkeypatch):
        """用例级绑定的环境上正有执行在跑：拒绝。此前只拦节点级绑定——用例级绑定的环境随时能删，
        正在跑的那一条照快照跑完，结果却记回一个已经不存在的环境"""
        removed_jobs = []
        monkeypatch.setattr(scheduler_service, "remove", removed_jobs.append)
        client = app_client.client
        env = _create(app_client, project["id"], name="pre")
        seeded = _bind_case(app_client, project["id"], env["id"])
        with app_client.factory() as db:
            db.get(models.ExecutionRecord, seeded.execution_id).status = "running"
            db.commit()

        response = client.delete(f"/api/environments/{env['id']}")

        assert response.status_code == 409
        assert "pre" in response.json()["detail"] and "冒烟-下单" in response.json()["detail"]
        # 整笔拒绝：环境、绑定、定时任务、执行记录原样都在，事务之外的收尾一步也没做
        assert _rows(app_client, models.Environment, "name") == ["pre"]
        assert _rows(app_client, models.TestCase, "id", "env_id") == [(seeded.case_id, env["id"])]
        assert _rows(app_client, models.TestSchedule, "id") == [seeded.schedule_id]
        assert _rows(app_client, models.ExecutionRecord, "id", "env_id", "status") == [
            (seeded.execution_id, env["id"], "running")]
        assert removed_jobs == []

    def test_unknown_environment_is_404(self, app_client):
        response = app_client.client.delete("/api/environments/999")

        assert response.status_code == 404
        assert response.json() == {"detail": "环境不存在"}


class TestReorder:
    def test_reorders_and_the_list_follows(self, app_client, project, tester):
        client = app_client.client
        ids = [_create(app_client, project["id"], f"env{i}")["id"] for i in range(3)]

        response = client.post("/api/environments/reorder", json={"items": [
            {"id": ids[2], "sort_order": 0}, {"id": ids[0], "sort_order": 1}, {"id": ids[1], "sort_order": 2}]})

        assert response.status_code == 200
        assert response.json() == {"message": "已更新 3 个环境排序", "updated": 3}
        assert _rows(app_client, models.Environment, "id", "sort_order", "updated_by") == [
            (ids[0], 1, TESTER), (ids[1], 2, TESTER), (ids[2], 0, TESTER)]
        assert [e["id"] for e in client.get("/api/environments").json()] == [ids[2], ids[0], ids[1]]

    def test_counts_only_environments_that_exist(self, app_client, project, tester):
        env = _create(app_client, project["id"])

        response = app_client.client.post("/api/environments/reorder", json={"items": [
            {"id": env["id"], "sort_order": 5}, {"id": 9999, "sort_order": 1}]})

        assert response.status_code == 200
        assert response.json() == {"message": "已更新 1 个环境排序", "updated": 1}
        assert _rows(app_client, models.Environment, "id", "sort_order") == [(env["id"], 5)]

    def test_empty_list_updates_nothing(self, app_client):
        response = app_client.client.post("/api/environments/reorder", json={"items": []})

        assert response.status_code == 200
        assert response.json() == {"message": "已更新 0 个环境排序", "updated": 0}

    @pytest.mark.parametrize("item, field", [
        ({"id": 1}, "items.0.sort_order"),
        ({"sort_order": 1}, "items.0.id"),
        ([1], "items.0"),
    ], ids=["no-sort-order", "no-id", "not-an-object"])
    def test_an_item_that_lacks_a_field_is_a_validation_error(self, app_client, item, field):
        """排序项缺 id / sort_order：422。此前是裸 dict，取键时才炸，回 500"""
        response = app_client.client.post("/api/environments/reorder", json={"items": [item]})

        assert response.status_code == 422
        assert response.json()["code"] == "validation_error" and field in response.json()["detail"]


class TestCopy:
    def test_copies_the_configuration_under_a_new_name(self, app_client, project, tester, keys):
        client = app_client.client
        source = _create(app_client, project["id"], is_default=True, timeout=30, success_codes="200,0",
                         **_full_config(keys.k1))

        response = client.post(f"/api/environments/{source['id']}/copy")

        assert response.status_code == 200, response.text
        body = response.json()
        assert body["id"] != source["id"]
        assert (body["project_id"], body["name"], body["base_url"]) == (project["id"], "test_copy", BASE_URL)
        assert (body["timeout"], body["success_codes"], body["is_default"]) == (30, "200,0", False)
        assert (body["created_by"], body["created_by_name"], body["updated_by"]) == (TESTER, "测试员", TESTER)
        _assert_masked(body, keys.k1)
        _assert_no_secret(response.text, keys.k1)
        # 库里副本带着原值，不是占位符
        expected = tuple(_full_config(keys.k1)[field] for field in SECRET_FIELDS)
        assert _stored(app_client) == [expected, expected]
        assert _rows(app_client, models.OperationLog, "action", "target_type", "target_id", "target_name",
                     target_type="environment") == [("create", "environment", source["id"], "test"),
                                                    ("copy", "environment", body["id"], "test_copy")]

    def test_a_second_copy_gets_a_numbered_name(self, app_client, project):
        source = _create(app_client, project["id"])

        first = app_client.client.post(f"/api/environments/{source['id']}/copy")
        second = app_client.client.post(f"/api/environments/{source['id']}/copy")

        assert (first.json()["name"], second.json()["name"]) == ("test_copy", "test_copy_2")
        assert _rows(app_client, models.Environment, "name") == ["test", "test_copy", "test_copy_2"]

    def test_copy_never_carries_warnings_even_for_a_broken_config(self, app_client, project):
        """警告只属于保存那一刻：副本响应恒不带 config_warnings（列表/详情同理）。"""
        source = _create(app_client, project["id"], db_config={"port": "abc"})

        response = app_client.client.post(f"/api/environments/{source['id']}/copy")

        assert response.status_code == 200, response.text
        assert response.json()["config_warnings"] == []

    def test_unknown_environment_is_404(self, app_client):
        response = app_client.client.post("/api/environments/999/copy")

        assert response.status_code == 404
        assert response.json() == {"detail": "环境不存在"}


# ==================== 测试数据库连接 ====================
class _FakeCursor:
    def __init__(self, state):
        self.state = state

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, args=None):
        self.state.queries.append((sql, args))
        if self.state.execute_error is not None:
            raise self.state.execute_error

    def fetchall(self):
        return self.state.rows


class _FakeConnection:
    open = True

    def __init__(self, state):
        self.cursor_obj = _FakeCursor(state)
        self.closed = False

    def ping(self, reconnect=True):
        return None

    def cursor(self):
        return self.cursor_obj

    def close(self):
        self.closed = True
        self.open = False


@pytest.fixture()
def business_db(monkeypatch):
    """业务库替身：只换掉 pymysql.connect，路由里真正的 DBClient 代码照常执行。"""
    state = SimpleNamespace(connect_calls=[], queries=[], rows=[{"test": 1}], connect_error=None, execute_error=None)

    def connect(**kwargs):
        state.connect_calls.append(kwargs)
        if state.connect_error is not None:
            raise state.connect_error
        state.connection = _FakeConnection(state)
        return state.connection

    monkeypatch.setattr(db_client_module.pymysql, "connect", connect)
    return state


class TestTestDb:
    def test_reports_success_and_connects_with_the_stored_credentials(self, app_client, project, business_db):
        env = _create(app_client, project["id"], db_config={**DB_CONFIG, "port": "3307"})

        response = app_client.client.post(f"/api/environments/{env['id']}/test-db")

        assert response.status_code == 200
        assert response.json() == {
            "ok": True, "message": "连接成功：10.0.0.8:3307/biz", "test_result": [{"test": 1}]}
        (call,) = business_db.connect_calls
        assert {key: call[key] for key in ("host", "port", "user", "password", "database")} == {
            "host": "10.0.0.8", "port": 3307, "user": "ro", "password": "db-secret", "database": "biz"}
        assert business_db.queries == [("SELECT 1 AS test", None)]
        assert business_db.connection.closed

    def test_skips_when_no_host_is_configured(self, app_client, project, business_db):
        env = _create(app_client, project["id"], db_config={"user": "ro", "password": "db-secret"})

        response = app_client.client.post(f"/api/environments/{env['id']}/test-db")

        assert response.status_code == 200
        assert response.json() == {"ok": False, "message": "未配置数据库 host，跳过测试"}
        assert business_db.connect_calls == []

    def test_reports_a_connection_failure(self, app_client, project, business_db):
        env = _create(app_client, project["id"], db_config=dict(DB_CONFIG))
        business_db.connect_error = OSError(2003, "Can't connect to MySQL server on '10.0.0.8'")

        response = app_client.client.post(f"/api/environments/{env['id']}/test-db")

        assert response.status_code == 200
        body = response.json()
        assert body["ok"] is False
        assert body["message"].startswith("连接失败：") and "Can't connect" in body["message"]

    def test_reports_a_query_failure_and_still_closes_the_connection(self, app_client, project, business_db):
        env = _create(app_client, project["id"], db_config=dict(DB_CONFIG))
        business_db.execute_error = Exception("(1054, \"Unknown column 'x' in 'field list'\")")

        response = app_client.client.post(f"/api/environments/{env['id']}/test-db")

        assert response.status_code == 200
        body = response.json()
        assert body["ok"] is False
        # 连上了、查询出错：和「连不上」分开说（此前一律报「连接失败」）
        assert body["message"].startswith("数据库已连上，但测试查询失败：") and "Unknown column" in body["message"]
        assert business_db.connection.closed  # 此前只有成功路径才关连接（REL-21）

    def test_reports_a_port_that_is_not_a_number(self, app_client, project, business_db):
        env = _create(app_client, project["id"], db_config={**DB_CONFIG, "port": "not-a-port"})

        response = app_client.client.post(f"/api/environments/{env['id']}/test-db")

        assert response.status_code == 200
        assert response.json() == {"ok": False, "message": "数据库端口「not-a-port」不是整数，请检查环境配置"}
        assert business_db.connect_calls == []

    def test_unknown_environment_is_404(self, app_client, business_db):
        response = app_client.client.post("/api/environments/999/test-db")

        assert response.status_code == 404
        assert response.json() == {"detail": "环境不存在"}
        assert business_db.connect_calls == []


# ==================== 测试登录 ====================
class _Reply:
    """登录接口的一次响应；cookies 模拟服务端的 Set-Cookie。"""

    def __init__(self, status_code=200, json_body=None, cookies=()):
        self.status_code = status_code
        self._json = json_body
        self.text = "" if json_body is None else json.dumps(json_body)
        self.cookies = cookies

    def json(self):
        if self._json is None:
            raise ValueError("响应不是 JSON")
        return self._json


class _LoginEndpoint:
    """被测系统登录接口的替身。真 HttpClient + 真 login() 照常执行，只接管网络会话：
    session.request 按脚本依次回响应，session.close 被记录（也可以让它抛错）。"""

    def __init__(self):
        self.replies = []
        self.requests = []
        self.close_calls = 0
        self.close_error = None

    def reply(self, status_code=200, json_body=None, cookies=()):
        self.replies.append(_Reply(status_code, json_body, cookies))
        return self

    def install(self, monkeypatch):
        real_build = runtime_service.build_http_client

        def build(env):
            client = real_build(env)  # 真 HttpClient：构造只建 requests.Session，不联网
            session = client.session

            def request(method, url, **kwargs):
                return self._serve(session, method, url, kwargs)

            real_close = session.close

            def close():
                self.close_calls += 1
                real_close()
                if self.close_error is not None:
                    raise self.close_error

            session.request = request
            session.close = close
            return client

        monkeypatch.setattr(runtime_service, "build_http_client", build)
        return self

    def _serve(self, session, method, url, kwargs):
        # 请求头传的是 client.headers 本体（登录成功后会被改写）：记快照才是当时发出去的
        self.requests.append({"method": method, "url": url, "json": kwargs.get("json"),
                              "data": kwargs.get("data"), "headers": dict(kwargs.get("headers") or {})})
        if not self.replies:
            return _Reply(500, {"msg": "脚本里没有安排这次登录请求"})
        reply = self.replies.pop(0)
        for name, value in reply.cookies:
            session.cookies.set(name, value)
        return reply


@pytest.fixture()
def login_endpoint(monkeypatch):
    return _LoginEndpoint().install(monkeypatch)


class TestTestLogin:
    def test_reports_success_without_echoing_the_token(self, app_client, project, login_endpoint):
        """审计 SEC-13：此前成功响应里带鉴权头的前 20 个字符，任何登录用户都能拿到被测系统的 token"""
        env = _create(app_client, project["id"], login_config=dict(LOGIN_CONFIG))
        login_endpoint.reply(json_body={"code": 200, "token": "T" * 40})

        response = app_client.client.post(f"/api/environments/{env['id']}/test-login")

        assert response.status_code == 200
        assert response.json() == {
            "ok": True,
            "message": "登录成功，token 已注入到 Authorization 头",
            "base_url": BASE_URL,
        }
        # 登录请求用的是库里的原值（不是下发的占位符）；测完会话已关闭
        assert login_endpoint.requests == [{
            "method": "POST", "url": "http://sut/api/login", "data": None,
            "json": {"username": "tester", "password": "login-secret"},
            "headers": {"Content-Type": "application/json", "Authorization": "skip-captcha-placeholder"},
        }]
        assert login_endpoint.close_calls == 1

    def test_follows_a_custom_header_name_and_never_echoes_even_a_short_token(self, app_client, project,
                                                                           login_endpoint):
        """此前不到 20 个字符的 token 是整个原样回显的"""
        env = _create(app_client, project["id"], login_config={
            **LOGIN_CONFIG, "auth_header_name": "X-Token", "auth_header_value_template": "${token}"})
        login_endpoint.reply(json_body={"token": "abc123"})

        response = app_client.client.post(f"/api/environments/{env['id']}/test-login")

        assert response.status_code == 200
        assert response.json() == {
            "ok": True, "message": "登录成功，token 已注入到 X-Token 头", "base_url": BASE_URL}

    def test_reuses_the_environments_cached_token_on_a_second_run(self, app_client, project, login_endpoint):
        env = _create(app_client, project["id"], login_config=dict(LOGIN_CONFIG))
        login_endpoint.reply(json_body={"token": "T" * 40})
        client = app_client.client

        first = client.post(f"/api/environments/{env['id']}/test-login").json()
        second = client.post(f"/api/environments/{env['id']}/test-login").json()

        assert second == first
        assert len(login_endpoint.requests) == 1, "环境级共享 token 已在缓存里，第二次不再打登录接口"

    def test_reports_failure_when_the_token_cannot_be_extracted(self, app_client, project, login_endpoint):
        env = _create(app_client, project["id"], login_config={**LOGIN_CONFIG, "token_jsonpath": "$.data.token"})
        login_endpoint.reply(json_body={"token": "T" * 40})

        response = app_client.client.post(f"/api/environments/{env['id']}/test-login")

        assert response.status_code == 200
        body = response.json()
        assert body["ok"] is False
        assert body["message"].startswith("登录失败：") and "$.data.token" in body["message"]
        assert set(body) == {"ok", "message"}

    def test_reports_a_business_failure_of_the_login_call(self, app_client, project, login_endpoint):
        env = _create(app_client, project["id"], login_config=dict(LOGIN_CONFIG))
        login_endpoint.reply(json_body={"code": 500, "msg": "账号已禁用"})

        response = app_client.client.post(f"/api/environments/{env['id']}/test-login")

        assert response.status_code == 200
        body = response.json()
        assert body["ok"] is False
        assert body["message"].startswith("登录失败：")
        assert "500" in body["message"] and "账号已禁用" in body["message"]

    def test_reports_an_http_failure_of_the_login_call(self, app_client, project, login_endpoint):
        env = _create(app_client, project["id"], login_config=dict(LOGIN_CONFIG))
        login_endpoint.reply(status_code=502)

        response = app_client.client.post(f"/api/environments/{env['id']}/test-login")

        assert response.status_code == 200
        body = response.json()
        assert body["ok"] is False
        assert body["message"].startswith("登录失败：") and "502" in body["message"]
        assert login_endpoint.close_calls == 1

    def test_session_mode_reports_the_kept_cookies(self, app_client, project, login_endpoint):
        env = _create(app_client, project["id"], login_config={**LOGIN_CONFIG, "login_mode": "session"})
        login_endpoint.reply(json_body={"status": 1}, cookies=[("PHPSESSID", "abc123"), ("csrftoken", "t9")])

        response = app_client.client.post(f"/api/environments/{env['id']}/test-login")

        assert response.status_code == 200
        assert response.json() == {
            "ok": True,
            "message": "登录成功（session 模式），已保持 2 个 Cookie：PHPSESSID, csrftoken",
            "base_url": BASE_URL,
        }
        assert login_endpoint.close_calls == 1

    def test_session_mode_reports_when_no_cookie_was_kept(self, app_client, project, login_endpoint):
        env = _create(app_client, project["id"], login_config={**LOGIN_CONFIG, "login_mode": "session"})
        login_endpoint.reply(json_body={"status": 1})

        response = app_client.client.post(f"/api/environments/{env['id']}/test-login")

        assert response.status_code == 200
        assert response.json()["message"] == "登录成功（session 模式），已保持 0 个 Cookie：无"

    def test_session_mode_reports_a_mismatching_success_feature(self, app_client, project, login_endpoint):
        env = _create(app_client, project["id"], login_config={
            **LOGIN_CONFIG, "login_mode": "session",
            "login_check_jsonpath": "$.status", "login_check_value": "1"})
        login_endpoint.reply(json_body={"status": 0})

        response = app_client.client.post(f"/api/environments/{env['id']}/test-login")

        assert response.status_code == 200
        body = response.json()
        assert body["ok"] is False
        assert body["message"].startswith("登录失败：登录成功特征不匹配")

    def test_session_mode_reports_an_http_failure(self, app_client, project, login_endpoint):
        env = _create(app_client, project["id"], login_config={**LOGIN_CONFIG, "login_mode": "session"})
        login_endpoint.reply(status_code=500)

        response = app_client.client.post(f"/api/environments/{env['id']}/test-login")

        assert response.status_code == 200
        body = response.json()
        assert body["ok"] is False
        assert body["message"].startswith("登录失败：登录接口 HTTP 500")

    def test_skips_when_no_login_body_is_configured(self, app_client, project, login_endpoint):
        env = _create(app_client, project["id"], login_config={"login_path": "/api/login"})

        response = app_client.client.post(f"/api/environments/{env['id']}/test-login")

        assert response.status_code == 200
        assert response.json() == {"ok": False, "message": "未配置登录请求体，跳过测试"}
        assert login_endpoint.requests == []

    def test_skips_when_login_is_switched_off(self, app_client, project, login_endpoint):
        """免登录环境：login() 什么也不做，此前照样回「登录成功，token 已注入」（REL-21）"""
        env = _create(app_client, project["id"], login_config={**LOGIN_CONFIG, "enabled": False})

        response = app_client.client.post(f"/api/environments/{env['id']}/test-login")

        assert response.status_code == 200
        assert response.json() == {"ok": False, "message": "本环境已关闭登录（免登录），跳过测试"}
        assert login_endpoint.requests == []

    def test_a_failing_session_close_does_not_hide_the_outcome(self, app_client, project, login_endpoint):
        env = _create(app_client, project["id"], login_config=dict(LOGIN_CONFIG))
        login_endpoint.reply(json_body={"token": "T" * 40})
        login_endpoint.close_error = RuntimeError("close failed")

        response = app_client.client.post(f"/api/environments/{env['id']}/test-login")

        assert response.status_code == 200
        assert response.json()["ok"] is True
        assert login_endpoint.close_calls == 1

    def test_unknown_environment_is_404(self, app_client, login_endpoint):
        response = app_client.client.post("/api/environments/999/test-login")

        assert response.status_code == 404
        assert response.json() == {"detail": "环境不存在"}
        assert login_endpoint.requests == []


# ==================== 测试加解密 ====================
def _cipher_config(*pairs):
    return {"key_pairs": [{"name": name, "public_key": pair.public, "private_key": pair.private}
                          for name, pair in pairs]}


class TestTestCipher:
    def test_self_check_passes_for_the_first_pair_and_adapts_the_segment_size(self, app_client, project, keys):
        env = _create(app_client, project["id"], cipher_config=_cipher_config(("k1", keys.k1), ("k2", keys.k2)))

        response = app_client.client.post(f"/api/environments/{env['id']}/test-cipher")

        assert response.status_code == 200
        assert response.json() == {
            "ok": True,
            "message": "密钥对「k1」自检通过：2048 位密钥，600 字节样本每段 244 字节、共 3 段"
                       "加密 → 解密还原一致，公私钥配对正确（密文 1024 字符 Base64）",
            "sample_cipher_len": 1024,
            "key_size": 2048,
        }

    def test_a_1024_bit_key_is_checked_with_shorter_segments(self, app_client, project):
        small = _make_pair(1024)
        env = _create(app_client, project["id"], cipher_config=_cipher_config(("small", small)))

        response = app_client.client.post(f"/api/environments/{env['id']}/test-cipher", json={"name": "small"})

        assert response.status_code == 200
        assert response.json() == {
            "ok": True,
            "message": "密钥对「small」自检通过：1024 位密钥，600 字节样本每段 117 字节、共 6 段"
                       "加密 → 解密还原一致，公私钥配对正确（密文 1024 字符 Base64）",
            "sample_cipher_len": 1024,
            "key_size": 1024,
        }

    def test_selects_the_pair_by_name_ignoring_surrounding_space(self, app_client, project, keys):
        env = _create(app_client, project["id"], cipher_config=_cipher_config(("k1", keys.k1), ("k2", keys.k2)))

        response = app_client.client.post(f"/api/environments/{env['id']}/test-cipher", json={"name": "  k2 "})

        assert response.status_code == 200
        assert response.json()["ok"] is True
        assert "密钥对「k2」自检通过" in response.json()["message"]

    @pytest.mark.parametrize("payload", [None, {}, {"name": "   "}])
    def test_an_empty_name_means_the_first_pair(self, app_client, project, keys, payload):
        env = _create(app_client, project["id"], cipher_config=_cipher_config(("k1", keys.k1), ("k2", keys.k2)))

        response = app_client.client.post(f"/api/environments/{env['id']}/test-cipher", json=payload)

        assert response.status_code == 200
        assert "密钥对「k1」自检通过" in response.json()["message"]

    @pytest.mark.parametrize("cipher_config", [None, {}])
    def test_reports_when_no_key_pair_is_configured(self, app_client, project, cipher_config):
        env = _create(app_client, project["id"], cipher_config=cipher_config)

        response = app_client.client.post(f"/api/environments/{env['id']}/test-cipher")

        assert response.status_code == 200
        assert response.json() == {"ok": False, "message": "未配置密钥对，请先在本页「加密配置」录入并保存"}

    def test_reports_an_unknown_name_and_lists_what_is_configured(self, app_client, project, keys):
        env = _create(app_client, project["id"], cipher_config=_cipher_config(("k1", keys.k1), ("k2", keys.k2)))

        response = app_client.client.post(f"/api/environments/{env['id']}/test-cipher", json={"name": "nope"})

        assert response.status_code == 200
        assert response.json() == {
            "ok": False, "message": "未找到名为「nope」的密钥对，本环境已配置：k1、k2"}

    def test_reports_a_pair_without_a_private_key(self, app_client, project, keys):
        half = SimpleNamespace(public=keys.k1.public, private=None)
        env = _create(app_client, project["id"], cipher_config=_cipher_config(("half", half)))

        response = app_client.client.post(f"/api/environments/{env['id']}/test-cipher")

        assert response.status_code == 200
        body = response.json()
        assert body["ok"] is False
        assert "公钥与私钥都需录入" in body["message"]

    def test_reports_a_mismatched_pair(self, app_client, project, keys):
        mixed = SimpleNamespace(public=keys.k1.public, private=keys.k2.private)
        env = _create(app_client, project["id"], cipher_config=_cipher_config(("mixed", mixed)))

        response = app_client.client.post(f"/api/environments/{env['id']}/test-cipher")

        assert response.status_code == 200
        body = response.json()
        assert body["ok"] is False
        assert "配对" in body["message"]

    def test_reports_unparsable_key_material_with_the_next_step(self, app_client, project, keys):
        broken = SimpleNamespace(public="not-a-key@@@", private=keys.k2.private)
        env = _create(app_client, project["id"], cipher_config=_cipher_config(("broken", broken)))

        response = app_client.client.post(f"/api/environments/{env['id']}/test-cipher")

        assert response.status_code == 200
        body = response.json()
        assert body["ok"] is False
        assert "公钥" in body["message"]

    @pytest.mark.parametrize("broken", ["public", "private"])
    def test_key_material_that_is_not_text_is_reported_not_a_server_error(self, app_client, project, keys, broken):
        """密钥材料存成了数字：说清楚是哪一把、怎么办。此前回的是「'int' object has no attribute 'strip'」"""
        kind = "公钥" if broken == "public" else "私钥"
        pair = {"name": "bad", "public_key": keys.k1.public, "private_key": keys.k1.private}
        pair["public_key" if broken == "public" else "private_key"] = 123
        env = _create(app_client, project["id"], cipher_config={"key_pairs": [pair]})

        response = app_client.client.post(f"/api/environments/{env['id']}/test-cipher")

        assert response.status_code == 200
        assert response.json() == {"ok": False, "message": (
            f"{kind}不是文本（配置里存的是 int），请重新粘贴 PEM 或 Base64 密钥材料")}

    def test_unknown_environment_is_404(self, app_client):
        response = app_client.client.post("/api/environments/999/test-cipher")

        assert response.status_code == 404
        assert response.json() == {"detail": "环境不存在"}


# ==================== 回调验签 ====================
class TestVerifyCallback:
    def _verify(self, app_client, env_id, payload=CALLBACK, key_name=""):
        return app_client.client.post(f"/api/environments/{env_id}/verify-callback",
                                      json={"key_name": key_name, "payload": payload})

    def test_a_valid_signature_passes_and_returns_the_rebuilt_string(self, app_client, project, keys):
        env = _create(app_client, project["id"], cipher_config=_cipher_config(("k1", keys.k1)))
        signed = {**CALLBACK, "sign": _rsa2_sign(CANONICAL, keys.k1.private)}

        response = self._verify(app_client, env["id"], signed)

        assert response.status_code == 200
        assert response.json() == {"passed": True, "canonical_string": CANONICAL,
                                   "items_json": ITEMS_JSON, "reason": ""}

    def test_key_name_picks_the_verifying_key_ignoring_surrounding_space(self, app_client, project, keys):
        env = _create(app_client, project["id"], cipher_config=_cipher_config(("k1", keys.k1), ("k2", keys.k2)))
        signed = {**CALLBACK, "sign": _rsa2_sign(CANONICAL, keys.k2.private)}

        default_key = self._verify(app_client, env["id"], signed)
        named_key = self._verify(app_client, env["id"], signed, key_name=" k2 ")

        assert default_key.json()["passed"] is False, "留空取第一对：k2 的签名用 k1 验不过"
        assert named_key.status_code == 200
        assert named_key.json()["passed"] is True

    def test_a_tampered_payload_fails_and_returns_what_was_rebuilt(self, app_client, project, keys):
        env = _create(app_client, project["id"], cipher_config=_cipher_config(("k1", keys.k1)))
        tampered = {**CALLBACK, "batchNo": "CUS-B-9999", "sign": _rsa2_sign(CANONICAL, keys.k1.private)}

        response = self._verify(app_client, env["id"], tampered)

        assert response.status_code == 200
        body = response.json()
        assert body["passed"] is False
        assert body["canonical_string"] == CANONICAL.replace("CUS-B-1000", "CUS-B-9999")
        assert body["items_json"] == ITEMS_JSON
        assert body["reason"].startswith("验签不通过：签名与重建原串不匹配")

    @pytest.mark.parametrize("sign", [None, 123, "   "], ids=["absent", "not-a-string", "blank"])
    def test_a_payload_without_a_usable_sign_fails_but_still_returns_the_rebuilt_string(
            self, app_client, project, keys, sign):
        env = _create(app_client, project["id"], cipher_config=_cipher_config(("k1", keys.k1)))
        payload = CALLBACK if sign is None else {**CALLBACK, "sign": sign}

        response = self._verify(app_client, env["id"], payload)

        assert response.status_code == 200
        assert response.json() == {"passed": False, "canonical_string": CANONICAL,
                                   "reason": "报文中没有 sign 字段（或不是字符串），无法验签"}

    def test_a_signature_made_with_another_key_fails(self, app_client, project, keys):
        env = _create(app_client, project["id"], cipher_config=_cipher_config(("k1", keys.k1)))
        signed = {**CALLBACK, "sign": _rsa2_sign(CANONICAL, keys.k2.private)}

        response = self._verify(app_client, env["id"], signed)

        assert response.status_code == 200
        assert response.json()["passed"] is False

    @pytest.mark.parametrize("cipher_config", [None, {}])
    def test_reports_when_no_key_pair_is_configured(self, app_client, project, cipher_config):
        env = _create(app_client, project["id"], cipher_config=cipher_config)

        response = self._verify(app_client, env["id"])

        assert response.status_code == 200
        assert response.json() == {
            "passed": False, "canonical_string": "",
            "reason": "本环境未配置密钥对，请先在「环境编辑 → 加密配置」录入验签公钥"}

    def test_reports_an_unknown_key_name(self, app_client, project, keys):
        env = _create(app_client, project["id"], cipher_config=_cipher_config(("k1", keys.k1)))

        response = self._verify(app_client, env["id"], key_name="nope")

        assert response.status_code == 200
        assert response.json() == {
            "passed": False, "canonical_string": "",
            "reason": "未找到名为「nope」的密钥对，本环境已配置：k1"}

    def test_reports_a_pair_without_a_public_key(self, app_client, project, keys):
        private_only = SimpleNamespace(public="", private=keys.k1.private)
        env = _create(app_client, project["id"], cipher_config=_cipher_config(("k1", private_only)))

        response = self._verify(app_client, env["id"])

        assert response.status_code == 200
        assert response.json() == {
            "passed": False, "canonical_string": "",
            "reason": "密钥对「k1」缺少公钥（验签用公钥），请到环境编辑补录"}

    def test_reports_a_public_key_that_is_not_text(self, app_client, project):
        """公钥存成了数字：验签不通过、说明原因。此前是 500（REL-22）"""
        env = _create(app_client, project["id"], cipher_config={
            "key_pairs": [{"name": "bad", "public_key": 123, "private_key": None}]})
        signed = {**CALLBACK, "sign": "not-base64"}

        response = self._verify(app_client, env["id"], signed)

        assert response.status_code == 200
        assert response.json() == {
            "passed": False, "canonical_string": CANONICAL,
            "reason": "公钥不是文本（配置里存的是 int），请重新粘贴 PEM 或 Base64 密钥材料"}

    def test_reports_an_unparsable_public_key(self, app_client, project, keys):
        broken = SimpleNamespace(public="not-a-key@@@", private=None)
        env = _create(app_client, project["id"], cipher_config=_cipher_config(("k1", broken)))
        signed = {**CALLBACK, "sign": _rsa2_sign(CANONICAL, keys.k1.private)}

        response = self._verify(app_client, env["id"], signed)

        assert response.status_code == 200
        body = response.json()
        assert body["passed"] is False
        assert body["canonical_string"] == CANONICAL
        assert "公钥" in body["reason"]

    def test_payload_is_required(self, app_client, project, keys):
        env = _create(app_client, project["id"], cipher_config=_cipher_config(("k1", keys.k1)))

        response = app_client.client.post(f"/api/environments/{env['id']}/verify-callback", json={"key_name": "k1"})

        assert response.status_code == 422
        assert response.json() == {"code": "validation_error", "detail": "payload: Field required"}

    def test_unknown_environment_is_404(self, app_client):
        response = app_client.client.post("/api/environments/999/verify-callback", json={"payload": CALLBACK})

        assert response.status_code == 404
        assert response.json() == {"detail": "环境不存在"}
