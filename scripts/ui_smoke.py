# -*- coding: utf-8 -*-
"""界面冒烟：Vite 开发服务器 + 拦截全部 /api 请求返回固定数据。

不连任何后端、不触碰任何真实数据——每一条冒烟项都是「界面在给定接口行为下应该长什么样」的断言，
改前端某处行为时如果它守的规则被破坏，跑一遍就会红。每批改动前端后跑一次（42+ 项会随批次增加）。

用法（仓库根）：
    cd platform/frontend && npx vite --host 127.0.0.1 --port 5199 --strictPort   # 终端 1
    python scripts/ui_smoke.py http://127.0.0.1:5199                              # 终端 2
依赖：requirements-dev.txt 里的 playwright（另需 python -m playwright install chromium）。
"""
import json
import re
import sys
import time

from playwright.sync_api import sync_playwright

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:5199"
NOW = "2026-12-08 15:00:00"
results = []


def ok(cond, name):
    results.append(bool(cond))
    print(("PASS " if cond else "FAIL ") + name)


USER = {"id": 1, "username": "boss", "name": "Boss", "role": "admin", "must_change_password": False,
        "created_at": NOW, "has_avatar": False}
PROJECT = {"id": 1, "name": "订单系统", "description": None, "sort_order": 0, "created_at": NOW,
           "created_by": 1, "updated_by": None}
ENV = {"id": 1, "project_id": 1, "name": "test", "base_url": "http://sut", "db_config": {"host": "db", "password": "******"},
       "login_config": {"enabled": True}, "notify_config": {}, "common_headers": {}, "cipher_config": None,
       "success_codes": "200", "timeout": 15, "node_retry_count": 0, "node_retry_interval": 1, "is_default": True,
       "sort_order": 0, "created_at": NOW, "created_by": 1}


def case(cid, name, bound, env_id=1):
    return {"id": cid, "project_id": 1, "group_id": None, "name": name, "env_id": env_id, "env_name": "test",
            "dag_config": {"nodes": [], "edges": []}, "node_configs": [], "bound_dataset_ids": bound,
            "involved_project_ids": [1], "created_at": NOW, "updated_at": NOW, "created_by": 1, "updated_by": 1}


CASES = [case(1, "定时启用的用例", [11]), case(2, "定时停用的用例", [12, 13]), case(3, "没绑环境的用例", [], None)]
SCHEDULES = [
    {"id": 1, "case_id": 1, "env_id": 1, "schedule_type": "daily", "daily_time": "08:00", "interval_minutes": None,
     "enabled": True, "last_run_at": None, "next_run_at": None, "created_at": NOW, "created_by": 1},
    {"id": 2, "case_id": 2, "env_id": 1, "schedule_type": "interval", "daily_time": None, "interval_minutes": 30,
     "enabled": False, "last_run_at": None, "next_run_at": None, "created_at": NOW, "created_by": 1},
]


def ds_node(node_id, name, params, keys=()):
    """数据集参数视图里的一个节点：fields 跟着参数走，参数表才有行可显示"""
    login = node_id == "n1"
    return {"node_id": node_id, "label": name, "api_id": 1 if login else 2,
            "api_name": "POST /login" if login else "POST /order/update",
            "fields": [{"key": k, "field_type": "string"} for k in keys], "params": params, "productions": []}


DATASETS = [
    {"id": 7, "project_id": 1, "case_id": 2, "name": "B 场景", "bound": True, "rows": [{"data": {"nodes": {}}}]},
    {"id": 8, "project_id": 1, "case_id": 1, "name": "A 场景", "bound": True, "rows": [{"data": {"nodes": {}}}]},
]
A_NODE = {"body": {
    "bl_no": {"source": "constant", "value": "SMOK-A"},
    "order_id": {"source": "ref", "node_id": "n1", "var_path": "order_id"},           # 上游 n1：两个用例都有
    "fee": {"source": "func", "func": "concat", "args": [{"name": "a", "kind": "ref", "node_id": "n3", "var_path": "currency"}]},  # 本节点 n3
}}
B_NODE = {"body": {
    "bl_no": {"source": "constant", "value": "SMOK-B"},
    "remark": {"source": "constant", "value": "只属于 B"},
}}
DATASET_VIEWS = {
    8: {"dataset_id": 8, "case_id": 1, "edges": [{"source": "n1", "target": "n3"}], "orphan_node_ids": [],
        "nodes": [ds_node("n1", "登录", {}), ds_node("n3", "修改提单", A_NODE, A_NODE["body"])]},
    7: {"dataset_id": 7, "case_id": 2, "edges": [], "orphan_node_ids": [],
        "nodes": [ds_node("n1", "登录", {}), ds_node("n7", "修改提单", B_NODE, B_NODE["body"])]},
}


def step(sid, name, status, assertions=None, error=None):
    return {"id": sid, "execution_id": 1, "node_id": f"n{sid}", "api_name": name, "api_path": "/x", "api_method": "POST",
            "request_headers": {}, "request_body": {"a": 1}, "response_status": 200,
            "response_body": {"error": error} if error else {"code": 200}, "response_time_ms": 10,
            "started_at": NOW, "ended_at": NOW, "status": status, "pre_process": None, "post_extract": [],
            "extracted_vars": {}, "assertions": assertions or []}


RECORD = {
    "id": 1, "case_id": 5, "case_name": "失败示例", "env_id": 1, "env_name": "test", "project_id": 1, "project_name": "订单系统",
    "status": "failed", "trigger_type": "manual", "started_at": NOW, "ended_at": NOW, "created_by": 1, "created_by_name": "Boss",
    "summary": {"total": 3, "passed": 0, "failed": 3}, "dataset_id": None, "dataset_row": None, "plan_id": None, "plan_name": None,
    "steps": [
        step(1, "创建订单", "failed", [{"id": 1, "step_id": 1, "rule_type": "json_path_equals", "rule_config": {},
                                      "result": False, "actual_value": "500", "expected_value": "200", "message": "期望 200，实际 500"}]),
        step(2, "查询订单", "blocked"),
        step(3, "核销订单", "skipped"),
    ],
}
# 跑到一半被打断（发版、重启）：已落库的步骤都是成功的，摘要里有停机时补算的「跑到哪了」
INTERRUPTED = {**RECORD, "id": 2, "status": "interrupted",
               "summary": {"total": 3, "passed": 2, "failed": 1, "error": "服务停止时执行未结束，被中断",
                           "leftover": ["n3"]},
               "steps": [step(1, "创建订单", "success"), step(2, "查询订单", "success")]}
# 排队时被打断：一步都没跑，摘要里只有原因
QUEUED_INTERRUPTED = {**RECORD, "id": 3, "status": "interrupted",
                      "summary": {"error": "服务停止时仍在排队，未开始执行"}, "steps": []}
# 方案里正在跑的成员：终止会连带同方案其余成员
PLAN_MEMBER = {**RECORD, "id": 4, "status": "running", "plan_id": 5, "summary": {}, "steps": []}
# 名称长度不一的用例：验证「被截断了悬浮才给完整名称」（字数不等于宽度，要看真实排版）
LONG_CASES = [case(11, "提交订单", []), case(12, "保存订舱费用并登记台账", []),   # 11 个字：宽屏放得下、窄屏放不下
              case(13, "跨系统应收应付核销链路回归用例", [])]                    # 15 个字：宽屏也放不下
STATE = {"groups_fail": False, "list_fail": False, "batch_calls": [], "key_create": False, "node_config": [], "change_password": [],
         "long_names": False, "env_warnings": []}


FILES = [
    {"id": 1, "name": "报关单.pdf", "content_type": "application/pdf", "size": 2048, "ref_count": 1,
     "category_id": None, "created_at": NOW, "created_by_name": "boss"},
    {"id": 2, "name": "发票.png", "content_type": "image/png", "size": 1024, "ref_count": 1,
     "category_id": None, "created_at": NOW, "created_by_name": "boss"},
    {"id": 3, "name": "logo.svg", "content_type": "image/svg+xml", "size": 512, "ref_count": 1,
     "category_id": None, "created_at": NOW, "created_by_name": "boss"},
]


def handle(route):
    req = route.request
    method, url = req.method, req.url
    path = re.sub(r"^https?://[^/]+", "", url).split("?")[0]
    if not path.startswith("/api/"):
        # 源码模块路径里也含 /api/（如 /src/api/index.ts）：不是接口请求，放行
        return route.continue_()
    query = url.split("?")[1] if "?" in url else ""

    def js(body, status=200):
        route.fulfill(status=status, content_type="application/json", body=json.dumps(body, ensure_ascii=False))

    if path == "/api/auth/me":
        return js(USER)
    if path == "/api/projects":
        return js([PROJECT])
    if path == "/api/environments":
        return js([ENV])
    # 环境编辑页：保存响应按 STATE["env_warnings"] 带 config_warnings（R4：先只警告不拦截）
    if path == "/api/environments" and method == "POST":
        return js({**ENV, "config_warnings": STATE["env_warnings"]})
    if re.fullmatch(r"/api/environments/\d+", path) and method == "GET":
        return js(ENV)
    if re.fullmatch(r"/api/environments/\d+", path) and method == "PUT":
        return js({**ENV, "config_warnings": STATE["env_warnings"]})
    if path == "/api/field-dictionaries/map":
        return js({})
    if path == "/api/users/simple":
        return js([{"id": 1, "name": "Boss"}])
    if path == "/api/case-groups" or path == "/api/api-groups":
        if STATE["groups_fail"]:
            return js({"detail": "分组服务暂时不可用（模拟）"}, 500)
        return js([{"id": 1, "project_id": 1, "parent_id": None, "name": "冒烟", "sort_order": 0}])
    if path == "/api/testcases" and method == "GET":
        if STATE["list_fail"]:
            return js({"detail": "用例服务不可用（模拟）"}, 500)
        return js(LONG_CASES if STATE["long_names"] else CASES)
    if path == "/api/schedules":
        return js(SCHEDULES)
    if path == "/api/datasets":
        return js(DATASETS)
    if re.fullmatch(r"/api/datasets/\d+/params-view", path):
        return js(DATASET_VIEWS[int(path.split("/")[3])])
    if re.fullmatch(r"/api/datasets/\d+/node-config", path) and method == "PUT":
        STATE["node_config"].append(json.loads(req.post_data))
        return js(DATASETS[0])
    if path == "/api/apis":
        return js([])
    if path == "/api/plans":
        return js([])
    if path == "/api/executions" and method == "GET":
        return js({"items": [], "total": 0})
    if path == "/api/executions/2" and method == "GET":
        return js(INTERRUPTED)
    if path == "/api/executions/3" and method == "GET":
        return js(QUEUED_INTERRUPTED)
    if path == "/api/executions/4" and method == "GET":
        return js(PLAN_MEMBER)
    if path == "/api/executions/1" and method == "GET":
        return js(RECORD)
    if re.fullmatch(r"/api/testcases/\d+", path) and method == "GET":
        return js(case(5, "失败示例", [1, 2]))
    if path == "/api/testcases/batch-execute" and method == "POST":
        STATE["batch_calls"].append(req.post_data)
        return js([{"id": 101, "case_id": 5}, {"id": 102, "case_id": 5}])
    if path == "/api/home/summary":
        return js({"api_count": 3, "case_count": 3, "recent_cases": [{"id": 5, "name": "失败示例"}],
                  "recent_execs": [RECORD], "stats": {"count": 1, "passed": 0, "rate": 0.0, "days": 7}})
    if path == "/api/api-keys" and method == "GET":
        return js({"detail": "密钥服务不可用（模拟）"}, 500)
    if path == "/api/api-keys" and method == "POST":
        return js({"detail": "归属项目不存在（模拟）"}, 400)
    if path == "/api/auth/change-password" and method == "POST":
        STATE["change_password"].append(json.loads(req.post_data))
        return js({"message": "密码修改成功", "token": "smoke-token-2"})
    if path == "/api/files" and method == "GET":
        return js(FILES)
    # 其余接口一律返回空列表 / 空对象，避免页面因缺数据抛错
    return js([] if method == "GET" else {"message": "ok"})


def text_of(page, selector):
    el = page.locator(selector)
    return el.inner_text() if el.count() else ""


with sync_playwright() as p:
    browser = p.chromium.launch(headless=True)
    ctx = browser.new_context(viewport={"width": 1500, "height": 950})
    # 数据集「导出 → 复制 → 粘贴 → 导入」要读写真实剪贴板
    ctx.grant_permissions(["clipboard-read", "clipboard-write"])
    page = ctx.new_page()
    # 「已看过上手指南」：首次访问首页会自动弹「上手指南」抽屉盖住页面（既有设计，非本批改动）
    page.add_init_script("localStorage.setItem('fin_api_test_token', 'smoke-token');"
                        "localStorage.setItem('fin_home_guide_seen', '1')")
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.route("**/api/**", handle)

    # ---------- 用例列表：定时图标（启用亮色 / 停用置灰）、中文 locale、删除确认文案 ----------
    page.goto(BASE + "/cases")
    page.wait_for_selector("text=定时启用的用例", timeout=20000)
    page.wait_for_timeout(600)
    enabled = page.locator(".schedule-mark:not(.is-disabled)")
    disabled = page.locator(".schedule-mark.is-disabled")
    ok(enabled.count() >= 1 and disabled.count() >= 1,
       f"B1 定时任务图标：启用 {enabled.count()} 处亮色、停用 {disabled.count()} 处置灰")
    ok("共 3 条" in page.content(), "B2 分页文案是中文（Total → 共 N 条）")
    ok("Cancel" not in page.content(), "B3 页面上没有英文 Cancel")

    # 删除确认文案 + 确认框按钮为中文
    page.locator("button[aria-label='更多操作']").first.click()
    page.wait_for_selector(".el-dropdown-menu__item:visible", timeout=8000)
    page.locator(".el-dropdown-menu__item:visible", has_text="删除用例").first.click()
    page.wait_for_selector(".el-message-box", timeout=5000)
    box = page.locator(".el-message-box")
    ok("执行记录" in box.inner_text() and "定时任务" in box.inner_text(), "B4 删除用例的确认文案列全连带范围（数据集 / 定时任务 / 执行记录）")
    ok(box.locator("button", has_text="取消").count() == 1 and box.locator("button", has_text="Cancel").count() == 0,
       "B5 确认框的取消键是中文")
    box.locator("button", has_text="取消").click()
    page.wait_for_timeout(300)

    # ---------- 分组接口失败：页面级错误块 + 重试恢复 ----------
    # ---------- 分组接口失败：页面级提示 + 重试恢复（列表本身照常可用） ----------
    STATE["groups_fail"] = True
    page.reload()
    page.wait_for_selector(".app-load-error", timeout=20000)
    page.wait_for_timeout(800)
    err_text = page.locator(".app-load-error").first.inner_text()
    ok("暂时不可用" in err_text and "分组加载失败" in err_text, "B6 分组加载失败时有页面级提示（此前静默空白）")
    ok(page.locator("text=定时启用的用例").count() > 0 and page.locator(".el-table__row").count() == 3,
       "B6a 分组失败不顶掉列表：用例表格照常展示")
    # 只重载列表（改「创建人」筛选触发 load）：分组错误提示必须保留，不能被「列表加载成功」冲掉
    page.locator(".page-head .el-select").first.click()
    page.wait_for_timeout(400)
    page.locator(".el-select-dropdown:visible .el-select-dropdown__item").first.click()
    page.wait_for_timeout(1200)
    ok(page.locator(".app-load-error").count() == 1 and page.locator(".el-table__row").count() == 3,
       "B6b 分组失败后只重载列表：提示保留、列表照常刷新")
    STATE["groups_fail"] = False
    page.locator(".app-load-error button", has_text="重试").click()
    page.wait_for_timeout(1200)
    ok(page.locator(".app-load-error").count() == 0 and page.locator("text=定时启用的用例").count() > 0,
       "B7 点重试后列表与分组一起恢复")

    # ---------- 列表接口失败：整块换成错误块，重试后恢复 ----------
    STATE["list_fail"] = True
    page.reload()
    page.wait_for_selector(".app-load-error", timeout=20000)
    page.wait_for_timeout(800)
    ok("用例服务不可用" in page.locator(".app-load-error").first.inner_text() and page.locator(".el-table__row").count() == 0,
       "B7a 列表加载失败：整块换成错误块（不出空表格）")
    STATE["list_fail"] = False
    page.locator(".app-load-error button", has_text="重试").click()
    page.wait_for_timeout(1200)
    ok(page.locator(".app-load-error").count() == 0 and page.locator(".el-table__row").count() == 3,
       "B7b 列表加载失败后点重试恢复")

    # ---------- 接口管理：同样的分组错误块 + 重试恢复 ----------
    STATE["groups_fail"] = True
    page.goto(BASE + "/apis")
    page.wait_for_selector(".app-load-error", timeout=20000)
    page.wait_for_timeout(600)
    ok("分组加载失败" in page.locator(".app-load-error").first.inner_text(), "B6c 接口管理：分组加载失败有页面级提示")
    ok(page.locator("text=暂无接口").count() > 0, "B6c2 接口管理：分组失败不顶掉主内容（空状态照常展示）")
    STATE["groups_fail"] = False
    page.locator(".app-load-error button", has_text="重试").click()
    page.wait_for_timeout(1500)
    ok(page.locator(".app-load-error").count() == 0 and page.locator("text=暂无接口").count() > 0,
       "B6d 接口管理：重试后恢复（提示消失、空状态仍在）")

    # ---------- 执行记录：状态筛选含「已终止」 ----------
    page.goto(BASE + "/executions")
    page.wait_for_selector(".el-select", timeout=20000)
    page.wait_for_timeout(600)
    page.locator(".el-select").nth(4).click()  # 项目 / 项目 / 执行人 / 执行方案 / 状态
    page.wait_for_timeout(400)
    opts = page.locator(".el-select-dropdown:visible .el-select-dropdown__item").all_inner_texts()
    ok("已终止" in opts, f"B8 执行记录的状态筛选含「已终止」（选项：{' / '.join(opts)}）")
    page.keyboard.press("Escape")
    page.wait_for_timeout(300)

    # ---------- 项目 / 环境：删除确认文案 ----------
    page.goto(BASE + "/projects")
    page.wait_for_selector("text=订单系统", timeout=20000)
    page.wait_for_timeout(500)
    page.locator(".el-table__row .el-button--danger").first.click()  # 行内操作是纯图标按钮
    page.wait_for_selector(".el-message-box", timeout=5000)
    t = page.locator(".el-message-box").inner_text()
    ok("API 密钥" in t and "执行记录" in t and "版本" in t, "B9 删除项目的确认文案列全连带范围")
    page.locator(".el-message-box button", has_text="取消").click()
    page.wait_for_timeout(300)

    page.goto(BASE + "/envs")
    page.wait_for_selector("text=http://sut", timeout=20000)
    page.wait_for_timeout(500)
    page.locator(".el-table__row .el-button--danger").first.click()
    page.wait_for_selector(".el-message-box", timeout=5000)
    t = page.locator(".el-message-box").inner_text()
    ok("解绑" in t and "定时任务" in t and "历史执行记录保留" in t, "B10 删除环境的确认文案说明解绑 / 定时任务 / 历史保留")
    page.locator(".el-message-box button", has_text="取消").click()
    page.wait_for_timeout(300)

    # ---------- 报告页：失败摘要区分「失败」与「未执行」；重新执行按绑定数据集分流 ----------
    page.goto(BASE + "/reports/1")
    page.wait_for_selector(".fail-summary", timeout=20000)
    page.wait_for_timeout(500)
    head = page.locator(".fail-summary-head").inner_text()
    ok("1 个步骤失败" in head and "2 个被阻断未执行" in head, f"C1 失败摘要分开计数：{head.strip()}")
    rows = page.locator(".fail-summary-item").all_inner_texts()
    ok(any("请求失败" in r or "条断言失败" in r for r in rows) and sum("未执行" in r for r in rows) == 2,
       "C2 摘要每行标注「N 条断言失败」或「未执行」，不再出现「0 条断言失败」")
    ok("0 条断言失败" not in "".join(rows), "C3 没有「0 条断言失败」这种误导文案")
    # ---------- 报告页：已中断（跑到一半被打断）给出原因、可断点续跑；排队时被打断的只给重新执行 ----------
    page.goto(BASE + "/reports/2")
    page.wait_for_selector(".exec-error-banner", timeout=20000)
    page.wait_for_timeout(500)
    ok("执行中断原因：服务停止时执行未结束，被中断" in page.locator(".exec-error-banner").inner_text(),
       "C3a 已中断的报告：横幅给出中断原因")
    ok(page.locator("button", has_text="断点续跑").count() == 1 and page.locator(".running-banner").count() == 0,
       "C3b 跑到一半被打断的：有「断点续跑」，不再自动刷新")
    ok("已中断" in page.locator(".verdict-stamp").inner_text(), "C3c 结论章是「已中断」")

    page.goto(BASE + "/reports/3")
    page.wait_for_selector(".verdict-stamp", timeout=20000)
    page.wait_for_timeout(500)
    ok(page.locator("button", has_text="断点续跑").count() == 0
       and page.locator("button", has_text="重新执行").count() == 1,
       "C3d 排队时被打断的（一步没跑）：没有「断点续跑」，只有「重新执行」")

    # 方案成员点「终止」：确认文案要列全连带范围（批量执行时多数成员都在排队，从任一成员的报告页终止都是整批停）
    page.goto(BASE + "/reports/4")
    page.wait_for_selector(".running-banner", timeout=20000)
    page.locator("button", has_text="终止").first.click()
    page.wait_for_selector(".el-message-box", timeout=5000)
    box_text = page.locator(".el-message-box").inner_text()
    ok(any(wording in box_text for wording in ("同一次方案执行里其余排队中 / 执行中的成员一并终止",      # 批次 3b 起
                                               "同方案其余排队中 / 执行中的成员一并终止")),             # 3b 之前
       "C3e 方案成员点「终止」：确认文案列全连带范围")
    page.locator(".el-message-box button", has_text="取消").click()
    page.wait_for_timeout(300)

    STATE["batch_calls"].clear()
    page.locator("button", has_text="重新执行").first.click()
    page.wait_for_url(re.compile(r"/executions\?case_id=5"), timeout=15000)
    ok(len(STATE["batch_calls"]) == 1 and '"case_ids":[5]' in STATE["batch_calls"][0].replace(" ", ""),
       "C4 报告页「重新执行」：绑定了多套数据集 → 批量执行并跳执行记录（此前必然报错）")

    # ---------- 首页快速执行：同样分流 ----------
    STATE["batch_calls"].clear()
    page.goto(BASE + "/home")
    page.wait_for_selector(".quick-row", timeout=20000)
    page.wait_for_timeout(500)
    page.locator(".quick-row button", has_text="运行").first.click()
    page.wait_for_url(re.compile(r"/executions\?case_id=5"), timeout=15000)
    ok(len(STATE["batch_calls"]) == 1, "C5 首页「快速执行」：多数据集用例走批量执行并跳执行记录")

    # ---------- API 密钥页：后端具体原因不再丢失 ----------
    page.goto(BASE + "/api-keys")
    page.wait_for_selector(".app-load-error", timeout=20000)
    ok("密钥服务不可用" in page.locator(".app-load-error").inner_text(), "C6 API 密钥页加载失败时显示后端给的具体原因")

    # ---------- 数据集：节点入参「导出」→ 另一个用例的同名节点「导入」（复制、粘贴走真实剪贴板） ----------
    # 线上以 http://IP 访问时 navigator.clipboard 不存在，复制走「隐藏文本框 + execCommand」的降级方案；
    # 127.0.0.1 本身算安全上下文，不把 clipboard API 拿掉会走不到降级方案，这里按线上形态验证
    page.add_init_script("Object.defineProperty(navigator, 'clipboard', { get: () => undefined, configurable: true })")
    page.evaluate("localStorage.setItem('fin_dataset_last', JSON.stringify({projectId: 1, caseId: 1, datasetId: 8, nodeId: 'n3'}))")
    page.goto(BASE + "/datasets")
    page.wait_for_selector(".node-actions", timeout=20000)
    page.wait_for_timeout(800)
    active_tab = page.locator(".node-tabs .el-tabs__item.is-active").inner_text()
    ok("A 场景" in page.locator(".main-head").inner_text() and "修改提单" in active_tab,
       f"E1 数据集页回到上次的节点：A 场景 · {active_tab.strip()}")

    page.locator(".node-actions button", has_text="导出").click()
    page.wait_for_selector(".export-json textarea", timeout=5000)
    export_text = page.locator(".export-json textarea").input_value()
    exported = json.loads(export_text)
    ok(exported.get("kind") == "fin-dataset-node" and exported.get("case") == "定时启用的用例"
       and exported.get("dataset") == "A 场景" and exported.get("node") == "n3" and exported.get("api") == "POST /order/update",
       "E2 节点「导出」：JSON 带出处（用例 / 数据集 / 节点 / 接口）")
    body = exported["params"]["body"]
    ok(body == A_NODE["body"], "E3 导出的参数连取值来源（常量 / 上游引用 / 带本节点引用的函数）都在")
    dlg = page.locator(".el-dialog", has_text="导出节点入参")
    ok("请求体 3 项：常量 1、函数 1、引用 1" in dlg.inner_text(), "E4 导出对话框按来源给出概况")

    page.locator(".el-dialog button", has_text="复制").click()
    page.wait_for_timeout(500)
    ok("已复制" in page.locator(".el-message").last.inner_text(), "E5 点「复制」（降级方案）提示成功")
    page.locator(".el-dialog button", has_text="关闭").click()
    page.wait_for_timeout(300)

    # 切到另一个用例的数据集、同名节点（这里节点 id 是 n7）
    page.locator(".side-node", has_text="定时停用的用例").first.click()
    page.wait_for_timeout(800)
    page.locator(".ds-chip", has_text="B 场景").click()
    page.wait_for_timeout(600)
    page.locator(".node-tabs .el-tabs__item", has_text="修改提单").click()
    page.wait_for_selector(".node-actions", timeout=5000)
    page.wait_for_timeout(400)

    paste_box = page.locator(".el-dialog textarea[placeholder^='粘贴该节点']")
    page.locator(".node-actions button", has_text="导入").click()
    paste_box.wait_for(state="visible", timeout=5000)
    paste_box.click()
    page.keyboard.press("Control+V")
    page.wait_for_timeout(400)
    ok(paste_box.input_value() == export_text, "E6 「导入」里 Ctrl+V 粘贴出来的就是刚复制的那份 JSON")

    page.locator(".el-dialog button", has_text="解析预览").click()
    page.wait_for_selector(".el-dialog .el-table__row", timeout=5000)
    t = page.locator(".el-dialog", has_text="导入节点入参").inner_text()
    ok("来自 用例「定时启用的用例」数据集「A 场景」节点「修改提单」" in t and "新增 2 个、替换 1 个参数" in t
       and "本节点另有 1 个参数导出里没有，保持不动" in t,
       "E7 解析预览：说明出处，并给出新增 / 替换 / 保持不动的数量")
    rows = page.locator(".el-dialog .el-table__row").all_inner_texts()
    replaced = sum("替换" in r for r in rows)
    added = sum("新增" in r for r in rows)
    ok(len(rows) == 3 and replaced == 1 and added == 2 and any("SMOK-A" in r and "SMOK-B" in r for r in rows)
       and any("引用 n1.order_id" in r for r in rows),
       f"E8 预览表逐个参数对照：{len(rows)} 行，替换 {replaced}、新增 {added}")

    page.locator(".el-dialog button", has_text="应用到草稿").click()
    page.wait_for_timeout(600)
    ok("已导入：新增 2 个、替换 1 个参数" in page.locator(".el-message").last.inner_text(), "E9 应用到草稿的反馈")
    page.locator(".node-actions button", has_text="保存").click()
    page.wait_for_timeout(1200)
    saved = STATE["node_config"]
    sb = ((saved[0].get("params") or {}).get("body") if saved else {}) or {}
    ok(len(saved) == 1 and saved[0].get("node_id") == "n7"
       and sb.get("bl_no") == {"source": "constant", "value": "SMOK-A"}                                   # 替换
       and sb.get("order_id") == A_NODE["body"]["order_id"]                                                # 上游引用原样
       and sb.get("fee", {}).get("args", [{}])[0].get("node_id") == "n7"                                  # 本节点引用跟着节点改成 n7
       and sb.get("remark") == B_NODE["body"]["remark"],                                                   # B 自己的参数还在
       "E10 保存：提交的入参里「本节点」引用已改成目标节点，上游引用原样，B 自己的参数还在")

    # ---------- 侧栏里被截断的名称：悬浮给完整名称（数据集页左侧用例树；按真实排版判断，不按字数） ----------
    def hover_tip(name):
        """悬浮到指定的名称上：返回（是否被截断，提示框里的文字）"""
        el = page.locator(".side-node .side-name", has_text=name).first
        el.hover()
        text = ""
        try:
            page.wait_for_selector(".el-popper:visible", timeout=3000)
            text = " | ".join(page.locator(".el-popper:visible").all_inner_texts())
        except Exception:
            text = ""
        truncated = el.evaluate("el => el.scrollWidth > el.clientWidth")
        page.mouse.move(700, 500)
        page.wait_for_timeout(700)
        return truncated, text

    STATE["long_names"] = True
    page.goto(BASE + "/datasets")
    page.wait_for_selector(".side-node .side-name", timeout=20000)
    page.wait_for_timeout(800)
    truncated, text = hover_tip("跨系统应收应付核销链路回归用例")
    ok(truncated and text == "跨系统应收应付核销链路回归用例", f"F1 宽屏：15 个字的名称被截断，悬浮给出完整名称（{text or '没有提示'}）")
    truncated, text = hover_tip("保存订舱费用并登记台账")
    ok((truncated and text == "保存订舱费用并登记台账") or (not truncated and not text),
       f"F2 宽屏：11 个字的名称{'被截断，给了完整名称' if truncated else '放得下，不弹提示'}（提示：{text or '无'}）")
    page.set_viewport_size({"width": 900, "height": 950})
    page.wait_for_timeout(800)
    truncated, text = hover_tip("保存订舱费用并登记台账")
    ok(truncated and text == "保存订舱费用并登记台账",
       f"F3 窄屏：同样 11 个字放不下了，悬浮给出完整名称（此前按「不超过 12 个字」把提示关掉了：{text or '没有提示'}）")
    page.set_viewport_size({"width": 1500, "height": 950})
    STATE["long_names"] = False

    # ---------- 修改密码页：空表单被行内校验拦下、不发请求；填对了带当前密码提交，并把响应里的新令牌存下来 ------
    # （vitest 环境里 el-form 的校验从不判失败，行内校验只能在真实浏览器里验）
    page.goto(BASE + "/change-password")
    page.wait_for_selector(".el-input__inner", timeout=20000)
    labels = page.locator(".el-form-item__label").all_inner_texts()
    ok(labels == ["当前密码", "新密码", "确认新密码"], f"G1 修改密码页有三项：当前密码、新密码、确认新密码（{labels}）")
    sent = len(STATE["change_password"])
    page.click(".submit-btn")
    page.wait_for_timeout(800)
    inline = page.locator(".el-form-item__error").all_inner_texts()
    ok(inline == ["请输入当前密码", "请输入新密码", "请再次输入新密码"], f"G2 空表单提交：三项行内校验都出来（{inline}）")
    ok(len(STATE["change_password"]) == sent, "G3 空表单提交：没有发请求")
    boxes = page.locator(".el-input__inner")
    boxes.nth(0).fill("OldPass123")
    boxes.nth(1).fill("NewPass456")
    boxes.nth(2).fill("NewPass456")
    page.click(".submit-btn")
    try:
        page.wait_for_function("localStorage.getItem('fin_api_test_token') === 'smoke-token-2'", timeout=10000)
        saved = True
    except Exception:
        saved = False
    ok(saved, "G4 改完先把响应里的新令牌存下来（旧令牌已作废，不存的话下一次请求就被踢回登录页）")
    body = STATE["change_password"][-1] if STATE["change_password"] else None
    ok(body == {"new_password": "NewPass456", "current_password": "OldPass123"},
       f"G5 提交时带上当前密码和新密码（{body}）")
    page.wait_for_timeout(500)
    # router.replace('/') 之后根路径自己再跳到 /home
    ok(page.url.rstrip("/") in (BASE.rstrip("/"), BASE.rstrip("/") + "/home"), f"G6 改完回到首页（{page.url}）")

    # ---------- 文件中心：SVG 记录没有预览入口；上传按钮的提示写明大小上限和不收的类型 ----------
    page.goto(BASE + "/files")
    page.wait_for_selector(".el-table__body tr", timeout=20000)
    page.wait_for_timeout(800)
    previews = [row.locator("[aria-label='预览']").count() for row in page.locator(".el-table__body tr").all()]
    ok(previews == [1, 1, 0], f"H1 PDF、图片有预览入口，SVG 没有（{previews}）")
    tip = page.locator(".page-head [title]").first.get_attribute("title") or ""
    ok("50MB" in tip and "SVG" in tip, f"H2 上传按钮的提示写明大小上限和不收的类型（{tip}）")

    # ---------- 环境编辑：配置类型校验只警告不拦截——保存照常生效，警告用不自动关的通知列出（R4） ----------
    save_btn = page.locator("button", has_text="保存 (Ctrl+S)")
    def close_notifications():
        """把遗留的通知都关掉，下一项检查才不被上一次的警告污染"""
        for btn in page.locator(".el-notification .el-notification__close-btn").all():
            btn.click()
        page.wait_for_timeout(300)

    page.goto(BASE + "/envs/edit/1")
    page.wait_for_selector("button:has-text('保存 (Ctrl+S)')", timeout=20000)
    page.wait_for_timeout(800)
    STATE["env_warnings"] = []
    save_btn.click()
    page.wait_for_selector(".save-check", timeout=8000)  # 保存成功的就地对勾
    page.wait_for_timeout(600)
    ok(page.locator(".el-notification", has_text="配置有警告").count() == 0, "I1 配置没有疑点：保存后不出警告通知")

    STATE["env_warnings"] = ["db_config.port：应为整数", "db_config 里未认识的键「passwd」：引擎不读它，请确认是否拼写有误"]
    save_btn.click()
    page.wait_for_selector(".el-notification", timeout=8000)
    note = page.locator(".el-notification", has_text="配置有警告")
    ok(note.count() == 1, "I2 配置有疑点：保存成功仍弹警告通知（保存已生效，警告是提醒不是失败）")
    body = note.first.inner_text()
    ok("db_config.port" in body and "passwd" in body, f"I3 通知列全警告内容（{body[:80]!r}…）")
    page.wait_for_timeout(2000)
    ok(page.locator(".el-notification", has_text="配置有警告").count() == 1, "I4 警告通知不自动关（duration: 0，用户来得及看完）")
    close_notifications()

    # ---------- 上手指南：六步 + 核心能力 + 容易踩的规则（隐含规则收进指南，不在页面加常驻小字） ----------
    page.goto(BASE + "/home")
    page.wait_for_selector("button:has-text('六步上手流程')", timeout=20000)
    page.locator("button", has_text="六步上手流程").first.click()
    page.wait_for_selector(".guide-body", timeout=8000)
    guide = page.locator(".guide-body")
    ok(guide.locator("h4", has_text="六步跑通第一个测试").count() == 1, "J1 上手指南有六步流程")
    ok(guide.locator("h4", has_text="容易踩的规则").count() == 1, "J2 指南有「容易踩的规则」一节（隐含规则的唯一常驻出口）")
    rules = guide.locator("h4", has_text="容易踩的规则").locator("xpath=following-sibling::div//b").all_inner_texts()
    ok(any("请求方法决定参数去向" in r for r in rules) and any("2xx 都算成功" in r for r in rules)
       and any("密钥只显示" in r for r in rules) and len(rules) >= 8,
       f"J3 规则条目齐全（{len(rules)} 条）")
    page.keyboard.press("Escape")
    page.wait_for_timeout(400)

    real_errors = [e for e in errors if "ResizeObserver" not in e and "Non-Error promise rejection" not in e]
    ok(not real_errors, f"D1 全程无页面脚本错误（{len(real_errors)} 个）")
    for e in real_errors[:5]:
        print("   pageerror:", e[:160])
    browser.close()

passed = sum(results)
print(f"\n{passed}/{len(results)} passed")
sys.exit(0 if passed == len(results) else 1)
