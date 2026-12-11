"""回滚改成原地恢复（RISK_BACKLOG DATA-12、DATA-13、DATA-14 的根因）。

回滚此前是「删光重建、id 全换」：画布节点上记的接口 id 回滚后全部失效（运行时按节点配置取接口，
不受影响；编排页按画布里的 id 找接口，对不上），数据集 / 定时任务 / 方案成员 / 跨项目绑定
都要跟着删了重建。现在还在的接口 / 用例 / 分组就地改回快照的内容，id 不变；快照里没有的才删，
有而现在没有的才建；画布节点跟着指向恢复后的接口。

真实模型 + 开着外键约束的内存 SQLite，会话和应用一样关掉自动 flush。
"""
import pytest
from sqlalchemy.orm import sessionmaker

from app import models
from app.crud import versions
from tests import rollback_world as w

USER = 42      # 执行回滚的人


@pytest.fixture()
def db(make_sqlite_engine):
    engine = make_sqlite_engine()
    models.Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine, autoflush=False)()
    yield session
    session.close()
    engine.dispose()


def _canvas_node(case_row, node_id):
    return next(node for node in case_row.dag_config["nodes"] if node["id"] == node_id)


def _bindings(case_row) -> dict:
    return {n.node_id: n.api_id for n in case_row.node_configs}


def _the_case(db, project) -> models.TestCase:
    (row,) = w.of_project(db, models.TestCase, project)
    return row


class TestIdsStayPut:
    def test_cases_and_apis_keep_their_ids_and_who_created_them(self, db):
        home = w.project(db)
        test_env = w.env(db, home)
        order = w.api(db, home, "order_create", path="/order", created_by=3)
        kept = w.case(db, home, "下单链路", apis=(order,), env=test_env, created_by=5)
        scenario = w.dataset(db, kept, "场景A", created_by=7)
        job = w.schedule(db, kept, test_env, created_by=9)
        version = w.snapshot(db, home)
        order.path = "/order/v2"
        kept.description, kept.env_id = "改过了", None
        db.commit()

        versions.rollback_project_version(db, home, version, USER)

        restored_api = w.by_code(db, "order_create")
        assert (restored_api.id, restored_api.path, restored_api.created_by, restored_api.updated_by) == (
            order.id, "/order", 3, USER)
        restored = _the_case(db, home)
        assert (restored.id, restored.description, restored.env_id, restored.created_by, restored.updated_by) == (
            kept.id, None, test_env.id, 5, USER)
        dataset = db.get(models.DataSet, scenario.id)             # 数据集不再删了重建：创建人还在
        assert (dataset.case_id, dataset.created_by, dataset.bound) == (kept.id, 7, True)
        assert (db.get(models.TestSchedule, job.id).case_id, db.get(models.TestSchedule, job.id).created_by) == (
            kept.id, 9)

    def test_bindings_to_other_projects_survive(self, db):
        """跨系统用例在别的项目视角下的分组、环境绑定按 (用例, 项目) 记：此前随用例删除级联消失，回滚也不恢复"""
        home = w.project(db, "本系统")
        other = w.project(db, "对方系统")
        order = w.api(db, home, "order_create")
        smoke = w.group(db, models.CaseGroup, home, "冒烟")
        kept = w.case(db, home, "跨系统链路", apis=(order,), group=smoke)
        their_env = w.env(db, other, "prod")
        db.add_all([models.CaseGroupOverride(case_id=kept.id, project_id=other.id, group_id=smoke.id),
                    models.CaseProjectEnv(case_id=kept.id, project_id=other.id, env_id=their_env.id)])
        db.commit()
        version = w.snapshot(db, home)

        versions.rollback_project_version(db, home, version, USER)

        assert [(o.case_id, o.project_id, o.group_id) for o in db.query(models.CaseGroupOverride)] == [
            (kept.id, other.id, smoke.id)]
        assert [(b.case_id, b.project_id, b.env_id) for b in db.query(models.CaseProjectEnv)] == [
            (kept.id, other.id, their_env.id)]

    def test_a_round_trip_brings_back_the_exact_snapshot(self, db):
        """只改不删：回滚后再打一份快照，和原来那份逐字相同（连 id 都一样）。
        快照之后删掉的东西回滚时会重建、换新 id，所以这里不动删"""
        home = w.project(db)
        test_env = w.env(db, home, "test")
        node_env = w.env(db, home, "node")
        orders = w.group(db, models.ApiGroup, home, "订单")
        pay = w.group(db, models.ApiGroup, home, "支付", parent=orders)
        smoke = w.group(db, models.CaseGroup, home, "冒烟")
        retired = w.group(db, models.CaseGroup, home, "已停用")
        order = w.api(db, home, "order_create", name="下单", path="/order", group=pay,
                      keys=("bl_no", "amount"), templates=("精简", "全量"))
        kept = w.case(db, home, "下单链路", apis=(order, order), group=smoke, env=test_env)   # n1、n2 都绑下单
        template = next(t for t in db.query(models.ApiContractTemplate) if t.name == "精简")
        second = w.node_config(db, kept, "n2")
        second.env_id, second.contract_template_id, second.wait_after_ms = node_env.id, template.id, 500
        db.commit()
        version = w.snapshot(db, home)
        # 快照之后只改不删
        order.name, order.path, order.group_id = "下单V2", "/order/v2", None
        for field in db.query(models.ApiField).filter_by(api_id=order.id):
            field.label = "改过的"
        db.add(models.ApiField(api_id=order.id, key="extra", field_type="string"))
        for item in db.query(models.ApiContractTemplate).filter_by(api_id=order.id):
            item.field_keys = ["amount"]
        db.add(models.ApiContractTemplate(api_id=order.id, name="新的", field_keys=["bl_no"]))
        pay.name, pay.parent_id = "付款", None
        smoke.name = "冒烟V2"
        kept.group_id, kept.description, kept.env_id = retired.id, "改过了", None
        w.node_config(db, kept, "n1").api_id = None
        second.env_id, second.contract_template_id, second.wait_after_ms = None, None, 0
        kept.dag_config = w.canvas(order)
        db.commit()
        w.keep_ids_moving(db)

        versions.rollback_project_version(db, home, version, USER)

        assert versions.build_project_snapshot(db, home.id) == version.snapshot


    def test_rolling_back_and_forth_between_versions_is_stable(self, db):
        """用快照 v1 回滚出来的库再回滚 v2、再回滚 v1：每次都回到那个版本的样子，最后和 v1 的快照逐字相同"""
        home = w.project(db)
        order = w.api(db, home, "order_create", path="/order")
        w.case(db, home, "下单链路", apis=(order,))
        v1 = w.snapshot(db, home, "v1")
        order.path = "/order/v2"
        w.case(db, home, "v2 才有的用例", apis=(order,))
        db.commit()
        v2 = w.snapshot(db, home, "v2")
        order.path = "/order/v3"
        db.commit()
        w.keep_ids_moving(db)

        for target, path, cases in ((v1, "/order", ["下单链路"]),
                                    (v2, "/order/v2", ["v2 才有的用例", "下单链路"]),
                                    (v1, "/order", ["下单链路"])):
            versions.rollback_project_version(db, home, target, USER)
            assert (w.by_code(db, "order_create").path,
                    sorted(c.name for c in w.of_project(db, models.TestCase, home))) == (path, cases)

        assert versions.build_project_snapshot(db, home.id) == v1.snapshot
        # 每次回滚前都留了一个快照，版本号往后排
        assert w.version_names(db, home) == [
            "v1", "v2", "回滚前自动快照 v1", "回滚前自动快照 v2", "回滚前自动快照 v1"]


class TestCanvasFollowsTheRestore:
    """DATA-12：画布节点上记的接口 id"""

    def test_canvas_nodes_still_point_at_the_apis(self, db):
        home = w.project(db)
        order = w.api(db, home, "order_create", name="下单", path="/order")
        kept = w.case(db, home, "下单链路", apis=(order,))
        version = w.snapshot(db, home)
        w.keep_ids_moving(db)

        versions.rollback_project_version(db, home, version, USER)

        restored = _the_case(db, home)
        assert restored.id == kept.id
        assert (_canvas_node(restored, "n1")["data"]["api_id"], _bindings(restored)["n1"]) == (order.id, order.id)

    def test_a_canvas_node_follows_an_api_that_had_to_be_rebuilt(self, db):
        home = w.project(db)
        order = w.api(db, home, "order_create")
        kept = w.case(db, home, "下单链路", apis=(order,))
        version = w.snapshot(db, home)
        w.keep_ids_moving(db)
        w.drop_case(db, kept)
        w.drop_api(db, order)
        db.commit()                                              # 快照之后用户把它们删了

        versions.rollback_project_version(db, home, version, USER)

        rebuilt_api = w.by_code(db, "order_create")
        restored = _the_case(db, home)
        assert rebuilt_api.id != order.id and restored.id != kept.id
        assert (_canvas_node(restored, "n1")["data"]["api_id"], _bindings(restored)["n1"]) == (
            rebuilt_api.id, rebuilt_api.id)

    def test_a_canvas_node_follows_the_api_when_the_snapshot_ids_are_stale(self, db):
        """改动前的回滚会换 id：老快照里记的接口 id 和现在的行对不上。按编码认出同一个接口，画布跟着指过去"""
        home = w.project(db)
        order = w.api(db, home, "order_create")
        kept = w.case(db, home, "下单链路", apis=(order,))
        version = w.snapshot(db, home)
        w.shift_snapshot_ids(version)

        versions.rollback_project_version(db, home, version, USER)

        assert w.by_code(db, "order_create").id == order.id       # 原地恢复：接口没换
        restored = _the_case(db, home)
        assert restored.id == kept.id
        assert (_canvas_node(restored, "n1")["data"]["api_id"], _bindings(restored)["n1"]) == (order.id, order.id)

    def test_canvas_copies_of_name_method_and_path_follow_the_restored_api(self, db):
        """画布节点上存的接口名 / 方法 / 路径是显示用的副本。快照的时候它们已经落后于接口
        （接口改了名、用例没重新保存）：回滚后按恢复出来的接口刷新"""
        home = w.project(db)
        order = w.api(db, home, "order_create", name="下单", path="/order")
        w.case(db, home, "下单链路", apis=(order,))
        order.name, order.path = "下单V2", "/order/v2"
        db.commit()
        version = w.snapshot(db, home)
        order.name = "下单V3"
        db.commit()

        versions.rollback_project_version(db, home, version, USER)

        node = _canvas_node(_the_case(db, home), "n1")
        assert node["data"] == {"label": "下单V2", "api_id": order.id, "api_method": "POST", "api_path": "/order/v2"}
        assert node["label"] == "下单V2"

    def test_a_snapshot_whose_canvas_is_not_an_object_gives_an_empty_canvas(self, db):
        home = w.project(db)
        kept = w.case(db, home, "下单链路")
        version = w.snapshot(db, home)
        version.snapshot["cases"][0]["dag_config"] = "不是对象"    # 只改内存里的快照（JSON 列不追踪深层改动）

        versions.rollback_project_version(db, home, version, USER)

        assert db.get(models.TestCase, kept.id).dag_config == {"nodes": [], "edges": []}

    @pytest.mark.parametrize("dag", [{"nodes": {"n1": {}}, "edges": []}, {"nodes": "n1", "edges": []},
                                     {"nodes": None, "edges": []}])
    def test_a_canvas_that_is_not_the_shape_the_designer_writes_is_left_alone(self, db, dag):
        """画布的 nodes 不是列表（只有手改导入包才会出现）：原样留着，不去猜怎么改"""
        home = w.project(db)
        kept = w.case(db, home, "下单链路")
        version = w.snapshot(db, home)
        version.snapshot["cases"][0]["dag_config"] = dag      # 只改内存里的快照（JSON 列不追踪深层改动）

        versions.rollback_project_version(db, home, version, USER)

        assert db.get(models.TestCase, kept.id).dag_config == dag

    def test_a_canvas_node_bound_to_another_projects_api_is_kept_only_while_that_api_exists(self, db):
        home = w.project(db, "本系统")
        other = w.project(db, "对方系统")
        theirs = w.api(db, other, "fx_rate")
        w.case(db, home, "跨系统链路", apis=(theirs,))
        version = w.snapshot(db, home)

        versions.rollback_project_version(db, home, version, USER)

        restored = _the_case(db, home)
        assert (_canvas_node(restored, "n1")["data"]["api_id"], _bindings(restored)["n1"]) == (theirs.id, theirs.id)

        w.node_config(db, restored, "n1").api_id = None            # 本项目先解绑，对方后来把这个接口删了
        db.flush()
        w.drop_api(db, theirs)
        db.commit()
        versions.rollback_project_version(db, home, version, USER)

        restored = _the_case(db, home)
        assert (_canvas_node(restored, "n1")["data"]["api_id"], _bindings(restored)["n1"]) == (None, None)
        assert _canvas_node(restored, "n1")["data"]["label"] == "fx_rate"   # 显示用的副本留着


class TestApis:
    def test_fields_and_templates_follow_their_api(self, db):
        home = w.project(db)
        order = w.api(db, home, "order_create", keys=("bl_no", "amount"), templates=("精简", "全量"))
        version = w.snapshot(db, home)
        w.keep_ids_moving(db)
        kept_field = next(f for f in db.query(models.ApiField) if f.api_id == order.id and f.key == "bl_no")
        kept_template = next(t for t in db.query(models.ApiContractTemplate) if t.name == "精简")
        kept_field.label = "改过的"
        for field in db.query(models.ApiField).filter_by(api_id=order.id):
            if field.key == "amount":
                db.delete(field)
        db.add(models.ApiField(api_id=order.id, key="extra", field_type="string"))
        kept_template.field_keys = ["bl_no"]
        for item in db.query(models.ApiContractTemplate).filter_by(api_id=order.id):
            if item.name == "全量":
                db.delete(item)
        db.add(models.ApiContractTemplate(api_id=order.id, name="新的", field_keys=["bl_no"]))
        db.commit()

        versions.rollback_project_version(db, home, version, USER)

        fields = {f.key: f for f in db.query(models.ApiField).filter_by(api_id=order.id)}
        assert sorted(fields) == ["amount", "bl_no"]
        assert (fields["bl_no"].id, fields["bl_no"].label) == (kept_field.id, "bl_no的中文名")
        templates = {t.name: t for t in db.query(models.ApiContractTemplate).filter_by(api_id=order.id)}
        assert sorted(templates) == ["全量", "精简"]
        assert (templates["精简"].id, templates["精简"].field_keys) == (kept_template.id, ["bl_no", "amount"])

    def test_templates_renamed_after_the_snapshot_get_their_names_back(self, db):
        """契约模板原地恢复时名字也要改回去（此前只恢复了字段清单）"""
        home = w.project(db)
        w.api(db, home, "order_create", keys=("bl_no", "amount"), templates=("精简", "全量"))
        version = w.snapshot(db, home)
        kept = next(t for t in db.query(models.ApiContractTemplate) if t.name == "精简")
        kept_id = kept.id
        kept.name, kept.field_keys = "简洁", ["amount"]
        db.commit()

        versions.rollback_project_version(db, home, version, USER)

        assert {t.name: t.id for t in db.query(models.ApiContractTemplate)} == {"精简": kept_id, "全量": kept_id + 1}

    def test_a_template_renamed_into_a_deleted_siblings_name_does_not_end_up_duplicated(self, db):
        """快照之后删掉「全量」、把「精简」改名叫「全量」：回滚后是一个「精简」一个「全量」，
        不是两个「全量」（应用要求同一个接口下模板名唯一，重了之后哪个都保存不了）"""
        home = w.project(db)
        w.api(db, home, "order_create", keys=("bl_no", "amount"), templates=("精简", "全量"))
        version = w.snapshot(db, home)
        kept = next(t for t in db.query(models.ApiContractTemplate) if t.name == "精简")
        db.delete(next(t for t in db.query(models.ApiContractTemplate) if t.name == "全量"))
        db.flush()
        kept.name = "全量"
        db.commit()

        versions.rollback_project_version(db, home, version, USER)

        templates = {t.name: t for t in db.query(models.ApiContractTemplate)}
        assert sorted(templates) == ["全量", "精简"]
        assert templates["精简"].id == kept.id and templates["精简"].field_keys == ["bl_no", "amount"]

    def test_a_new_api_whose_code_is_held_by_a_paired_row(self, db):
        """版本之后删掉了 first_api、把 second_api 改名叫 first_api：回滚要把 second_api 的编码改回去，
        再重建 first_api。顺序反了会撞唯一约束（此前按快照的先后处理，谁的编码先被占着看运气）"""
        home = w.project(db)
        first = w.api(db, home, "first_api")
        second = w.api(db, home, "second_api")
        version = w.snapshot(db, home)
        w.keep_ids_moving(db)
        w.drop_api(db, first)
        second.code = "first_api"
        db.commit()

        versions.rollback_project_version(db, home, version, USER)

        assert w.by_code(db, "second_api").id == second.id
        assert w.by_code(db, "first_api").id not in (first.id, second.id)

    def test_a_node_bound_to_another_projects_template_keeps_it(self, db):
        """跨系统节点绑的是对方接口名下的契约模板：对方的模板不被重建、id 不变，绑定原样保留
        （和绑对方接口同理；此前一律被清成未绑定）"""
        home = w.project(db, "本系统")
        other = w.project(db, "对方系统")
        theirs = w.api(db, other, "fx_rate", keys=("k",), templates=("对方的",))
        template = db.query(models.ApiContractTemplate).one()
        kept = w.case(db, home, "跨系统链路", apis=(theirs,))
        w.node_config(db, kept, "n1").contract_template_id = template.id
        db.commit()
        version = w.snapshot(db, home)
        w.node_config(db, kept, "n1").contract_template_id = None     # 快照之后解除了
        db.commit()

        versions.rollback_project_version(db, home, version, USER)

        node = w.node_config(db, _the_case(db, home), "n1")
        assert (node.api_id, node.contract_template_id) == (theirs.id, template.id)

    def test_an_api_added_after_the_snapshot_is_removed_and_a_deleted_one_is_rebuilt(self, db):
        home = w.project(db)
        pay = w.api(db, home, "pay", keys=("amount",))
        order = w.api(db, home, "order_create", path="/order", keys=("bl_no",), templates=("精简",))
        kept = w.case(db, home, "下单链路", apis=(pay, order))
        version = w.snapshot(db, home)
        w.keep_ids_moving(db)
        w.drop_case(db, kept)
        w.drop_api(db, order)
        w.api(db, home, "refund", name="退款")
        w.case(db, home, "退款链路", apis=(pay,))
        db.commit()

        versions.rollback_project_version(db, home, version, USER)

        assert sorted(a.code for a in w.of_project(db, models.ApiDefinition, home)) == ["order_create", "pay"]
        rebuilt_api = w.by_code(db, "order_create")
        assert rebuilt_api.id != order.id and [f.key for f in rebuilt_api.fields] == ["bl_no"]
        assert [t.name for t in db.query(models.ApiContractTemplate)] == ["精简"]
        restored = _the_case(db, home)
        assert (restored.name, restored.created_by) == ("下单链路", USER)
        assert _bindings(restored) == {"n1": pay.id, "n2": rebuilt_api.id}
        assert [_canvas_node(restored, n)["data"]["api_id"] for n in ("n1", "n2")] == [pay.id, rebuilt_api.id]

    def test_an_api_whose_code_was_changed_is_recognised_by_its_id(self, db):
        """快照之后接口改了编码：还是同一条记录，改回去就是了，id 不变"""
        home = w.project(db)
        order = w.api(db, home, "order_create")
        w.case(db, home, "下单链路", apis=(order,))
        version = w.snapshot(db, home)
        order.code = "order_v2"
        db.commit()

        versions.rollback_project_version(db, home, version, USER)

        assert (w.by_code(db, "order_create").id, _bindings(_the_case(db, home))["n1"]) == (order.id, order.id)

    def test_templates_and_bindings_follow_the_api_when_the_snapshot_ids_are_stale(self, db):
        home = w.project(db)
        order = w.api(db, home, "order_create", keys=("bl_no",), templates=("精简",))
        kept = w.case(db, home, "下单链路", apis=(order,))
        template = db.query(models.ApiContractTemplate).one()
        w.node_config(db, kept, "n1").contract_template_id = template.id
        db.commit()
        version = w.snapshot(db, home)
        w.shift_snapshot_ids(version)

        versions.rollback_project_version(db, home, version, USER)

        assert db.query(models.ApiContractTemplate).one().id == template.id
        node = w.node_config(db, _the_case(db, home), "n1")
        assert (node.api_id, node.contract_template_id) == (order.id, template.id)

    def test_two_apis_whose_codes_were_swapped_restore_without_a_conflict(self, db):
        home = w.project(db)
        first = w.api(db, home, "first_api")
        second = w.api(db, home, "second_api")
        version = w.snapshot(db, home)
        first.code = "in_between"                               # 换过来要绕一下：编码全局唯一，不能直接对调
        db.flush()
        second.code = "first_api"
        db.flush()
        first.code = "second_api"
        db.commit()

        versions.rollback_project_version(db, home, version, USER)

        assert (w.by_code(db, "first_api").id, w.by_code(db, "second_api").id) == (first.id, second.id)


class TestGroups:
    def test_groups_are_restored_in_place_including_their_parent(self, db):
        home = w.project(db)
        orders = w.group(db, models.ApiGroup, home, "订单")
        pay = w.group(db, models.ApiGroup, home, "支付", parent=orders)
        smoke = w.group(db, models.CaseGroup, home, "冒烟")
        order = w.api(db, home, "order_create", group=pay)
        kept = w.case(db, home, "下单链路", apis=(order,), group=smoke)
        version = w.snapshot(db, home)
        w.keep_ids_moving(db)
        pay.name, pay.parent_id = "付款", None
        order.group_id, kept.group_id = None, None
        w.group(db, models.ApiGroup, home, "多出来的")
        db.commit()

        versions.rollback_project_version(db, home, version, USER)

        groups = w.of_project(db, models.ApiGroup, home)
        assert {g.name for g in groups} == {"订单", "支付"}
        moved = next(g for g in groups if g.name == "支付")
        assert (moved.id, moved.parent_id) == (pay.id, orders.id)
        assert w.by_code(db, "order_create").group_id == pay.id
        assert _the_case(db, home).group_id == smoke.id

    def test_a_group_added_after_the_snapshot_is_removed_and_a_deleted_one_is_rebuilt(self, db):
        home = w.project(db)
        orders = w.group(db, models.ApiGroup, home, "订单")
        order = w.api(db, home, "order_create", group=orders)
        version = w.snapshot(db, home)
        w.keep_ids_moving(db)
        order.group_id = None
        db.flush()
        db.delete(orders)                                          # 组空了，用户把分组删了
        fresh = w.group(db, models.ApiGroup, home, "新的")
        order.group_id = fresh.id
        db.commit()

        versions.rollback_project_version(db, home, version, USER)

        (rebuilt,) = w.of_project(db, models.ApiGroup, home)
        assert (rebuilt.name, rebuilt.id != orders.id, w.by_code(db, "order_create").group_id) == (
            "订单", True, rebuilt.id)

    def test_a_child_listed_before_its_parent_in_the_snapshot_is_restored_under_it(self, db):
        """子分组比父分组先建、后来才挂到父分组下面：快照里子分组排在前面。恢复要先落定上级"""
        home = w.project(db)
        pay = w.group(db, models.ApiGroup, home, "支付")             # 先建的
        orders = w.group(db, models.ApiGroup, home, "订单")           # 后建的
        pay.parent_id = orders.id
        db.commit()
        version = w.snapshot(db, home)
        assert [g["name"] for g in version.snapshot["api_groups"]] == ["支付", "订单"]
        pay.parent_id = None                                          # 快照之后挪到了顶层
        db.commit()

        versions.rollback_project_version(db, home, version, USER)

        assert db.get(models.ApiGroup, pay.id).parent_id == orders.id

    def test_things_added_after_the_snapshot_are_removed_with_what_hangs_off_them(self, db):
        """快照之后加的一串：带子分组的接口分组、分组里的接口、绑着这个接口的新用例、
        用例所在的用例分组——一起移除，外键上不卡壳"""
        home = w.project(db)
        orders = w.group(db, models.ApiGroup, home, "订单")
        order = w.api(db, home, "order_create", group=orders)
        w.case(db, home, "下单链路", apis=(order,))
        version = w.snapshot(db, home)
        extra_parent = w.group(db, models.ApiGroup, home, "多出来的")
        extra_child = w.group(db, models.ApiGroup, home, "它的子分组", parent=extra_parent)
        refund = w.api(db, home, "refund", group=extra_child)
        extra_case_group = w.group(db, models.CaseGroup, home, "多余的用例分组")
        w.case(db, home, "后来加的用例", apis=(refund,), group=extra_case_group)
        db.commit()

        versions.rollback_project_version(db, home, version, USER)

        assert [g.name for g in w.of_project(db, models.ApiGroup, home)] == ["订单"]
        assert w.of_project(db, models.CaseGroup, home) == []
        assert [a.code for a in w.of_project(db, models.ApiDefinition, home)] == ["order_create"]
        assert w.names(db, models.TestCase, home) == ["下单链路"]
        assert [n.api_id for n in db.query(models.CaseNodeConfig)] == [order.id]

    def test_a_group_is_recognised_by_name_under_the_same_parent_when_its_id_changed(self, db):
        home = w.project(db)
        orders = w.group(db, models.ApiGroup, home, "订单")
        pay = w.group(db, models.ApiGroup, home, "支付", parent=orders)
        version = w.snapshot(db, home)
        w.shift_snapshot_ids(version)

        versions.rollback_project_version(db, home, version, USER)

        assert [(g.name, g.id) for g in w.of_project(db, models.ApiGroup, home)] == [("订单", orders.id), ("支付", pay.id)]
        assert db.get(models.ApiGroup, pay.id).parent_id == orders.id


class TestCasesAndNodes:
    def test_node_configs_follow_their_case(self, db):
        home = w.project(db)
        first = w.api(db, home, "first_api")
        second = w.api(db, home, "second_api", keys=("k",), templates=("精简",))
        node_env = w.env(db, home, "node")
        kept = w.case(db, home, "链路", apis=(first, second))
        template = db.query(models.ApiContractTemplate).one()
        first_node, second_node = w.node_config(db, kept, "n1"), w.node_config(db, kept, "n2")
        second_node.env_id, second_node.contract_template_id, second_node.wait_after_ms = (
            node_env.id, template.id, 500)
        db.commit()
        version = w.snapshot(db, home)
        w.keep_ids_moving(db)
        # 快照之后：n1 改绑 second、n2 解除了环境和模板、画布上加了节点 n3
        first_node.api_id = second.id
        second_node.env_id, second_node.contract_template_id, second_node.wait_after_ms = None, None, 0
        kept.dag_config = w.canvas(first, second, first)
        db.add(models.CaseNodeConfig(case_id=kept.id, node_id="n3", api_id=first.id))
        db.commit()

        versions.rollback_project_version(db, home, version, USER)

        restored = _the_case(db, home)
        assert restored.id == kept.id
        assert _bindings(restored) == {"n1": first.id, "n2": second.id}
        again = w.node_config(db, restored, "n2")
        assert (again.env_id, again.contract_template_id, again.wait_after_ms) == (node_env.id, template.id, 500)
        assert (w.node_config(db, restored, "n1").id, again.id) == (first_node.id, second_node.id)   # 原来的行
        assert [node["id"] for node in restored.dag_config["nodes"]] == ["n1", "n2"]

    def test_a_node_whose_environment_was_deleted_since_is_restored_unbound(self, db):
        """节点级的环境绑定指向的环境在快照之后被删了：恢复不出这个绑定（当没绑），回滚本身不能因此失败"""
        home = w.project(db)
        test_env = w.env(db, home, "test")
        node_env = w.env(db, home, "node")
        order = w.api(db, home, "order_create")
        kept = w.case(db, home, "链路", apis=(order,), env=test_env)
        w.node_config(db, kept, "n1").env_id = node_env.id
        db.commit()
        version = w.snapshot(db, home)
        w.node_config(db, kept, "n1").env_id = None            # 快照之后：先解绑，这个环境被删了
        db.flush()
        db.delete(node_env)
        db.commit()

        versions.rollback_project_version(db, home, version, USER)

        restored = _the_case(db, home)
        assert restored.env_id == test_env.id
        assert w.node_config(db, restored, "n1").env_id is None

    def test_a_case_is_recognised_by_its_name_when_its_id_changed(self, db):
        home = w.project(db)
        order = w.api(db, home, "order_create")
        kept = w.case(db, home, "下单链路", apis=(order,))
        version = w.snapshot(db, home)
        w.shift_snapshot_ids(version)

        versions.rollback_project_version(db, home, version, USER)

        assert _the_case(db, home).id == kept.id
        assert w.of_project(db, models.TestCase, home)[0].name == "下单链路"

    def test_a_row_already_claimed_by_id_is_not_claimed_again_by_name(self, db):
        """快照里的「甲」按 id 认出了现在的一行，而这一行后来改名叫「丙」，和快照里另一个用例同名：
        同一行不能再被「丙」认一次（否则「甲」的内容被覆盖，「丙」也没有被重建）"""
        home = w.project(db)
        first = w.case(db, home, "甲")
        second = w.case(db, home, "丙")
        version = w.snapshot(db, home)
        w.keep_ids_moving(db)                      # 让之后新建的行拿不到「丙」原来的行号
        w.drop_case(db, second)                    # 快照之后「丙」被删了
        later = w.case(db, home, "后来加的")
        first.name = "丙"                          # 「甲」改了名
        db.commit()
        first_id, last_id = first.id, later.id

        versions.rollback_project_version(db, home, version, USER)

        restored = {c.name: c.id for c in w.of_project(db, models.TestCase, home)}
        assert restored == {"甲": first_id, "丙": last_id + 1}       # 「丙」是新建的，「后来加的」被移除

    def test_a_case_is_recreated_under_its_former_group(self, db):
        home = w.project(db)
        smoke = w.group(db, models.CaseGroup, home, "冒烟")
        order = w.api(db, home, "order_create")
        kept = w.case(db, home, "下单链路", apis=(order,), group=smoke, env=w.env(db, home))
        version = w.snapshot(db, home)
        w.keep_ids_moving(db)
        w.drop_case(db, kept)
        db.commit()

        versions.rollback_project_version(db, home, version, USER)

        restored = _the_case(db, home)
        assert restored.id != kept.id
        assert (restored.name, restored.group_id, restored.env_id) == ("下单链路", smoke.id, 1)


class TestResult:
    def test_the_result_says_what_was_restored_and_removed(self, db):
        home = w.project(db, "本系统")
        other = w.project(db, "对方系统")
        order = w.api(db, home, "order_create")
        pay = w.api(db, home, "pay")
        w.case(db, home, "下单链路", apis=(order,))
        version = w.snapshot(db, home)
        w.api(db, home, "refund")                                # 快照之后加的：回滚要移除
        w.case(db, home, "退款链路", apis=(pay,))
        w.case(db, other, "外部用例", apis=(order,))               # 对方的用例绑着本项目的下单接口
        db.commit()

        result = versions.rollback_project_version(db, home, version, USER)

        assert result == {"apis": 2, "cases": 1, "removed_apis": 1, "removed_cases": 1, "removed_schedules": 0,
                          "shared_apis": 1, "shared_templates": 0}
