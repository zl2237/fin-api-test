"""项目归属（审计 SEC-04）：删除项目、删除环境只有管理员或项目的创建人能做；项目创建人还能吊销本项目的
API 密钥、清理本项目的执行记录。此前任何一个成员都能删任何项目、任何环境。

真实的 app.main:app 跑在一次性内存 SQLite 上；登录用 conftest 的替身换成不同的人。
"""
from datetime import datetime, timedelta

from types import SimpleNamespace

import pytest

from app import models

ADMIN, OWNER, OTHER = 1, 2, 3
NAMES = {ADMIN: "管理员", OWNER: "创建人", OTHER: "别的成员"}
NO = {"detail": "只有管理员或项目的创建人能删除项目"}
NO_ENV = {"detail": "只有管理员或项目的创建人能删除环境"}


class World(SimpleNamespace):
    """夹具交回来的东西：既能 world.client，也能 world["a"]"""

    def __getitem__(self, key):
        return getattr(self, key)


def _as(world, user_id, role="member"):
    world.app.dependency_overrides[world.get_current_user] = lambda: models.User(
        id=user_id, username=f"u{user_id}", name=NAMES.get(user_id, f"u{user_id}"), role=role)


@pytest.fixture()
def people(app_client):
    """owner 建了项目 A（带一个环境、一把 other 建的密钥、一个用例和它的两条执行记录）；other 建了项目 B（一条旧记录）"""
    with app_client.factory() as db:
        db.add_all([models.User(id=ADMIN, username="boss", password_hash="x", name=NAMES[ADMIN], role="admin"),
                    models.User(id=OWNER, username="owner", password_hash="x", name=NAMES[OWNER], role="member"),
                    models.User(id=OTHER, username="other", password_hash="x", name=NAMES[OTHER], role="member")])
        db.commit()
        a = models.Project(name="A", created_by=OWNER, updated_by=OWNER)
        b = models.Project(name="B", created_by=OTHER, updated_by=OTHER)
        db.add_all([a, b])
        db.commit()
        db.add(models.Environment(project_id=a.id, name="a-test", base_url="http://sut", created_by=OWNER))
        db.add(models.ApiKey(project_id=a.id, name="ci", key_hash="h" * 64, key_prefix="fin_ci", created_by=OTHER))
        case_a = models.TestCase(project_id=a.id, name="用例A", dag_config={"nodes": [], "edges": []}, created_by=OWNER)
        case_b = models.TestCase(project_id=b.id, name="用例B", dag_config={"nodes": [], "edges": []}, created_by=OTHER)
        db.add_all([case_a, case_b])
        db.commit()
        old = datetime.now() - timedelta(days=40)
        db.add_all([
            models.ExecutionRecord(case_id=case_a.id, status="success", started_at=old, summary={}),
            models.ExecutionRecord(case_id=case_a.id, status="success", started_at=datetime.now(), summary={}),
            models.ExecutionRecord(case_id=case_b.id, status="success", started_at=old, summary={}),
        ])
        db.commit()
        a_id, b_id = a.id, b.id                      # 会话关掉之前先把 id 读出来
        env_id = db.query(models.Environment).filter(models.Environment.project_id == a_id).one().id
        key_id = db.query(models.ApiKey).filter(models.ApiKey.project_id == a_id).one().id
    return World(a=a_id, b=b_id, env=env_id, key=key_id, app=app_client.app, client=app_client.client,
                           factory=app_client.factory, get_current_user=app_client.get_current_user)


def _names(app_client):
    with app_client.factory() as db:
        return sorted(name for (name,) in db.query(models.Project.name))


def _record_count(app_client, project_id):
    with app_client.factory() as db:
        return (db.query(models.ExecutionRecord)
                .join(models.TestCase, models.TestCase.id == models.ExecutionRecord.case_id)
                .filter(models.TestCase.project_id == project_id).count())


class TestProjectDeletion:
    def test_an_admin_can_delete_any_project(self, people):
        _as(people, ADMIN, "admin")

        response = people.client.delete(f"/api/projects/{people['a']}")

        assert (response.status_code, response.json()) == (200, {"message": "已删除"})
        assert _names(people) == ["B"]

    def test_the_creator_can_delete_their_own_project(self, people):
        _as(people, OWNER)

        response = people.client.delete(f"/api/projects/{people['a']}")

        assert response.status_code == 200, response.text
        assert _names(people) == ["B"]

    def test_another_member_cannot_delete_it(self, people):
        """此前任何一个成员都能删任何项目"""
        _as(people, OTHER)

        response = people.client.delete(f"/api/projects/{people['a']}")

        assert (response.status_code, response.json()) == (403, NO)
        assert _names(people) == ["A", "B"]

    def test_a_new_project_belongs_to_whoever_created_it(self, people):
        _as(people, OTHER)

        created = people.client.post("/api/projects", json={"name": "新项目"})
        listed = people.client.get("/api/projects").json()

        assert created.status_code == 200, created.text
        assert created.json()["owner_id"] == OTHER
        assert [(row["name"], row["owner_id"]) for row in listed if row["name"] == "新项目"] == [("新项目", OTHER)]

    def test_the_recorded_owner_wins_over_the_creator_column(self, app_client, people):
        """归属以 owner_id 为准（存量迁移、以后移交都用它）；它为空时才退回看创建人"""
        _as(people, OTHER)
        with app_client.factory() as db:
            db.get(models.Project, people["a"]).owner_id = OTHER
            db.commit()

        assert people.client.delete(f"/api/projects/{people['a']}").status_code == 200

    def test_a_project_with_no_recorded_owner_falls_back_to_its_creator(self, app_client, people):
        """迁移之后、重启之前旧代码建的项目没有归属：创建人照样能删"""
        _as(people, OWNER)
        with app_client.factory() as db:
            db.get(models.Project, people["a"]).owner_id = None
            db.commit()

        assert people.client.delete(f"/api/projects/{people['a']}").status_code == 200


class TestEnvironmentDeletion:
    def test_an_admin_can_delete_any_environment(self, people):
        _as(people, ADMIN, "admin")

        response = people.client.delete(f"/api/environments/{people['env']}")

        assert response.status_code == 200, response.text

    def test_the_owner_of_its_project_can_delete_it(self, people):
        _as(people, OWNER)

        response = people.client.delete(f"/api/environments/{people['env']}")

        assert response.status_code == 200, response.text

    def test_another_member_cannot_delete_it(self, people):
        _as(people, OTHER)

        response = people.client.delete(f"/api/environments/{people['env']}")

        assert (response.status_code, response.json()) == (403, NO_ENV)
        with people.factory() as db:
            assert db.get(models.Environment, people["env"]) is not None


    def test_an_environment_with_no_project_is_admin_only(self, app_client, people):
        with app_client.factory() as db:
            db.add(models.Environment(name="孤儿", base_url="http://sut", project_id=None))
            db.commit()
            orphan_id = db.query(models.Environment).filter(models.Environment.name == "孤儿").one().id
        client = app_client.client

        _as(people, OWNER)
        assert client.delete(f"/api/environments/{orphan_id}").status_code == 403

        _as(people, ADMIN, "admin")
        assert client.delete(f"/api/environments/{orphan_id}").status_code == 200


class TestHandingAProjectOver:
    def test_an_admin_can_hand_a_project_to_someone_else(self, people):
        """创建人离职、或要把项目换个人管：此前没有任何办法改归属（PUT 带 owner_id 被静默忽略）"""
        _as(people, ADMIN, "admin")

        response = people.client.put(f"/api/projects/{people['a']}", json={"owner_id": OTHER})

        assert response.status_code == 200, response.text
        assert response.json()["owner_id"] == OTHER
        _as(people, OWNER)                                       # 原来的创建人：不再是他的
        assert people.client.delete(f"/api/projects/{people['a']}").status_code == 403
        _as(people, OTHER)                                       # 接手的：环境和项目都能管
        assert people.client.delete(f"/api/environments/{people['env']}").status_code == 200

    def test_a_member_cannot_hand_it_over(self, people):
        _as(people, OWNER)                                       # 自己就是创建人也不行

        response = people.client.put(f"/api/projects/{people['a']}", json={"owner_id": OTHER})

        assert (response.status_code, response.json()) == (403, {"detail": "只有管理员能移交项目"})
        with people.factory() as db:
            assert db.get(models.Project, people["a"]).owner_id is None          # 没动

    def test_handing_it_to_someone_who_does_not_exist_is_refused(self, people):
        _as(people, ADMIN, "admin")

        response = people.client.put(f"/api/projects/{people['a']}", json={"owner_id": 999})

        assert (response.status_code, response.json()) == (404, {"detail": "要移交给的用户不存在"})

    def test_the_form_that_sends_no_owner_changes_nothing(self, people):
        """编辑表单不带 owner_id：照旧只改名和描述"""
        _as(people, OWNER)

        response = people.client.put(f"/api/projects/{people['a']}", json={"name": "新名字", "description": "说明"})

        assert response.status_code == 200, response.text
        assert response.json()["owner_id"] is None and response.json()["name"] == "新名字"

    def test_deleting_the_owner_hands_their_projects_to_the_admin_who_did_it(self, people):
        """删掉一个建过项目的成员：他的项目移交给操作的管理员（回话里说），
        不然这些项目以后只有管理员能管，而且谁也改不了归属"""
        _as(people, ADMIN, "admin")

        response = people.client.delete("/api/users/2")

        assert (response.status_code, response.json()) == (200, {"message": "已删除；其名下 1 个项目已移交给你"})
        with people.factory() as db:
            assert db.get(models.Project, people["a"]).owner_id == ADMIN


class TestApiKeyRevocation:
    def test_the_project_owner_can_revoke_a_key_they_did_not_create(self, people):
        _as(people, OWNER)

        response = people.client.delete(f"/api/api-keys/{people['key']}")

        assert (response.status_code, response.json()) == (200, {"message": "已吊销"})

    def test_a_member_who_owns_neither_the_key_nor_the_project_cannot(self, people):
        _as(people, 4)

        response = people.client.delete(f"/api/api-keys/{people['key']}")

        assert response.status_code == 403
        with people.factory() as db:
            assert db.get(models.ApiKey, people["key"]) is not None

    def test_creating_a_key_is_still_open_to_every_member(self, people):
        """密钥以创建人身份行事，成员本来就能做的一切它并不多什么：不改"""
        _as(people, OTHER)

        response = people.client.post("/api/api-keys", json={"project_id": people["a"], "name": "mine"})

        assert response.status_code == 200, response.text


class TestCleanup:
    def test_the_project_owner_cleans_only_their_own_project(self, people):
        _as(people, OWNER)

        response = people.client.delete("/api/executions/cleanup", params={"days": 30, "project_id": people["a"]})

        assert response.status_code == 200, response.text
        assert response.json()["deleted"] == 1
        assert (_record_count(people, people["a"]), _record_count(people, people["b"])) == (1, 1)   # 自己的旧的没了，别处没动

    def test_another_member_cannot_clean_that_project(self, people):
        _as(people, OTHER)

        response = people.client.delete("/api/executions/cleanup", params={"days": 30, "project_id": people["a"]})

        assert (response.status_code, response.json()) == (403, {"detail": "只有管理员或项目的创建人能清理这个项目的执行记录"})
        assert _record_count(people, people["a"]) == 2

    def test_without_a_project_it_is_still_admin_only(self, people):
        _as(people, OWNER)

        response = people.client.delete("/api/executions/cleanup", params={"days": 30})

        assert (response.status_code, response.json()) == (403, {"detail": "需要管理员权限"})
        assert _record_count(people, people["a"]) == 2

    def test_an_admin_can_scope_the_cleanup_to_one_project(self, people):
        _as(people, ADMIN, "admin")

        response = people.client.delete("/api/executions/cleanup", params={"days": 30, "project_id": people["b"]})

        assert response.status_code == 200, response.text
        assert (_record_count(people, people["a"]), _record_count(people, people["b"])) == (2, 0)
