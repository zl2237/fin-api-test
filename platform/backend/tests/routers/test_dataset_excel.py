"""数据集 Excel 导出/导入 与 执行方案现场 Excel 执行（routers/datasets.py + routers/plans.py）。

真实的 app.main:app 跑在内存 SQLite 上（conftest 的 app_client）。前置数据（项目、编排、
接口字段、字段字典、数据集）用 ORM 直接写库，只经由 HTTP 走被测路由；Excel 用 openpyxl
现场构造字节流，锁住文件格式的关键口径：
- 导出：每节点一个 sheet（键|值|说明），仅 body 常量字段，说明列字段字典优先
- 导入：每个数据列一个数据集（文件名-N），第一个绑定数据集做底版（Excel 覆盖常量、
  ref/func/sql 保留），全量静态校验通过才创建，创建后自动绑定
- 方案现场执行：sheet 按节点显示名匹配成员用例，匹配的成员每套数据一条记录
"""
import io
from copy import deepcopy

import pytest
from openpyxl import Workbook, load_workbook

from app import models
from app.services import execution_launcher as launcher
from app.services import plan_executor

BASE = "/api/datasets"
PLANS = "/api/plans"
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

N1_PARAMS = {"body": {"order_no": {"source": "constant", "value": "ON1"},
                      "to_customer.put_amount": {"source": "constant", "value": 100}}}
N2_PARAMS = {"body": {"amount": {"source": "ref", "node_id": "n1", "var_path": "order_id"}}}
ROW = {"nodes": {"n1": {"params": N1_PARAMS}, "n2": {"params": N2_PARAMS}}}


def _node(node_id, label=None):
    return {"id": node_id, "data": {"label": label or node_id}}


def _read_workbook(content: bytes):
    wb = load_workbook(io.BytesIO(content))
    return {ws.title: list(ws.iter_rows(values_only=True)) for ws in wb.worksheets}


def _export(client, dataset_id, selected=None):
    """导出（POST；selected=None 缺省全量，dict 为自选清单）"""
    return client.post(f"{BASE}/{dataset_id}/export-excel", json={"selected": selected})


def _build_excel(sheets: dict, *, header=("键", "值", "说明")) -> bytes:
    """sheets: {sheet名: [[键, 值, 说明, 数据2, ...], ...]}（None 的格留空）"""
    wb = Workbook()
    wb.remove(wb.active)
    for name, rows in sheets.items():
        ws = wb.create_sheet(name)
        ws.append(list(header))
        for row in rows:
            ws.append(list(row))
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


@pytest.fixture()
def tester(app_client):
    with app_client.factory() as db:
        db.add(models.User(id=1, username="tester", password_hash="x", name="测试员", role="admin"))
        db.commit()


@pytest.fixture()
def world(app_client):
    """项目「订单系统」：n1「创建订单」（接口字段 order_no string / to_customer.put_amount int，
    字段字典登记了 order_no）→ n2「付款」（无接口）；数据集「场景A」已绑定。"""
    with app_client.factory() as db:
        project = models.Project(name="订单系统")
        db.add(project)
        db.flush()
        api = models.ApiDefinition(project_id=project.id, name="创建订单", code="order_create",
                                   method="POST", path="/order")
        db.add(api)
        db.flush()
        db.add_all([
            models.ApiField(api_id=api.id, key="order_no", label="订单号", field_type="string"),
            models.ApiField(api_id=api.id, key="to_customer.put_amount", label="放入金额",
                            field_type="int", sort_order=1),
        ])
        db.add(models.FieldDictionary(project_id=project.id, key="order_no", label="客户订单号"))
        db.flush()
        case = models.TestCase(project_id=project.id, name="下单链路",
                               dag_config={"nodes": [_node("n1", "创建订单"), _node("n2", "付款")],
                                           "edges": [{"id": "e1", "source": "n1", "target": "n2"}]})
        db.add(case)
        db.flush()
        db.add(models.CaseNodeConfig(
            case_id=case.id, node_id="n1", api_id=api.id,
            post_extract=[{"name": "order_id", "source": "response", "json_path": "$.data.id"}]))
        dataset = models.DataSet(project_id=project.id, case_id=case.id, name="场景A", bound=True)
        db.add(dataset)
        db.flush()
        row = models.DataSetRow(dataset_id=dataset.id, row_index=1, data=deepcopy(ROW))
        db.add(row)
        env = models.Environment(project_id=project.id, name="test", base_url="http://sut")
        db.add(env)
        db.flush()
        case.env_id = env.id
        db.commit()
        return type("W", (), {"project_id": project.id, "case_id": case.id,
                              "dataset_id": dataset.id, "env_id": env.id})()


# ============ 导出 ============

class TestExport:
    def test_sheets_per_node_constant_only_with_dictionary_description(self, app_client, world, tester):
        response = _export(app_client.client, world.dataset_id)

        assert response.status_code == 200, response.text
        assert response.headers["content-type"].startswith(XLSX)
        sheets = _read_workbook(response.content)
        assert list(sheets) == ["创建订单", "付款"]  # sheet 顺序 = 用例执行顺序
        # n1 仅常量字段（说明列：字段字典「客户订单号」优先，无字典的字段用接口中文名）
        assert sheets["创建订单"] == [("键", "值", "说明"),
                                      ("order_no", "ON1", "客户订单号"),
                                      ("to_customer.put_amount", 100, "放入金额")]
        # n2 的 body 是 ref 来源，不是常量：sheet 只有表头
        assert sheets["付款"] == [("键", "值", "说明")]

    def test_selected_keys_only_export_what_user_picked(self, app_client, world, tester):
        """自选清单：只导出勾选的键；整节点没勾 → sheet 只剩表头"""
        response = _export(app_client.client, world.dataset_id,
                           {"n1": ["to_customer.put_amount"], "n2": []})

        assert response.status_code == 200, response.text
        sheets = _read_workbook(response.content)
        assert sheets["创建订单"] == [("键", "值", "说明"),
                                      ("to_customer.put_amount", 100, "放入金额")]
        assert sheets["付款"] == [("键", "值", "说明")]

    def test_same_label_nodes_get_numbered_sheet_names(self, app_client, world, tester):
        with app_client.factory() as db:
            case = db.get(models.TestCase, world.case_id)
            case.dag_config = {"nodes": [_node("n1", "录入"), _node("n2", "录入")], "edges": []}
            db.commit()

        sheets = _read_workbook(_export(app_client.client, world.dataset_id).content)

        assert list(sheets) == ["录入", "录入-2"]

    def test_export_missing_dataset_is_404(self, app_client, tester):
        assert _export(app_client.client, 999999).status_code == 404


# ============ 导入 ============

def _import(client, case_id, content, filename="多套.xlsx"):
    return client.post(f"{BASE}/import-excel", params={"case_id": case_id},
                       files={"file": (filename, content, XLSX)})


def _case_datasets(app_client, case_id):
    with app_client.factory() as db:
        out = []
        for d in db.query(models.DataSet).filter(models.DataSet.case_id == case_id) \
                .order_by(models.DataSet.id).all():
            rows = [dict(r.data or {}) for r in d.rows]
            out.append({"id": d.id, "name": d.name, "bound": d.bound, "rows": rows})
        return out


class TestImport:
    def test_each_data_column_becomes_a_bound_dataset_merging_over_base(self, app_client, world, tester):
        """值 + 数据2 两列 → 两个数据集；底版（场景A）的 ref 参数保留，Excel 键覆盖为常量"""
        excel = _build_excel({"创建订单": [
            ("order_no", "ON-1", "客户订单号", "ON-2"),
            ("to_customer.put_amount", 100, "放入金额", 200),
        ]})

        response = _import(app_client.client, world.case_id, excel)

        assert response.status_code == 200, response.text
        datasets = _case_datasets(app_client, world.case_id)
        assert [(d["name"], d["bound"]) for d in datasets] == [("场景A", False),
                                                               ("多套-1", True), ("多套-2", True)]
        first, second = datasets[1], datasets[2]
        # n1 常量按 Excel 值；n2 的 ref 参数原样保留（底版合并）
        assert first["rows"][0]["nodes"]["n1"]["params"]["body"] == {
            "order_no": {"source": "constant", "value": "ON-1"},
            "to_customer.put_amount": {"source": "constant", "value": 100}}
        assert second["rows"][0]["nodes"]["n1"]["params"]["body"]["order_no"] == \
            {"source": "constant", "value": "ON-2"}
        assert first["rows"][0]["nodes"]["n2"]["params"]["body"]["amount"] == \
            {"source": "ref", "node_id": "n1", "var_path": "order_id"}

    def test_single_column_import_keeps_plain_stem_name_and_round_trips(self, app_client, world, tester):
        """只填「值」列 → 单个数据集（名字不带序号）；导出→导入往返值一致"""
        export = _export(app_client.client, world.dataset_id).content

        response = _import(app_client.client, world.case_id, export, filename="场景A.xlsx")

        assert response.status_code == 200, response.text
        datasets = _case_datasets(app_client, world.case_id)
        assert datasets[1]["name"] == "场景A"
        assert datasets[1]["rows"][0]["nodes"]["n1"]["params"]["body"]["order_no"] == \
            {"source": "constant", "value": "ON1"}

    def test_field_types_are_restored_from_the_api_contract(self, app_client, world, tester):
        """int 字段收数字文本、object/array 字段收 JSON 字符串，导入还原为对应类型"""
        with app_client.factory() as db:
            api = db.get(models.ApiDefinition, db.query(models.ApiField).first().api_id)
            db.add_all([
                models.ApiField(api_id=api.id, key="memo", label="备注", field_type="string", sort_order=2),
                models.ApiField(api_id=api.id, key="extra", label="扩展", field_type="object", sort_order=3),
            ])
            db.commit()
        excel = _build_excel({"创建订单": [
            ("order_no", "ON-1", "客户订单号"),
            ("to_customer.put_amount", "300", "放入金额", 400),
            ("memo", 123, "备注"),
            ("extra", '{"k": 1}', "扩展"),
        ]})

        response = _import(app_client.client, world.case_id, excel)

        assert response.status_code == 200, response.text
        body = _case_datasets(app_client, world.case_id)[1]["rows"][0]["nodes"]["n1"]["params"]["body"]
        assert body["to_customer.put_amount"] == {"source": "constant", "value": 300}
        assert body["memo"] == {"source": "constant", "value": "123"}
        assert body["extra"] == {"source": "constant", "value": {"k": 1}}

    def test_unmatched_sheet_and_bad_header_and_empty_file_are_rejected(self, app_client, world, tester):
        unmatched = _build_excel({"不存在的节点": [("k", "v", "d")]})
        assert "不匹配" in _import(app_client.client, world.case_id, unmatched).json()["detail"]

        bad_header = _build_excel({"创建订单": [("k", "v", "d")]}, header=("字段", "值", "说明"))
        assert "表头" in _import(app_client.client, world.case_id, bad_header).json()["detail"]

        # 有键行但值全空 → 没有可导入的数据
        blank = _build_excel({"创建订单": [("order_no", None, "客户订单号")]})
        assert "没有可导入的数据" in _import(app_client.client, world.case_id, blank).json()["detail"]

        # 表头行都没有 → 没有可识别的 sheet
        assert "没有可识别的数据 sheet" in _import(
            app_client.client, world.case_id, _build_excel({"创建订单": []})).json()["detail"]

        assert _import(app_client.client, world.case_id, b"not excel").status_code == 400

    def test_dangling_reference_in_base_fails_the_whole_import(self, app_client, world, tester):
        """静态校验先全量跑：底版里悬空的引用（Excel 只发常量，底版原样保留）→ 一套都不创建"""
        with app_client.factory() as db:
            row = db.get(models.DataSetRow, db.query(models.DataSetRow).first().id)
            row.data = {"nodes": {**ROW["nodes"],
                                  "n2": {"params": {"body": {"amount": {"source": "ref",
                                                                        "node_id": "ghost", "var_path": "x"}}}}}}
            db.commit()
        excel = _build_excel({"创建订单": [("order_no", "ON-1", "客户订单号", "ON-2")]})

        response = _import(app_client.client, world.case_id, excel)

        assert response.status_code == 400, response.text
        assert "未通过静态校验" in response.json()["detail"]
        assert len(_case_datasets(app_client, world.case_id)) == 1

    def test_running_case_blocks_import(self, app_client, world, tester):
        from datetime import datetime
        with app_client.factory() as db:
            db.add(models.ExecutionRecord(case_id=world.case_id, status="running",
                                          started_at=datetime.now(), created_by=1))
            db.commit()

        excel = _build_excel({"创建订单": [("order_no", "ON-1", "客户订单号")]})
        assert "导入数据集" in _import(app_client.client, world.case_id, excel).json()["detail"]

    def test_missing_case_is_404(self, app_client, tester):
        excel = _build_excel({"创建订单": [("order_no", "ON-1", "客户订单号")]})
        assert _import(app_client.client, 999999, excel).status_code == 404


# ============ 执行方案现场 Excel ============

@pytest.fixture()
def launches(monkeypatch):
    """执行的最后一环换成记录器：记录照常落库为排队中，但不起线程、不起通知看门狗"""
    calls = []
    monkeypatch.setattr(launcher, "submit_batch_execution",
                        lambda specs, concurrency=4: calls.append([list(specs), concurrency]))
    monkeypatch.setattr(plan_executor, "_spawn_plan_notify_watcher", lambda *args: None)
    return calls


def _plan_with_member(app_client, case_id, dataset_id, run_count=1):
    with app_client.factory() as db:
        plan = models.ExecutionPlan(name="录入费用方案", concurrency=2)
        db.add(plan)
        db.flush()
        db.add(models.ExecutionPlanItem(plan_id=plan.id, case_id=case_id,
                                        dataset_ids=[dataset_id], run_count=run_count, sort_order=0))
        db.commit()
        return plan.id


def _records(app_client):
    with app_client.factory() as db:
        return [(r.case_id, r.dataset_id, r.dataset_row.get("label"), r.status)
                for r in db.query(models.ExecutionRecord).order_by(models.ExecutionRecord.id).all()]


class TestPlanExecuteExcel:
    def test_each_data_set_expands_one_record_and_run_count_is_not_multiplied(self, app_client, world, tester, launches):
        plan_id = _plan_with_member(app_client, world.case_id, world.dataset_id, run_count=3)
        excel = _build_excel({"创建订单": [("order_no", "ON-1", "客户订单号", "ON-2", "ON-3")]})

        response = app_client.client.post(f"{PLANS}/{plan_id}/execute-excel",
                                          files={"file": ("费用.xlsx", excel, XLSX)})

        assert response.status_code == 200, response.text
        assert len(response.json()) == 3  # 3 套数据 → 3 条记录（run_count 不叠加）
        assert [r[2] for r in _records(app_client)] == ["费用-第1套", "费用-第2套", "费用-第3套"]
        assert all(dataset_id is None for _, dataset_id, _, _ in _records(app_client))
        assert launches[0][1] == 2  # 并发 = 方案配置

    def test_excel_values_override_constants_keeping_refs(self, app_client, world, tester, launches):
        plan_id = _plan_with_member(app_client, world.case_id, world.dataset_id)
        excel = _build_excel({"创建订单": [("order_no", "ON-X", "客户订单号")]})

        app_client.client.post(f"{PLANS}/{plan_id}/execute-excel",
                               files={"file": ("费用.xlsx", excel, XLSX)})

        specs = launches[0][0]
        data = specs[0].dataset_row
        assert data["nodes"]["n1"]["params"]["body"]["order_no"] == {"source": "constant", "value": "ON-X"}
        assert data["nodes"]["n2"]["params"]["body"]["amount"] == \
            {"source": "ref", "node_id": "n1", "var_path": "order_id"}

    def test_unmatched_member_runs_normally_and_total_mismatch_is_rejected(self, app_client, world, tester, launches):
        """成员没被任何 sheet 匹配 → 按原绑定照常跑；全部成员都不匹配 → 400 零记录"""
        with app_client.factory() as db:
            other = models.TestCase(project_id=world.project_id, name="别的用例", env_id=world.env_id,
                                    dag_config={"nodes": [_node("z1", "无关节点")], "edges": []})
            db.add(other)
            db.flush()
            ds = models.DataSet(project_id=world.project_id, case_id=other.id, name="场景B", bound=True)
            db.add(ds)
            db.flush()
            db.add(models.DataSetRow(dataset_id=ds.id, row_index=1,
                                     data={"nodes": {"z1": {"params": {"body": {"k": {"source": "constant", "value": 1}}}}}}))
            plan = models.ExecutionPlan(name="混合方案", concurrency=2)
            db.add(plan)
            db.flush()
            db.add(models.ExecutionPlanItem(plan_id=plan.id, case_id=world.case_id,
                                            dataset_ids=[world.dataset_id], run_count=1, sort_order=0))
            db.add(models.ExecutionPlanItem(plan_id=plan.id, case_id=other.id,
                                            dataset_ids=[ds.id], run_count=1, sort_order=1))
            db.commit()
            plan_id = plan.id

        excel = _build_excel({"创建订单": [("order_no", "ON-1", "客户订单号", "ON-2")]})
        response = app_client.client.post(f"{PLANS}/{plan_id}/execute-excel",
                                          files={"file": ("混合.xlsx", excel, XLSX)})
        assert response.status_code == 200, response.text
        assert len(response.json()) == 3  # Excel 成员 2 条 + 原配置成员 1 条

        totally_unmatched = _build_excel({"不存在的节点": [("k", 1, "")]})
        response = app_client.client.post(f"{PLANS}/{plan_id}/execute-excel",
                                          files={"file": ("错位.xlsx", totally_unmatched, XLSX)})
        assert response.status_code == 400, response.text
        assert "均不匹配" in response.json()["detail"]

    def test_sheet_matching_two_members_is_rejected(self, app_client, world, tester, launches):
        """两个成员用例都有同名节点「创建订单」→ sheet 归属歧义，拒绝执行"""
        with app_client.factory() as db:
            twin = models.TestCase(project_id=world.project_id, name="孪生用例", env_id=world.env_id,
                                   dag_config={"nodes": [_node("t1", "创建订单")], "edges": []})
            db.add(twin)
            db.flush()
            ds = models.DataSet(project_id=world.project_id, case_id=twin.id, name="场景T", bound=True)
            db.add(ds)
            db.flush()
            db.add(models.DataSetRow(dataset_id=ds.id, row_index=1, data={"nodes": {}}))
            plan = models.ExecutionPlan(name="歧义方案")
            db.add(plan)
            db.flush()
            db.add(models.ExecutionPlanItem(plan_id=plan.id, case_id=world.case_id,
                                            dataset_ids=[world.dataset_id], run_count=1, sort_order=0))
            db.add(models.ExecutionPlanItem(plan_id=plan.id, case_id=twin.id,
                                            dataset_ids=[ds.id], run_count=1, sort_order=1))
            db.commit()
            plan_id = plan.id

        excel = _build_excel({"创建订单": [("order_no", "ON-1", "客户订单号")]})
        response = app_client.client.post(f"{PLANS}/{plan_id}/execute-excel",
                                          files={"file": ("歧义.xlsx", excel, XLSX)})
        assert response.status_code == 400, response.text
        assert "同名节点" in response.json()["detail"]

    def test_member_without_env_is_rejected_before_any_record(self, app_client, world, tester, launches):
        with app_client.factory() as db:
            case = db.get(models.TestCase, world.case_id)
            case.env_id = None
            db.commit()
        plan_id = _plan_with_member(app_client, world.case_id, world.dataset_id)
        excel = _build_excel({"创建订单": [("order_no", "ON-1", "客户订单号")]})

        response = app_client.client.post(f"{PLANS}/{plan_id}/execute-excel",
                                          files={"file": ("费用.xlsx", excel, XLSX)})

        assert response.status_code == 400, response.text
        assert "执行环境" in response.json()["detail"]
        assert _records(app_client) == []
