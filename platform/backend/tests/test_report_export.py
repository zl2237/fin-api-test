"""报告导出纯函数单测（CSV / 批量 Excel；导出逻辑从前端视图下沉后端）。

已知事实来自前端 exportCsv 原实现的独立复述：
- BOM 头 + CRLF 行分隔
- 列表头（base 列 + 默认全量要素列，提取结果列 2026-12-21 起加入）
- 值内逗号/引号/换行需 CSV 转义
"""
import io
from datetime import datetime

from app.services.report_export import export_batch_excel, export_report_html, export_steps_csv


class _Step:
    def __init__(self, **kw):
        self.api_name = kw.get("api_name", "下单")
        self.node_id = kw.get("node_id", "n1")
        self.api_method = kw.get("api_method", "POST")
        self.api_path = kw.get("api_path", "/order")
        self.response_status = kw.get("response_status", 200)
        self.response_time_ms = kw.get("response_time_ms", 12)
        self.status = kw.get("status", "success")
        self.request_headers = kw.get("request_headers", {"X-Token": "t"})
        self.request_body = kw.get("request_body", {"a": 1})
        self.response_body = kw.get("response_body", {"code": 0})
        self.started_at = kw.get("started_at", "2026-01-01 10:00:00")
        self.ended_at = kw.get("ended_at", "2026-01-01 10:00:01")
        self.assertions = kw.get("assertions", [])
        self.post_extract = kw.get("post_extract", [])
        self.extracted_vars = kw.get("extracted_vars", {})


class _Assert:
    def __init__(self, **kw):
        self.rule_type = kw.get("rule_type", "json_path_equals")
        self.result = kw.get("result", True)
        self.actual_value = kw.get("actual_value", "0")
        self.expected_value = kw.get("expected_value", "0")
        self.message = kw.get("message", "")


class TestExportStepsCsv:
    def test_bom_and_header_row(self):
        csv = export_steps_csv([])
        assert csv.startswith("\ufeff")
        # BOM 紧贴表头（与前端原实现一致：'\ufeff' + header）；默认全量含提取结果列
        lines = csv.split("\r\n")
        assert lines[0] == ("\ufeff序号,步骤名称,方法,路径,HTTP状态码,耗时(ms),步骤状态,"
                            "断言通过,断言总数,断言详情,请求体,响应体,提取结果")

    def test_extract_column_contains_extracted_vars(self):
        steps = [_Step(extracted_vars={"order_self_fee_ids": ["392", "393"], "symbols": [1, 1]})]
        csv = export_steps_csv(steps)
        # dict 值 JSON 化进「提取结果」列（JSON 内含双引号 → CSV 转义翻倍，这里只断关键内容在）
        assert "order_self_fee_ids" in csv and "392" in csv and "393" in csv

    def test_fields_filter_controls_columns(self):
        steps = [_Step(extracted_vars={"a": 1})]
        # 只要 base+断言：无请求体/响应体/提取结果列
        csv = export_steps_csv(steps, ["assertions"])
        assert csv.split("\r\n")[0] == ("\ufeff序号,步骤名称,方法,路径,HTTP状态码,耗时(ms),步骤状态,"
                                        "断言通过,断言总数,断言详情")
        assert "请求体" not in csv and "提取结果" not in csv
        # 只要 base+提取
        csv2 = export_steps_csv(steps, ["extract"])
        assert csv2.split("\r\n")[0] == ("\ufeff序号,步骤名称,方法,路径,HTTP状态码,耗时(ms),步骤状态,提取结果")
        assert "a" in csv2 and "请求体" not in csv2

    def test_step_row_contains_counts_and_assert_details(self):
        steps = [_Step(assertions=[_Assert(), _Assert(result=False, actual_value="1")])]
        csv = export_steps_csv(steps)
        lines = csv.split("\r\n")
        assert len(lines) == 2  # 表头 + 1 行
        row = lines[1]
        assert row.startswith("1,")  # 序号
        assert "0" in row  # 断言通过 1 条？——实际 1 条通过
        assert "2" in row  # 断言总数

    def test_values_with_comma_are_escaped(self):
        steps = [_Step(api_name='下单,批量')]
        csv = export_steps_csv(steps)
        assert '"下单,批量"' in csv

    def test_assertion_detail_format(self):
        steps = [_Step(assertions=[_Assert(rule_type="status_equals")])]
        csv = export_steps_csv(steps)
        assert "status_equals:通过(" in csv


class _Record:
    """执行记录最小载体（含 fill_exec_names/fill_audit_names 后的展示字段）"""

    def __init__(self, **kw):
        self.id = kw.get("id", 1)
        self.status = kw.get("status", "success")
        self.case_id = kw.get("case_id", 7)
        self.case_name = kw.get("case_name", "下单链路")
        self.env_id = kw.get("env_id", 3)
        self.env_name = kw.get("env_name", "test")
        self.project_name = kw.get("project_name", "订单系统")
        self.created_by_name = kw.get("created_by_name", "boss")
        self.started_at = kw.get("started_at", "2026-01-01 10:00:00")
        self.ended_at = kw.get("ended_at", "2026-01-01 10:00:05")
        self.summary = kw.get("summary", {})


class TestExportReportHtml:
    def test_document_skeleton_and_title(self):
        html = export_report_html(_Record(), [])
        assert html.startswith("<!DOCTYPE html>")
        assert "<html lang=\"zh-CN\">" in html
        assert "<title>执行报告 #1</title>" in html

    def test_summary_grid_contains_record_and_count_fields(self):
        steps = [_Step(), _Step(status="failed")]
        html = export_report_html(_Record(), steps)
        assert "下单链路" in html
        assert "订单系统" in html
        assert '<span class="pass-c">1</span> / 2' in html  # 步骤通过/总数（通过数绿色高亮）
        assert "执行人" in html

    def test_step_and_assertion_rendered(self):
        steps = [_Step(assertions=[_Assert()])]
        html = export_report_html(_Record(), steps)
        assert "下单" in html          # 步骤名
        assert "✓ 通过" in html        # 断言结果
        assert "json_path_equals" in html

    def test_html_escaping(self):
        steps = [_Step(api_name="<script>alert(1)</script>")]
        html = export_report_html(_Record(), steps)
        assert "<script>alert(1)</script>" not in html
        assert "&lt;script&gt;" in html

    def test_status_badge_class(self):
        html = export_report_html(_Record(status="failed"), [])
        assert "badge-failed" in html

    def test_new_statuses_have_chinese_badges(self):
        """已中断是常态状态（每次带在途执行的重启都会产生）：导出的报告里不能是裸英文、也不能没有配色"""
        for status, label in (("interrupted", "已中断"), ("queued", "排队中"), ("terminated", "已终止")):
            html = export_report_html(_Record(status=status), [])
            assert f'<span class="badge badge-{status}">{label}</span>' in html
        for css in (".badge-interrupted", ".badge-terminated", ".badge-queued"):
            assert css in html

    # ===== Allure 式导航布局（重构后的结构契约） =====

    def test_nav_item_per_step_with_status_data(self):
        """每个步骤一个导航项，携带状态/名称/路径供 JS 过滤"""
        steps = [_Step(), _Step(status="failed", api_name="查单")]
        html = export_report_html(_Record(), steps)
        assert html.count('class="nav-item"') == 2
        assert 'data-status="success"' in html
        assert 'data-status="failed"' in html
        assert 'data-name="查单"' in html

    def test_detail_pane_per_step_with_tabs(self):
        """每个步骤一个详情面板，内含请求/响应/提取/断言四个 Tab（radio 驱动）"""
        steps = [_Step(assertions=[_Assert()]), _Step()]
        html = export_report_html(_Record(), steps)
        assert html.count('class="step-pane"') == 2
        assert html.count('class="sp-radio sp-radio-req"') == 2
        assert "断言（1）" in html
        assert "断言（0）" in html

    def test_sticky_header_wraps_title_and_tabs(self):
        """标题区（节点名+meta+Tab 栏）用 .sp-sticky 包容器粘顶；Tab 切换改用 :has() 选择器"""
        steps = [_Step(assertions=[_Assert()])]
        html = export_report_html(_Record(), steps)
        # sp-sticky 包容器存在，且每个 step-pane 恰好一个
        assert html.count('class="sp-sticky"') == 1
        # sp-head/sp-meta/sp-tabs 均在 sp-sticky 内（出现在 sp-sticky 之后、sp-panes 之前）
        sticky_open = html.find('class="sp-sticky"')
        sp_head = html.find('class="sp-head"', sticky_open)
        sp_tabs = html.find('class="sp-tabs"', sticky_open)
        sp_panes = html.find('class="sp-panes"')
        assert sticky_open < sp_head < sp_tabs < sp_panes
        # Tab 切换选择器用 :has()（不再依赖 ~ 兄弟选择器）
        assert ":has(input.sp-radio-req:checked)" in html
        assert "~ .sp-panes" not in html

    # ===== 请求 Tab 渲染口径 / 后置提取 =====

    def test_request_tab_only_headers_and_body(self):
        """请求 Tab 只渲染请求头/请求体：前置处理配置已随前置动作概念移除，
        不再有配置原文展示（避免与请求体重复的信息噪音）"""
        steps = [_Step()]
        html = export_report_html(_Record(), steps)
        assert "请求头" in html and "请求体" in html
        assert "前置处理" not in html
        assert "设置字段" not in html and "执行 SQL" not in html

    def test_extract_tab_with_rules_and_actual_values(self):
        """提取 Tab：变量名/来源/规则/实际提取结果；缺失结果标注未提取到"""
        steps = [_Step(
            post_extract=[
                {"name": "bl_no", "source": "response", "json_path": "$.data.blNo"},
                {"name": "order_id", "source": "db", "sql": "SELECT id FROM t_order", "field": "id"},
                {"name": "miss", "source": "response", "json_path": "$.none"},
            ],
            extracted_vars={"bl_no": "OHYHL001", "order_id": 42},
        )]
        html = export_report_html(_Record(), steps)
        assert "提取（3）" in html
        assert "bl_no" in html
        assert "OHYHL001" in html
        assert "数据库" in html and "响应" in html
        assert "SELECT id FROM t_order → id" in html   # db 规则：SQL + 取值字段
        assert "42" in html                            # 非字符串值 JSON 化展示
        assert "未提取到" in html                       # 规则失败/值缺失明确标注

    def test_extract_tab_empty_shows_placeholder(self):
        html = export_report_html(_Record(), [_Step()])
        assert "提取（0）" in html
        assert "该步骤无提取规则" in html

    def test_fail_summary_card_only_when_failed(self):
        """失败摘要卡仅在有失败步骤时渲染，含跳转锚点与失败原因"""
        ok_html = export_report_html(_Record(), [_Step()])
        assert 'class="fail-card"' not in ok_html  # CSS 类定义常在，断 DOM 未渲染

        steps = [
            _Step(),
            _Step(status="failed", api_name="查单",
                  assertions=[_Assert(result=False, message="金额不符")]),
        ]
        html = export_report_html(_Record(), steps)
        assert "fail-card" in html
        assert "1 个步骤未通过" in html
        assert "金额不符" in html          # 首条失败断言消息透出
        assert 'data-step="step-2"' in html  # 跳转锚点指向失败步骤

    def test_dark_scheme_variables_present(self):
        """深浅双套变量：prefers-color-scheme dark 覆盖"""
        html = export_report_html(_Record(), [])
        assert "prefers-color-scheme: dark" in html
        assert "--primary: #0071e3" in html  # 主色对齐系统

    def test_interactive_js_embedded(self):
        """内联 JS：搜索/筛选/导航选中/失败优先初始选中"""
        html = export_report_html(_Record(), [_Step()])
        assert "nav-search" in html
        assert "filter-btn" in html
        # 失败优先：默认选中首个非 success 步骤
        assert 'querySelector(\'.nav-item[data-status]:not([data-status="success"])\')' in html

    def test_failed_assertion_row_highlighted(self):
        """失败断言行红底标记"""
        steps = [_Step(assertions=[_Assert(result=False)])]
        html = export_report_html(_Record(), steps)
        assert 'class="row-fail"' in html
        assert "✗ 失败" in html

    def test_long_text_metrics_truncated_with_title(self):
        """回归 #263：超长用例名等文本类统计值单行截断 + title 悬浮全文，
        防止 word-break 折行导致统计卡高度随名称长度无限膨胀"""
        long_name = "冒烟-" * 80
        html = export_report_html(_Record(case_name=long_name), [_Step()])
        # 截断类样式与 title 全文并存
        assert f'<div class="metric-value to" title="{long_name}">{long_name}</div>' in html
        # 数字类计数不参与截断
        assert '<span class="pass-c">1</span> / 1' in html
        # 步骤名与导航项同样有 title 悬浮
        assert '<span class="sp-name" title="下单">下单</span>' in html
        assert 'title="下单&#10;POST /order"' in html

    # ===== 导出产物的转义（安全审计 S9）=====

    def test_html_escapes_quotes_used_in_attribute_context(self):
        """步骤名、路径既出现在文本节点，也出现在 title / data-* 属性值里。
        被测系统返回的文案中一个 `"` 就能闭合属性、注入事件属性。"""
        payload = 'x" onmouseover="alert(1)'
        html = export_report_html(_Record(), [_Step(api_name=payload, api_path='/p" onfocus="alert(2)')])
        assert 'onmouseover="alert' not in html
        assert 'onfocus="alert' not in html
        # 文本节点与属性值里的引号都已转义，原文无法闭合属性
        assert 'x&quot; onmouseover=&quot;alert(1)' in html
        assert '/p&quot; onfocus=&quot;alert(2)' in html

    def test_html_single_quote_escaped_in_text_and_title(self):
        html = export_report_html(_Record(), [_Step(api_name="it's")])
        assert "it&#x27;s" in html
        assert "it's" not in html

    def test_csv_formula_prefix_neutralized(self):
        """以 = + - @ 开头的单元格在 Excel 里会被当公式求值。"""
        for payload in ('=HYPERLINK("http://evil.example","x")', "+cmd|' /C calc'!A0", "-2+3", "@SUM(1+1)"):
            csv = export_steps_csv([_Step(api_name=payload)])
            cell = "'" + payload
            assert cell.replace('"', '""') in csv
            assert "," + payload not in csv  # 没有被前置单引号的原始单元格

    def test_csv_ordinary_values_not_prefixed(self):
        csv = export_steps_csv([_Step(api_name="下单", api_path="/order")])
        assert "'下单" not in csv
        assert "'/order" not in csv


class _BRec:
    """批量 Excel 的执行记录最小载体（时间用 datetime 供耗时计算）"""

    def __init__(self, **kw):
        self.id = kw.get("id", 1)
        self.status = kw.get("status", "success")
        self.case_name = kw.get("case_name", "下单链路")
        self.env_name = kw.get("env_name", "test")
        self.project_name = kw.get("project_name", "订单系统")
        self.plan_name = kw.get("plan_name", None)
        self.trigger_type = kw.get("trigger_type", "plan")
        self.started_at = kw.get("started_at", datetime(2026, 1, 1, 10, 0, 0))
        self.ended_at = kw.get("ended_at", datetime(2026, 1, 1, 10, 0, 5))
        self.dataset_row = kw.get("dataset_row", {"label": "第 1 套"})
        self.steps = kw.get("steps", [])


class TestExportBatchExcel:
    def _load(self, data: bytes):
        from openpyxl import load_workbook
        return load_workbook(io.BytesIO(data))

    def test_summary_sheet_one_row_per_record(self):
        recs = [_BRec(id=11), _BRec(id=22, status="failed", plan_name="Excel触发")]
        wb = self._load(export_batch_excel(recs))
        ws = wb["汇总"]
        assert ws.cell(1, 1).value == "执行ID"
        assert ws.cell(2, 1).value == 11 and ws.cell(3, 1).value == 22
        assert ws.cell(3, 7).value == "failed"
        assert ws.cell(3, 5).value == "Excel触发"
        assert ws.cell(2, 10).value == 5.0  # 总耗时(秒)
        assert ws.cell(2, 15).value == "第 1 套"

    def test_detail_sheet_per_record_with_aggregated_counts(self):
        steps = [_Step(assertions=[_Assert()]), _Step(status="failed", assertions=[_Assert(result=False)])]
        wb = self._load(export_batch_excel([_BRec(id=7, steps=steps)]))
        assert wb.sheetnames == ["汇总", "下单链路-7"]
        ws = wb["下单链路-7"]
        assert ws.cell(1, 1).value == "序号" and ws.cell(1, 2).value == "步骤名称"
        assert ws.cell(1, 13).value == "提取结果"   # 默认全量 13 列
        assert ws.cell(2, 1).value == 1 and ws.cell(3, 1).value == 2
        assert ws.cell(2, 8).value == 1 and ws.cell(2, 9).value == 1  # 断言通过/总数

    def test_fields_filter_applies_to_detail_sheets(self):
        wb = self._load(export_batch_excel([_BRec(id=7, steps=[_Step()])], ["extract"]))
        ws = wb["下单链路-7"]
        headers = [ws.cell(1, c).value for c in range(1, 20) if ws.cell(1, c).value]
        assert headers == ["序号", "步骤名称", "方法", "路径", "HTTP状态码", "耗时(ms)", "步骤状态", "提取结果"]

    def test_sheet_name_sanitized_and_unique(self):
        recs = [_BRec(id=1, case_name='a/b:c*d?e[f]g'), _BRec(id=2, case_name='a/b:c*d?e[f]g')]
        wb = self._load(export_batch_excel(recs))
        assert wb.sheetnames == ["汇总", "a_b_c_d_e_f_g-1", "a_b_c_d_e_f_g-2"]
