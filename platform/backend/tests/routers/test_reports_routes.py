"""报告路由（routers/reports.py）：执行报告详情与导出（CSV / HTML）。

真实的 app.main:app 跑在一次性内存 SQLite 上，经 TestClient 调真实路由。执行记录、步骤、断言是
引擎跑出来的历史数据，这里用 ORM 直接造；断言落在响应的字段、下载头和导出内容上。
导出是把内容直接当响应体返回的（不落文件），没有文件需要重定向；CSV 用标准库 csv 解析后再比。
"""
import csv
import io
from datetime import datetime
from types import SimpleNamespace

import pytest

from app import models

TESTER = 1  # conftest 登录替身 tester 的 id
CSV_HEADER = ["序号", "步骤名称", "方法", "路径", "HTTP状态码", "耗时(ms)", "步骤状态",
              "断言通过", "断言总数", "断言详情", "请求体", "响应体", "提取结果"]


@pytest.fixture()
def tester(app_client):
    """登录替身在库里的用户行：报告里的「执行人」靠它回填。"""
    with app_client.factory() as db:
        db.add(models.User(id=TESTER, username="tester", name="测试员", role="admin", password_hash="x"))
        db.commit()
    return TESTER


def _step(execution_id, now, node_id, api_name, **fields):
    # 引擎写步骤时不写 pre_process（遗留列，库里是 NULL）：造数照生产形态给 None
    base = {
        "execution_id": execution_id, "node_id": node_id, "api_name": api_name, "api_method": "POST",
        "api_path": "/order", "request_headers": {"X-Token": "t"}, "request_body": {"a": 1},
        "response_status": 200, "response_body": {"code": 0}, "response_time_ms": 12,
        "started_at": now, "ended_at": now, "status": "success", "pre_process": None,
        "post_extract": [], "extracted_vars": {},
    }
    base.update(fields)
    return models.StepRecord(**base)


def _seed_execution(app_client, *, with_steps=True, first_step_name="创建订单"):
    """项目 → 环境 → 用例 → 执行记录；默认两个步骤各带一条断言（一条通过、一条失败）。"""
    now = datetime(2026, 12, 9, 10, 0, 0)
    with app_client.factory() as db:
        project = models.Project(name="订单系统")
        db.add(project)
        db.flush()
        environment = models.Environment(project_id=project.id, name="test", base_url="http://sut")
        db.add(environment)
        db.flush()
        case = models.TestCase(project_id=project.id, name="下单链路", env_id=environment.id,
                               dag_config={"nodes": [], "edges": []})
        db.add(case)
        db.flush()
        record = models.ExecutionRecord(case_id=case.id, env_id=environment.id, status="failed",
                                        started_at=now, ended_at=now, created_by=TESTER,
                                        summary={"total": 2, "passed": 1, "failed": 1})
        db.add(record)
        db.flush()
        if with_steps:
            passed = _step(record.id, now, "n1", first_step_name)
            db.add(passed)
            db.flush()
            db.add(models.AssertionRecord(step_id=passed.id, rule_type="json_path_equals", rule_config={},
                                          result=True, actual_value="0", expected_value="0"))
            failed = _step(record.id, now, "n2", "查单", api_method="GET", api_path="/query", request_body={"id": 7},
                           response_status=500, response_body={"code": 500}, response_time_ms=30, status="failed")
            db.add(failed)
            db.flush()
            db.add(models.AssertionRecord(step_id=failed.id, rule_type="status_equals", rule_config={},
                                          result=False, actual_value="500", expected_value="200", message="状态码不符"))
        db.commit()
        return SimpleNamespace(execution_id=record.id, case_id=case.id, env_id=environment.id,
                               project_id=project.id)


def _csv_rows(content):
    return list(csv.reader(io.StringIO(content.decode("utf-8-sig"), newline="")))


class TestGetReport:
    def test_returns_the_execution_with_steps_assertions_and_resolved_names(self, app_client, tester):
        seeded = _seed_execution(app_client)

        response = app_client.client.get(f"/api/reports/executions/{seeded.execution_id}")

        assert response.status_code == 200
        report = response.json()
        assert (report["id"], report["status"], report["trigger_type"]) == (seeded.execution_id, "failed", "manual")
        assert (report["case_name"], report["env_name"]) == ("下单链路", "test")
        assert (report["project_id"], report["project_name"]) == (seeded.project_id, "订单系统")
        assert (report["created_by"], report["created_by_name"]) == (TESTER, "测试员")
        assert report["summary"] == {"total": 2, "passed": 1, "failed": 1}
        assert [(s["node_id"], s["api_name"], s["api_method"], s["api_path"], s["status"]) for s in report["steps"]] == [
            ("n1", "创建订单", "POST", "/order", "success"), ("n2", "查单", "GET", "/query", "failed")]
        assert [(a["rule_type"], a["result"], a["actual_value"], a["expected_value"])
                for s in report["steps"] for a in s["assertions"]] == [
            ("json_path_equals", True, "0", "0"), ("status_equals", False, "500", "200")]

    def test_keeps_showing_the_environment_name_after_the_environment_is_gone(self, app_client, tester):
        """删环境时把名字写进了 summary 快照：外键置空后报告照样显示环境名。"""
        seeded = _seed_execution(app_client)
        assert app_client.client.delete(f"/api/environments/{seeded.env_id}").status_code == 200

        report = app_client.client.get(f"/api/reports/executions/{seeded.execution_id}").json()

        assert (report["env_id"], report["env_name"]) == (None, "test")

    def test_names_the_plan_that_triggered_the_execution(self, app_client, tester):
        seeded = _seed_execution(app_client, with_steps=False)
        with app_client.factory() as db:
            plan = models.ExecutionPlan(project_id=seeded.project_id, name="夜间")
            db.add(plan)
            db.flush()
            db.query(models.ExecutionRecord).filter(models.ExecutionRecord.id == seeded.execution_id) \
                .update({models.ExecutionRecord.plan_id: plan.id})
            db.commit()
            plan_id = plan.id

        report = app_client.client.get(f"/api/reports/executions/{seeded.execution_id}").json()

        assert (report["plan_id"], report["plan_name"]) == (plan_id, "夜间")

    def test_unknown_execution_is_404(self, app_client):
        response = app_client.client.get("/api/reports/executions/999")

        assert response.status_code == 404
        assert response.json() == {"detail": "执行记录不存在"}


class TestExportCsv:
    def test_is_the_default_format_and_carries_a_download_header(self, app_client, tester):
        seeded = _seed_execution(app_client)

        response = app_client.client.get(f"/api/reports/executions/{seeded.execution_id}/export")

        assert response.status_code == 200
        assert response.headers["content-type"] == "text/csv; charset=utf-8"
        assert response.headers["content-disposition"] == f"attachment; filename=report_{seeded.execution_id}.csv"
        assert response.content.startswith(b"\xef\xbb\xbf"), "BOM：Excel 才会按 UTF-8 打开"
        assert _csv_rows(response.content) == [
            CSV_HEADER,
            ["1", "创建订单", "POST", "/order", "200", "12", "success", "1", "1",
             "json_path_equals:通过(0 vs 0)", '{"a": 1}', '{"code": 0}', "{}"],
            ["2", "查单", "GET", "/query", "500", "30", "failed", "0", "1",
             "status_equals:失败(500 vs 200)", '{"id": 7}', '{"code": 500}', "{}"],
        ]

    def test_fields_filter_controls_columns(self, app_client, tester):
        seeded = _seed_execution(app_client)

        response = app_client.client.get(f"/api/reports/executions/{seeded.execution_id}/export",
                                         params={"fields": "assertions"})

        rows = _csv_rows(response.content)
        assert rows[0] == CSV_HEADER[:10]
        assert rows[1] == ["1", "创建订单", "POST", "/order", "200", "12", "success", "1", "1",
                           "json_path_equals:通过(0 vs 0)"]

    def test_unknown_field_is_400_with_allowed_list(self, app_client, tester):
        seeded = _seed_execution(app_client)

        response = app_client.client.get(f"/api/reports/executions/{seeded.execution_id}/export",
                                         params={"fields": "request,secret"})

        assert response.status_code == 400
        assert response.json() == {"detail": "不支持的导出要素：secret（可选：request、response、assertions、extract）"}

    def test_an_execution_without_steps_has_only_the_header_row(self, app_client, tester):
        seeded = _seed_execution(app_client, with_steps=False)

        response = app_client.client.get(f"/api/reports/executions/{seeded.execution_id}/export",
                                         params={"format": "csv"})

        assert response.status_code == 200
        assert _csv_rows(response.content) == [CSV_HEADER]

    def test_cells_that_look_like_a_formula_are_neutralised(self, app_client, tester):
        """被测系统返回的文本会原样进 CSV：以 = + - @ 开头的单元格在 Excel 里会被当公式求值。"""
        seeded = _seed_execution(app_client, first_step_name='=HYPERLINK("http://evil.example","x")')

        response = app_client.client.get(f"/api/reports/executions/{seeded.execution_id}/export")

        assert _csv_rows(response.content)[1][1] == '\'=HYPERLINK("http://evil.example","x")'


class TestExportHtml:
    def test_is_a_self_contained_report_naming_the_run(self, app_client, tester):
        seeded = _seed_execution(app_client)

        response = app_client.client.get(f"/api/reports/executions/{seeded.execution_id}/export",
                                         params={"format": "html"})

        assert response.status_code == 200
        assert response.headers["content-type"] == "text/html; charset=utf-8"
        assert response.headers["content-disposition"] == f"attachment; filename=report_{seeded.execution_id}.html"
        html = response.content.decode("utf-8")
        assert html.startswith("<!DOCTYPE html>")
        assert f"<title>执行报告 #{seeded.execution_id}</title>" in html
        assert "下单链路" in html and "订单系统" in html and "测试员" in html
        assert html.count('class="nav-item"') == 2
        assert "状态码不符" in html, "失败摘要卡要透出首条失败断言的消息"

    def test_an_execution_without_steps_says_so(self, app_client, tester):
        seeded = _seed_execution(app_client, with_steps=False)

        response = app_client.client.get(f"/api/reports/executions/{seeded.execution_id}/export",
                                         params={"format": "html"})

        assert response.status_code == 200
        assert "暂无步骤数据" in response.content.decode("utf-8")

    def test_step_text_cannot_break_out_of_an_attribute(self, app_client, tester):
        """步骤名同时出现在文本节点和 title / data-* 属性里：一个引号就能闭合属性、注入事件。"""
        seeded = _seed_execution(app_client, first_step_name='x" onmouseover="alert(1)')

        response = app_client.client.get(f"/api/reports/executions/{seeded.execution_id}/export",
                                         params={"format": "html"})

        html = response.content.decode("utf-8")
        assert 'onmouseover="alert' not in html
        assert "x&quot; onmouseover=&quot;alert(1)" in html


class TestExportValidation:
    def test_rejects_an_unsupported_format(self, app_client, tester):
        seeded = _seed_execution(app_client)

        response = app_client.client.get(f"/api/reports/executions/{seeded.execution_id}/export",
                                         params={"format": "pdf"})

        assert response.status_code == 422
        assert response.json()["code"] == "validation_error"

    @pytest.mark.parametrize("report_format", ["csv", "html"])
    def test_unknown_execution_is_404_in_both_formats(self, app_client, report_format):
        response = app_client.client.get("/api/reports/executions/999/export",
                                         params={"format": report_format})

        assert response.status_code == 404
        assert response.json() == {"detail": "执行记录不存在"}


class TestExportBatch:
    """批量导出：勾选多条执行 → 一个 xlsx（汇总 sheet + 每条执行一个明细 sheet）"""

    def _export(self, app_client, ids, **payload):
        return app_client.client.post("/api/reports/executions/export-batch",
                                      json={"ids": ids, **payload})

    def test_returns_an_xlsx_with_summary_and_per_execution_sheets(self, app_client, tester):
        a = _seed_execution(app_client)
        b = _seed_execution(app_client)

        response = self._export(app_client, [a.execution_id, b.execution_id])

        assert response.status_code == 200
        assert (response.headers["content-type"]
                == "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        assert response.headers["content-disposition"].startswith("attachment; filename=report_batch_")
        from openpyxl import load_workbook
        wb = load_workbook(io.BytesIO(response.content))
        assert wb.sheetnames == ["汇总", f"下单链路-{a.execution_id}", f"下单链路-{b.execution_id}"]
        ws = wb["汇总"]
        assert ws.cell(1, 1).value == "执行ID" and ws.cell(1, 7).value == "状态"
        assert [ws.cell(2, 1).value, ws.cell(3, 1).value] == [a.execution_id, b.execution_id]
        assert [ws.cell(2, 7).value, ws.cell(3, 7).value] == ["failed", "failed"]
        assert ws.cell(2, 11).value == 2 and ws.cell(2, 12).value == 1  # 步骤数/步骤成功
        detail = wb[f"下单链路-{a.execution_id}"]
        assert detail.cell(1, 13).value == "提取结果"
        assert detail.cell(2, 2).value == "创建订单"

    def test_fields_filter_applies_to_detail_sheets(self, app_client, tester):
        seeded = _seed_execution(app_client)

        response = self._export(app_client, [seeded.execution_id], fields=["extract"])

        from openpyxl import load_workbook
        wb = load_workbook(io.BytesIO(response.content))
        detail = wb[f"下单链路-{seeded.execution_id}"]
        headers = [detail.cell(1, c).value for c in range(1, 20) if detail.cell(1, c).value]
        assert headers == ["序号", "步骤名称", "方法", "路径", "HTTP状态码", "耗时(ms)", "步骤状态", "提取结果"]

    def test_empty_ids_is_400(self, app_client, tester):
        response = self._export(app_client, [])
        assert response.status_code == 400
        assert response.json() == {"detail": "请先勾选要导出的执行记录"}

    def test_more_than_50_ids_is_400(self, app_client, tester):
        response = self._export(app_client, list(range(1, 52)))
        assert response.status_code == 400
        assert "一次最多导出 50 条" in response.json()["detail"]

    def test_missing_ids_are_404_listing_all_of_them(self, app_client, tester):
        seeded = _seed_execution(app_client)

        response = self._export(app_client, [seeded.execution_id, 998, 999])

        assert response.status_code == 404
        assert response.json() == {"detail": "执行记录不存在：998、999"}

    def test_unknown_field_is_400(self, app_client, tester):
        seeded = _seed_execution(app_client)

        response = self._export(app_client, [seeded.execution_id], fields=["nope"])

        assert response.status_code == 400
        assert "不支持的导出要素：nope" in response.json()["detail"]
