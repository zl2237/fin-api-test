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
    """sheet 名 → 行列表（去掉行尾空白：openpyxl 会把短行 pad 到最宽行）"""
    wb = load_workbook(io.BytesIO(content), read_only=True)
    out = {}
    for ws in wb.worksheets:
        rows = [list(r) for r in ws.iter_rows(values_only=True)]
        for r in rows:
            while r and r[-1] is None:
                r.pop()
        out[ws.title] = [tuple(r) for r in rows]
    return out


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
        # 「付款」节点参数全是 ref（无可填）→ 不导出 sheet（2026-12-18 口径）
        assert list(sheets) == ["创建订单"]
        # n1 仅常量字段（说明列：字段字典「客户订单号」优先，无字典的字段用接口中文名）
        assert sheets["创建订单"] == [("说明", "键", "值"),
                                      ("客户订单号", "order_no", "ON1"),
                                      ("放入金额", "to_customer.put_amount", 100)]

    def test_selected_keys_only_export_what_user_picked(self, app_client, world, tester):
        """自选清单：只导出勾选的键；整节点没勾 → 无参数不导出该节点 sheet"""
        response = _export(app_client.client, world.dataset_id,
                           {"n1": ["to_customer.put_amount"], "n2": []})

        assert response.status_code == 200, response.text
        sheets = _read_workbook(response.content)
        assert sheets["创建订单"] == [("说明", "键", "值"),
                                      ("放入金额", "to_customer.put_amount", 100)]
        assert "付款" not in sheets

    def test_same_label_nodes_get_numbered_sheet_names(self, app_client, world, tester):
        with app_client.factory() as db:
            case = db.get(models.TestCase, world.case_id)
            case.dag_config = {"nodes": [_node("n1", "录入"), _node("n2", "录入")], "edges": []}
            db.commit()
            # n2 也得有可填参数（无参数节点不导出 sheet）才能验证同名编号
            row = db.get(models.DataSetRow, db.query(models.DataSetRow).first().id)
            row.data = {"nodes": {**ROW["nodes"],
                                  "n2": {"params": {"body": {"action": {"source": "constant", "value": "submit"}}}}}}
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


# ============ 明细区（数组参数多行录入）与 translate 中文字段 ============

_COST_MAP = {"报关费": 22, "仓储费": 23, "装卸费": 24}


def _detail_row() -> dict:
    """底版：n1 带两条费用的明细（cost_id 是 translate 中文查表，说明列带候选）"""
    body = {"order_no": {"source": "constant", "value": "ON1"}}
    for i, (name, price) in enumerate([("报关费", 10), ("仓储费", 5)]):
        body[f"put_amount.standard_list.{i}.cost_id"] = \
            {"source": "translate", "value": name, "map": _COST_MAP}
        body[f"put_amount.standard_list.{i}.unit_price"] = {"source": "constant", "value": price}
        body[f"put_amount.standard_list.{i}.rowIndex"] = {"source": "constant", "value": i}
    return {"nodes": {**ROW["nodes"], "n1": {"params": {"body": body}}}}


def _set_detail_row(app_client, world):
    """把明细底版写进当前 bound 数据集（前面的导入测试会换绑，不能用固定 dataset_id）"""
    with app_client.factory() as db:
        ds = db.query(models.DataSet).filter(models.DataSet.case_id == world.case_id,
                                             models.DataSet.bound == True).first()
        row = db.query(models.DataSetRow).filter(models.DataSetRow.dataset_id == ds.id).first()
        row.data = _detail_row()
        db.commit()


class TestDetailSheet:
    def test_export_expands_array_params_into_detail_block(self, app_client, world, tester):
        _set_detail_row(app_client, world)
        sheets = _read_workbook(_export(app_client.client, world.dataset_id).content)
        rows = sheets["创建订单"]
        assert rows[0] == ("说明", "键", "值")
        assert rows[1] == ("客户订单号", "order_no", "ON1")
        assert rows[2] == (None, "明细:put_amount.standard_list")
        # #套 行按套合并单元格（C 列起整组一格），非锚点列读回为 None；A 列区块中文名
        assert rows[3] == (None, "#套", "值")
        assert rows[4] == (None, "#字段", "cost_id", "unit_price", "rowIndex")
        # cost_id 的说明带映射候选（照着填不会错）；rowIndex 注明自动生成；无说明的列为空
        assert rows[5] == (None, "#说明", "可选：报关费、仓储费、装卸费", None, "（自动按行号生成）")
        # 数据行 = 明细条目：cost_id 导出的是 translate 的中文值（编码在执行时查表换出）
        assert rows[6] == (None, None, "报关费", 10, 0)
        assert rows[7] == (None, None, "仓储费", 5, 1)

    def test_import_rebuilds_indices_for_any_number_of_rows(self, app_client, world, tester):
        """明细区任意行数 → 下标自动重建、rowIndex 强制行号、translate 继承映射只换中文值"""
        _set_detail_row(app_client, world)  # 底版带 translate 配置（cost_id 中文查表）
        excel = _build_excel({"创建订单": [
            ("order_no", "ON-9", "客户订单号"),
            ("明细:put_amount.standard_list",),
            ("#套", "值", "值", "值"),
            ("#字段", "cost_id", "unit_price", "rowIndex"),
            ("#说明", "可选：报关费、仓储费、装卸费", "单价", "（自动）"),
            ("", "装卸费", 8, 99),   # rowIndex 用户填的 99 会被行号覆盖
            ("", "报关费", 10, 0),
            ("", "仓储费", 5, 1),
        ]})

        response = _import(app_client.client, world.case_id, excel, filename="费用.xlsx")

        assert response.status_code == 200, response.text
        body = _case_datasets(app_client, world.case_id)[1]["rows"][0]["nodes"]["n1"]["params"]["body"]
        for i, (name, price) in enumerate([("装卸费", 8), ("报关费", 10), ("仓储费", 5)]):
            p = f"put_amount.standard_list.{i}."
            assert body[f"{p}cost_id"] == {"source": "translate", "value": name, "map": _COST_MAP}
            assert body[f"{p}unit_price"] == {"source": "constant", "value": price}
            assert body[f"{p}rowIndex"] == {"source": "constant", "value": i}
        assert body["order_no"] == {"source": "constant", "value": "ON-9"}
        # n2 的 ref 参数原样保留（底版合并）
        assert _case_datasets(app_client, world.case_id)[1]["rows"][0]["nodes"]["n2"] == \
            {"params": N2_PARAMS}

    def test_import_detail_multi_set_with_per_set_row_counts(self, app_client, world, tester):
        """明细区多套：每套一组字段列，各套条数独立（该套空行不计入）"""
        excel = _build_excel({"创建订单": [
            ("明细:put_amount.standard_list",),
            ("#套", "值", "值", "值", "数据2", "数据2", "数据2"),
            ("#字段", "cost_id", "unit_price", "rowIndex", "cost_id", "unit_price", "rowIndex"),
            ("", "报关费", 10, 0, "仓储费", 5, 0),
            ("", "装卸费", 8, 1, None, None, None),
        ]})

        response = _import(app_client.client, world.case_id, excel, filename="多套.xlsx")

        assert response.status_code == 200, response.text
        datasets = _case_datasets(app_client, world.case_id)
        assert [d["name"] for d in datasets[1:]] == ["多套-1", "多套-2"]
        first = datasets[1]["rows"][0]["nodes"]["n1"]["params"]["body"]
        second = datasets[2]["rows"][0]["nodes"]["n1"]["params"]["body"]
        assert [first[f"put_amount.standard_list.{i}.cost_id"]["value"] for i in range(2)] == \
            ["报关费", "装卸费"]
        assert [second[f"put_amount.standard_list.{i}.cost_id"]["value"] for i in range(1)] == ["仓储费"]
        assert "put_amount.standard_list.1.cost_id" not in second  # 套2 只有一条

    def test_parse_trims_trailing_blank_rows_not_interior_ones(self, app_client, world, tester):
        """末尾整行空行是手误，裁掉不算费用条目；中部整行空行是刻意构造，保留（2866 回归）"""
        from app.services import dataset_excel as de
        excel = _build_excel({"创建订单": [
            ("明细:put_amount.standard_list",),
            ("#套", "值", "值", "值"),
            ("#字段", "cost_id", "unit_price", "rowIndex"),
            ("", "报关费", 10, 0),
            ("", None, None, None),   # 中部整行空：条目仍在，条数不缩
            ("", "仓储费", 5, 1),
            ("", None, None, None),   # 末尾整行空：手误，裁掉
        ]})

        sheets = de._read_sheets(excel)

        detail = sheets["创建订单"]["details"][0]
        assert len(detail["rows"]) == 3  # 中部空行保留，末尾空行已裁
        assert detail["rows"][0] == ("报关费", 10, 0)
        assert detail["rows"][1] == (None, None, None)
        assert detail["rows"][2] == ("仓储费", 5, 1)

    def test_merge_drops_trailing_blank_fee_entries(self, app_client, world, tester):
        """合并产物不带末尾空行费用元素：容器重建只按 Excel 实际数据行展开（2866 回归）。

        空元素进容器后，执行期被系统键/通道参数补成缺字段的费用行，被测系统 403 拒收"""
        from app.services import dataset_excel as de
        base = {"nodes": {"n1": {"params": {"body": {
            "put_amount.standard_list": {"source": "constant", "value": [
                {"cost_id": "报关费", "unit_price": 10, "rowIndex": 0},
                {"cost_id": "仓储费", "unit_price": 5, "rowIndex": 1},
            ]},
            "put_amount.standard_list.0.cost_id": {"source": "translate", "value": "报关费", "map": _COST_MAP},
            "put_amount.standard_list.0.unit_price": {"source": "constant", "value": 10},
            "put_amount.standard_list.0.rowIndex": {"source": "constant", "value": 0},
        }}}}}
        excel = _build_excel({"创建订单": [
            ("明细:put_amount.standard_list",),
            ("#套", "值", "值", "值"),
            ("#字段", "cost_id", "unit_price", "rowIndex"),
            ("", "报关费", 10, 0),
            ("", None, None, None),   # 末尾整行空
        ]})
        sheets = de._read_sheets(excel)
        sets = de._sets_from_sheets(sheets, {"创建订单": "n1"})

        merged = de._merge_set(base, sets[0], {}, "第1套", {})

        body = merged["nodes"]["n1"]["params"]["body"]
        bare = body["put_amount.standard_list"]["value"]
        assert len(bare) == 1 and bare[0] == {"cost_id": "报关费", "unit_price": 10, "rowIndex": 0}

    def test_import_detail_blank_cell_does_not_inherit_base(self, app_client, world, tester):
        """明细行留空的单元格 = 该条目没有这个字段：不从底版同下标继承，也不进请求体。

        底版第 2 条带 specs=20GP；Excel 第 2 条 specs 留空 → 合并后不得出现 20GP"""
        _set_detail_row(app_client, world)
        with app_client.factory() as db:
            ds = db.query(models.DataSet).filter(models.DataSet.case_id == world.case_id,
                                                 models.DataSet.bound == True).first()
            row = db.query(models.DataSetRow).filter(models.DataSetRow.dataset_id == ds.id).first()
            body = row.data["nodes"]["n1"]["params"]["body"]
            body["put_amount.standard_list"] = {"source": "constant", "value": [
                {"cost_id": "报关费", "unit_price": 10, "rowIndex": 0},
                {"cost_id": "仓储费", "unit_price": 5, "specs": "20GP", "rowIndex": 1},
            ]}
            body["put_amount.standard_list.1.specs"] = {"source": "constant", "value": "20GP"}
            from sqlalchemy.orm.attributes import flag_modified
            flag_modified(row, "data")
            db.commit()

        excel = _build_excel({"创建订单": [
            ("明细:put_amount.standard_list",),
            ("#套", "值", "值", "值", "值"),
            ("#字段", "cost_id", "unit_price", "specs", "rowIndex"),
            ("", "报关费", 10, "40GP", 0),
            ("", "报关费", 40, None, 1),   # specs 留空
        ]})

        response = _import(app_client.client, world.case_id, excel, filename="留空.xlsx")

        assert response.status_code == 200, response.text
        body = _case_datasets(app_client, world.case_id)[1]["rows"][0]["nodes"]["n1"]["params"]["body"]
        assert body["put_amount.standard_list.0.specs"] == {"source": "constant", "value": "40GP"}
        assert "put_amount.standard_list.1.specs" not in body
        bare = body["put_amount.standard_list"]
        assert bare["source"] == "constant"
        assert bare["value"] == [{"cost_id": "报关费", "unit_price": 10, "specs": "40GP", "rowIndex": 0},
                                {"cost_id": "报关费", "unit_price": 40, "rowIndex": 1}]

    def test_import_detail_row_with_every_fillable_cell_blank_keeps_the_entry(self, app_client, world, tester):
        """明细行可填字段全部留空（只有 func 键在执行期补）：条目仍在，条数不缩"""
        _set_detail_row(app_client, world)
        excel = _build_excel({"创建订单": [
            ("明细:put_amount.standard_list",),
            ("#套", "值", "值", "值"),
            ("#字段", "cost_id", "unit_price", "rowIndex"),
            ("", "报关费", 10, 0),
            ("", None, None, None),
            ("", "仓储费", 5, 2),
        ]})

        response = _import(app_client.client, world.case_id, excel, filename="全空行.xlsx")

        assert response.status_code == 200, response.text
        body = _case_datasets(app_client, world.case_id)[1]["rows"][0]["nodes"]["n1"]["params"]["body"]
        assert "put_amount.standard_list.1.cost_id" not in body
        assert "put_amount.standard_list.1.unit_price" not in body
        assert body["put_amount.standard_list.2.cost_id"]["value"] == "仓储费"
        assert body["put_amount.standard_list.2.unit_price"]["value"] == 5
        assert body["put_amount.standard_list.2.rowIndex"]["value"] == 2

    def test_import_detail_without_field_row_is_rejected(self, app_client, world, tester):
        excel = _build_excel({"创建订单": [
            ("明细:put_amount.standard_list",),
            ("", "报关费", 10),
        ]})
        assert "缺少 #字段 行" in _import(app_client.client, world.case_id, excel).json()["detail"]

    def test_plan_execute_excel_with_detail_rows(self, app_client, world, tester, launches):
        """方案现场 Excel 明细区：每套展开一条记录，明细行数独立"""
        _set_detail_row(app_client, world)
        plan_id = _plan_with_member(app_client, world.case_id, world.dataset_id)
        excel = _build_excel({"创建订单": [
            ("明细:put_amount.standard_list",),
            ("#套", "值", "值", "值", "数据2", "数据2", "数据2"),
            ("#字段", "cost_id", "unit_price", "rowIndex", "cost_id", "unit_price", "rowIndex"),
            ("", "报关费", 10, 0, "装卸费", 8, 0),
            ("", "仓储费", 5, 1, None, None, None),
        ]})

        response = app_client.client.post(f"{PLANS}/{plan_id}/execute-excel",
                                          files={"file": ("费用.xlsx", excel, XLSX)})

        assert response.status_code == 200, response.text
        assert len(launches[0][0]) == 2
        first = launches[0][0][0].dataset_row["nodes"]["n1"]["params"]["body"]
        second = launches[0][0][1].dataset_row["nodes"]["n1"]["params"]["body"]
        assert first["put_amount.standard_list.1.cost_id"]["value"] == "仓储费"
        assert "put_amount.standard_list.1.cost_id" not in second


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


# ============ 值映射导入（字段字典 value_map：中文值升级 translate） ============

class TestValueMapImport:
    """常量字段配了值映射：导入中文值自动升级为 translate（执行期查表换编码），
    填的已是编码原样保留，两边都不匹配报错并列出可选项。"""

    UNIT_MAP = {"票": "vote", "箱型": "box", "计费吨": "ton"}

    def _add_unit_map(self, app_client, world):
        with app_client.factory() as db:
            db.add(models.FieldDictionary(project_id=world.project_id, key="unit", label="单位",
                                          value_map=dict(self.UNIT_MAP)))
            db.commit()

    def _last_dataset(self, app_client, world):
        with app_client.factory() as db:
            ds = db.query(models.DataSet).filter_by(case_id=world.case_id) \
                .order_by(models.DataSet.id.desc()).first()
            return dict(ds.rows[0].data or {})

    def test_chinese_value_upgrades_to_translate(self, app_client, world, tester):
        self._add_unit_map(app_client, world)
        excel = _build_excel({"创建订单": [("order_no", "ON-9", "客户订单号"),
                                          ("unit", "票", None)]})
        r = _import(app_client.client, world.case_id, excel, "值映射.xlsx")
        assert r.status_code == 200, r.text
        body = self._last_dataset(app_client, world)["nodes"]["n1"]["params"]["body"]
        assert body["unit"] == {"source": "translate", "value": "票", "map": dict(self.UNIT_MAP)}
        assert body["order_no"] == {"source": "constant", "value": "ON-9"}

    def test_array_path_falls_back_to_bare_key_map(self, app_client, world, tester):
        """明细区键（含数组下标的完整路径）也能按末段回退找到裸键的值映射"""
        self._add_unit_map(app_client, world)
        excel = _build_excel({"创建订单": [
            ("明细:put_amount.standard_list",),
            ("#套", "值"),
            ("#字段", "num", "unit"),
            ("#说明", None, None),
            ("", 2, "箱型"),
        ]})
        r = _import(app_client.client, world.case_id, excel, "明细值映射.xlsx")
        assert r.status_code == 200, r.text
        body = self._last_dataset(app_client, world)["nodes"]["n1"]["params"]["body"]
        assert body["put_amount.standard_list.0.unit"] == {
            "source": "translate", "value": "箱型", "map": dict(self.UNIT_MAP)}

    def test_already_coded_value_stays_constant(self, app_client, world, tester):
        self._add_unit_map(app_client, world)
        excel = _build_excel({"创建订单": [("unit", "box", None)]})
        r = _import(app_client.client, world.case_id, excel, "已编码.xlsx")
        assert r.status_code == 200, r.text
        body = self._last_dataset(app_client, world)["nodes"]["n1"]["params"]["body"]
        assert body["unit"] == {"source": "constant", "value": "box"}

    def test_unknown_value_reports_options(self, app_client, world, tester):
        self._add_unit_map(app_client, world)
        excel = _build_excel({"创建订单": [("unit", "托盘", None)]})
        r = _import(app_client.client, world.case_id, excel, "未知值.xlsx")
        assert r.status_code == 400, r.text
        assert "托盘" in r.json()["detail"] and "可选" in r.json()["detail"]

    def test_export_lists_value_map_candidates_in_description(self, app_client, world, tester):
        self._add_unit_map(app_client, world)
        with app_client.factory() as db:
            ds = db.get(models.DataSet, world.dataset_id)
            ds.rows[0].data = deepcopy(ROW)
            ds.rows[0].data["nodes"]["n1"]["params"]["body"]["unit"] = \
                {"source": "constant", "value": "vote"}
            from sqlalchemy.orm.attributes import flag_modified
            flag_modified(ds.rows[0], "data")
            db.commit()
        rows = _read_workbook(_export(app_client.client, world.dataset_id).content)["创建订单"]
        assert ("单位；可选：票、箱型、计费吨", "unit", "vote") in rows


class TestDescriptionFirstLayout:
    """说明列第一列的新布局（说明|键|值|数据2…）：键/说明列按表头名定位，数据列在键右侧连续"""

    def test_import_two_sets_with_description_first(self, app_client, world, tester):
        excel = _build_excel(
            {"创建订单": [("客户订单号", "order_no", "ON-A", "ON-B")]},
            header=("说明", "键", "值", "数据2"))
        r = _import(app_client.client, world.case_id, excel, "说明前置.xlsx")
        assert r.status_code == 200, r.text
        sets = _case_datasets(app_client, world.case_id)
        bodies = [d["rows"][0]["nodes"]["n1"]["params"]["body"]["order_no"] for d in sets[-2:]]
        assert bodies == [{"source": "constant", "value": "ON-A"},
                          {"source": "constant", "value": "ON-B"}]

    def test_import_legacy_header_still_accepted(self, app_client, world, tester):
        """旧格式（键|值|说明）与说明右移变体（键|值|值|说明）照常解析"""
        legacy = _build_excel({"创建订单": [("order_no", "ON-1", "客户订单号")]})
        assert _import(app_client.client, world.case_id, legacy, "旧.xlsx").status_code == 200
        shifted = _build_excel(
            {"创建订单": [("order_no", "ON-2", "ON-3", "客户订单号")]},
            header=("键", "值", "值", "说明"))
        r = _import(app_client.client, world.case_id, shifted, "变体.xlsx")
        assert r.status_code == 200, r.text
        sets = _case_datasets(app_client, world.case_id)
        bodies = [d["rows"][0]["nodes"]["n1"]["params"]["body"]["order_no"] for d in sets[-2:]]
        assert bodies == [{"source": "constant", "value": "ON-2"},
                          {"source": "constant", "value": "ON-3"}]

    def test_import_detail_block_with_description_first(self, app_client, world, tester):
        excel = _build_excel({"创建订单": [
            ("客户订单号", "order_no", "ON-9"),
            (None, "明细:put_amount.standard_list",),
            (None, "#套", "值"),
            (None, "#字段", "num", "unit"),
            (None, "#说明", None, None),
            (None, "", 2, "箱型"),
        ]}, header=("说明", "键", "值"))
        r = _import(app_client.client, world.case_id, excel, "明细说明前置.xlsx")
        assert r.status_code == 200, r.text
        with app_client.factory() as db:
            ds = db.query(models.DataSet).filter_by(case_id=world.case_id) \
                .order_by(models.DataSet.id.desc()).first()
            body = ds.rows[0].data["nodes"]["n1"]["params"]["body"]
        assert body["put_amount.standard_list.0.num"] == {"source": "constant", "value": 2}
