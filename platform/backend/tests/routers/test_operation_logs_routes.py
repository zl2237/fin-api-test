"""操作日志路由（routers/operation_logs.py，仅管理员可访问）：筛选查询与按保留天数清理。

真实的 app.main:app 跑在一次性内存 SQLite 上，经 TestClient 调真实路由。日志行是别的路由在
增删改时写下的，这里大多用 ORM 直接造：created_at 用「多久之前」表示，相对 now() 取整天的偏移、
边界留足余量——清理按 datetime.now() 算截止时间，写死时间会随运行时刻漂移。
另有一条端到端用例：经接口做的改动真的会出现在日志里。
"""
from datetime import datetime, timedelta

import pytest

from app import models

TESTER = 1  # conftest 登录替身 tester 的 id
DEFAULT_LOG = {"user_id": TESTER, "username": "tester", "action": "create", "target_type": "project",
               "target_id": 1, "target_name": "订单系统", "detail": None}


@pytest.fixture()
def tester(app_client):
    """登录替身在库里的用户行。"""
    with app_client.factory() as db:
        db.add(models.User(id=TESTER, username="tester", name="测试员", role="admin", password_hash="x"))
        db.commit()
    return TESTER


@pytest.fixture()
def member(app_client):
    app_client.app.dependency_overrides[app_client.get_current_user] = lambda: models.User(
        id=99, username="member", name="成员", role="member")
    return app_client


def _add_logs(app_client, *specs):
    """每项是一行日志的覆盖值；age 表示「多久之前」写的。"""
    now = datetime.now()
    with app_client.factory() as db:
        for spec in specs:
            fields = {**DEFAULT_LOG, **spec}
            fields["created_at"] = now - fields.pop("age", timedelta(0))
            db.add(models.OperationLog(**fields))
        db.commit()


def _rows(app_client, model, *fields):
    """把一张表的若干列取成列表（按 id 升序；只取一列时直接给值）。"""
    with app_client.factory() as db:
        rows = [[getattr(row, field) for field in fields]
                for row in db.query(model).order_by(model.id).all()]
    return [values[0] for values in rows] if len(fields) == 1 else [tuple(values) for values in rows]


class TestAccess:
    def test_members_are_refused_and_nothing_is_cleaned_up(self, app_client, member):
        _add_logs(app_client, {"age": timedelta(days=40)})

        listing = app_client.client.get("/api/operation-logs")
        cleanup = app_client.client.delete("/api/operation-logs/cleanup")

        assert listing.status_code == 403 and cleanup.status_code == 403
        assert cleanup.json() == {"detail": "需要管理员权限"}
        assert _rows(app_client, models.OperationLog, "id") == [1]

    @pytest.mark.parametrize("method, path", [
        ("get", "/api/operation-logs"), ("delete", "/api/operation-logs/cleanup")])
    def test_unauthenticated_requests_are_refused(self, app_client, method, path):
        app_client.app.dependency_overrides.pop(app_client.get_current_user)

        response = app_client.client.request(method.upper(), path)

        assert response.status_code == 401
        assert response.json() == {"detail": "未登录或登录已过期"}


class TestList:
    def test_an_empty_log_lists_nothing(self, app_client):
        assert app_client.client.get("/api/operation-logs").json() == []

    def test_lists_the_newest_first_with_every_column(self, app_client, tester):
        _add_logs(app_client,
                  {"action": "create", "target_id": 1, "target_name": "订单系统"},
                  {"action": "delete", "target_type": "environment", "target_id": 3, "target_name": "test",
                   "user_id": 2, "username": "other", "detail": "定时任务一并删除"})

        response = app_client.client.get("/api/operation-logs")

        assert response.status_code == 200
        logs = response.json()
        assert [(log["id"], log["action"], log["target_type"], log["target_id"], log["target_name"],
                 log["user_id"], log["username"], log["detail"]) for log in logs] == [
            (2, "delete", "environment", 3, "test", 2, "other", "定时任务一并删除"),
            (1, "create", "project", 1, "订单系统", TESTER, "tester", None)]
        assert datetime.fromisoformat(logs[0]["created_at"]) <= datetime.now()

    @pytest.mark.parametrize("params, expected", [
        # 列表新的在前
        ({"action": "delete"}, ["删项目", "删环境"]),
        ({"target_type": "project"}, ["改项目", "删项目"]),
        ({"user_id": 2}, ["删项目"]),
        ({"action": "delete", "user_id": 2}, ["删项目"]),
        ({"action": "delete", "target_type": "environment", "user_id": TESTER}, ["删环境"]),
        ({"target_type": "project", "user_id": TESTER}, ["改项目"]),
        ({"user_id": 999}, []),
    ])
    def test_filters_by_action_target_and_operator_and_combines_them(self, app_client, tester, params, expected):
        _add_logs(app_client,
                  {"action": "create", "target_type": "environment", "target_id": 1, "target_name": "建环境"},
                  {"action": "delete", "target_type": "environment", "target_id": 1, "target_name": "删环境"},
                  {"action": "delete", "target_type": "project", "target_id": 2, "target_name": "删项目",
                   "user_id": 2, "username": "other"},
                  {"action": "update", "target_type": "project", "target_id": 2, "target_name": "改项目"})

        response = app_client.client.get("/api/operation-logs", params=params)

        assert response.status_code == 200
        assert [log["target_name"] for log in response.json()] == expected

    def test_filters_by_time_window(self, app_client, tester):
        hour = timedelta(hours=1)
        _add_logs(app_client,
                  {"target_name": "一小时前", "age": hour},
                  {"target_name": "五小时前", "age": 5 * hour},
                  {"target_name": "三十小时前", "age": 30 * hour})
        six_hours_ago = (datetime.now() - 6 * hour).isoformat()
        two_hours_ago = (datetime.now() - 2 * hour).isoformat()

        def names(**params):
            return [log["target_name"] for log in app_client.client.get("/api/operation-logs", params=params).json()]

        assert names(start_time=six_hours_ago, end_time=two_hours_ago) == ["五小时前"]
        assert names(start_time=six_hours_ago) == ["五小时前", "一小时前"]
        assert names(end_time=two_hours_ago) == ["三十小时前", "五小时前"]

    def test_returns_at_most_the_requested_number(self, app_client, tester):
        _add_logs(app_client, *[{"target_id": i, "target_name": f"项目{i}"} for i in range(1, 6)])

        response = app_client.client.get("/api/operation-logs", params={"limit": 2})

        assert [log["target_name"] for log in response.json()] == ["项目5", "项目4"]

    def test_defaults_to_the_most_recent_hundred(self, app_client, tester):
        _add_logs(app_client, *[{"target_id": i, "target_name": f"项目{i}"} for i in range(1, 104)])

        logs = app_client.client.get("/api/operation-logs").json()

        assert len(logs) == 100
        assert (logs[0]["target_name"], logs[-1]["target_name"]) == ("项目103", "项目4")

    @pytest.mark.parametrize("params", [{"limit": "many"}, {"start_time": "not-a-time"}])
    def test_rejects_parameters_that_cannot_be_parsed(self, app_client, tester, params):
        response = app_client.client.get("/api/operation-logs", params=params)

        assert response.status_code == 422
        assert response.json()["code"] == "validation_error"


class TestCleanup:
    def test_deletes_logs_older_than_the_default_thirty_days(self, app_client, tester):
        _add_logs(app_client,
                  {"target_name": "今天", "age": timedelta(hours=1)},
                  {"target_name": "29天前", "age": timedelta(days=29)},
                  {"target_name": "31天前", "age": timedelta(days=31)},
                  {"target_name": "40天前", "age": timedelta(days=40)})

        response = app_client.client.delete("/api/operation-logs/cleanup")

        assert response.status_code == 200
        assert response.json() == {"message": "已清理 2 条 30 天前的操作日志", "deleted": 2, "days": 30}
        assert _rows(app_client, models.OperationLog, "target_name") == ["今天", "29天前"]

    def test_honours_a_custom_retention(self, app_client, tester):
        _add_logs(app_client, {"target_name": "3天前", "age": timedelta(days=3)},
                  {"target_name": "8天前", "age": timedelta(days=8)})

        response = app_client.client.delete("/api/operation-logs/cleanup", params={"days": 7})

        assert response.status_code == 200
        assert response.json() == {"message": "已清理 1 条 7 天前的操作日志", "deleted": 1, "days": 7}
        assert _rows(app_client, models.OperationLog, "target_name") == ["3天前"]

    def test_nothing_to_delete_still_reports_zero(self, app_client, tester):
        _add_logs(app_client, {"target_name": "今天", "age": timedelta(hours=1)})

        response = app_client.client.delete("/api/operation-logs/cleanup")

        assert response.status_code == 200
        assert response.json() == {"message": "已清理 0 条 30 天前的操作日志", "deleted": 0, "days": 30}
        assert _rows(app_client, models.OperationLog, "target_name") == ["今天"]

    @pytest.mark.parametrize("days", [0, -1])
    def test_rejects_a_retention_shorter_than_one_day_and_touches_nothing(self, app_client, tester, days):
        _add_logs(app_client, {"target_name": "40天前", "age": timedelta(days=40)})

        response = app_client.client.delete("/api/operation-logs/cleanup", params={"days": days})

        assert response.status_code == 400
        assert response.json() == {"detail": "天数必须大于 0"}
        assert _rows(app_client, models.OperationLog, "target_name") == ["40天前"]

    def test_rejects_a_retention_that_is_not_a_number(self, app_client, tester):
        response = app_client.client.delete("/api/operation-logs/cleanup", params={"days": "month"})

        assert response.status_code == 422
        assert response.json()["code"] == "validation_error"


class TestWrittenByOtherRoutes:
    def test_changes_made_through_the_api_show_up_in_the_log(self, app_client, tester):
        client = app_client.client
        project = client.post("/api/projects", json={"name": "订单系统"}).json()
        client.put(f"/api/projects/{project['id']}", json={"name": "订单中台"})
        client.delete(f"/api/projects/{project['id']}")

        logs = client.get("/api/operation-logs", params={"target_type": "project"}).json()

        assert [(log["action"], log["target_type"], log["target_id"], log["target_name"],
                 log["user_id"], log["username"]) for log in logs] == [
            ("delete", "project", project["id"], "订单中台", TESTER, "tester"),
            ("update", "project", project["id"], "订单中台", TESTER, "tester"),
            ("create", "project", project["id"], "订单系统", TESTER, "tester")]
