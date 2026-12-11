"""版本回滚测试用的造数助手（tests/test_rollback_restore.py、tests/test_rollback_safety.py 共用）。

每条执行记录带 1 个步骤、1 条断言；画布节点上存着接口 id 和接口名 / 方法 / 路径的显示副本，
和前端保存的形状一致。
"""
from sqlalchemy import event

from app import models
from app.crud import versions


def project(db, name="订单系统") -> models.Project:
    row = models.Project(name=name)
    db.add(row)
    db.flush()
    return row


def env(db, project, name="test") -> models.Environment:
    row = models.Environment(project_id=project.id, name=name, base_url=f"http://{name}")
    db.add(row)
    db.flush()
    return row


def group(db, model, project, name, parent=None):
    row = model(project_id=project.id, name=name, parent_id=parent.id if parent else None)
    db.add(row)
    db.flush()
    return row


def api(db, project, code, *, name=None, path=None, method="POST", group=None, keys=(), templates=(),
        created_by=None):
    """接口；keys 是字段路径，templates 是契约模板名（字段清单取全部 keys）"""
    row = models.ApiDefinition(project_id=project.id, group_id=group.id if group else None, name=name or code,
                               code=code, method=method, path=path or f"/{code}",
                               request_template={}, headers_template={}, created_by=created_by)
    db.add(row)
    db.flush()
    for key in keys:
        db.add(models.ApiField(api_id=row.id, key=key, label=f"{key}的中文名", field_type="string"))
    for template in templates:
        db.add(models.ApiContractTemplate(api_id=row.id, name=template, field_keys=list(keys)))
    db.flush()
    return row


def canvas(*apis) -> dict:
    """每个接口一个画布节点（n1、n2……），节点上带接口 id 和显示副本"""
    return {"nodes": [
        {"id": f"n{index}", "label": row.name,
         "data": {"label": row.name, "api_id": row.id, "api_method": row.method, "api_path": row.path}}
        for index, row in enumerate(apis, start=1)], "edges": []}


def case(db, project, name, *, apis=(), group=None, env=None, dag=None, created_by=None):
    """用例：每个接口一个节点，画布节点和节点配置绑的是同一个接口"""
    row = models.TestCase(project_id=project.id, group_id=group.id if group else None, name=name,
                          env_id=env.id if env else None, dag_config=dag or canvas(*apis),
                          created_by=created_by)
    db.add(row)
    db.flush()
    for node in row.dag_config["nodes"]:
        bound = (node.get("data") or {}).get("api_id")
        db.add(models.CaseNodeConfig(case_id=row.id, node_id=node["id"], api_id=bound))
    db.flush()
    return row


def dataset(db, case, name, *, bound=True, created_by=7) -> models.DataSet:
    row = models.DataSet(project_id=case.project_id, case_id=case.id, name=name, bound=bound, created_by=created_by)
    db.add(row)
    db.flush()
    db.add(models.DataSetRow(dataset_id=row.id, row_index=1, data={"nodes": {"n1": {"params": {"body": {"bl_no": "BL1"}}}}}))
    db.flush()
    return row


def schedule(db, case, env, *, enabled=True, created_by=9) -> models.TestSchedule:
    row = models.TestSchedule(case_id=case.id, env_id=env.id, schedule_type="interval", interval_minutes=10,
                              enabled=enabled, created_by=created_by)
    db.add(row)
    db.flush()
    return row


def plan_item(db, project, case, *, run_count=2, sort_order=1) -> models.ExecutionPlanItem:
    plan = models.ExecutionPlan(project_id=project.id, name="夜间")
    db.add(plan)
    db.flush()
    row = models.ExecutionPlanItem(plan_id=plan.id, case_id=case.id, run_count=run_count, sort_order=sort_order)
    db.add(row)
    db.flush()
    return row


def execution(db, case, *, status="success") -> models.ExecutionRecord:
    """一条执行记录，带 1 个步骤、1 条断言"""
    record = models.ExecutionRecord(case_id=case.id, status=status, trigger_type="manual", summary={"total": 1})
    db.add(record)
    db.flush()
    step = models.StepRecord(execution_id=record.id, node_id="n1", status="success", request_headers={},
                             request_body={}, response_body={}, post_extract=[], extracted_vars={})
    db.add(step)
    db.flush()
    db.add(models.AssertionRecord(step_id=step.id, rule_type="json_path_equals", rule_config={}, result=True))
    db.flush()
    return record


def snapshot(db, project, name="v1") -> models.ProjectVersion:
    return versions.create_project_version(db, project.id, name, None)


def drop_case(db, case_row):
    """用户删掉了这个用例（连同节点配置）。测试里造的用例没有数据集、定时任务、执行记录"""
    db.delete(case_row)                 # 节点配置随用例级联删除
    db.flush()


def drop_api(db, row):
    """用户删掉了这个接口：字段和契约模板随之删除（测试里没有节点再绑着它）"""
    for template in db.query(models.ApiContractTemplate).filter_by(api_id=row.id):
        db.delete(template)
    for field in db.query(models.ApiField).filter_by(api_id=row.id):
        db.delete(field)
    db.delete(row)
    db.flush()


def node_config(db, case_row, node_id) -> models.CaseNodeConfig:
    return db.query(models.CaseNodeConfig).filter(models.CaseNodeConfig.case_id == case_row.id,
                                                  models.CaseNodeConfig.node_id == node_id).one()


def keep_ids_moving(db):
    """SQLite 删掉最大的那一行后，下一行会复用它的行号。在别的项目里放两个不动的接口 / 用例
    （要让它们的 id 比之后会被删掉的行大，所以在删之前调），重建出来的行就一定拿到新的 id
    （MySQL 的自增本来就不复用）"""
    other = project(db, "别的项目")
    api(db, other, "spacer_api")
    case(db, other, "占位的用例")
    return other


def of_project(db, model, project):
    return db.query(model).filter(model.project_id == project.id).order_by(model.id).all()


def names(db, model, project) -> list[str]:
    return [row.name for row in of_project(db, model, project)]


def by_code(db, code) -> models.ApiDefinition:
    return db.query(models.ApiDefinition).filter(models.ApiDefinition.code == code).one()


def version_names(db, project) -> list[str]:
    return [v.name for v in db.query(models.ProjectVersion).filter(models.ProjectVersion.project_id == project.id)
            .order_by(models.ProjectVersion.version_no).all()]


def fail_on_delete_of(db, model, message="磁盘满了"):
    """让下一条删这张表的语句当场失败（模拟回滚做到一半出错）。用完调 stop()"""

    def blow_up(conn, cursor, statement, parameters, context, executemany):
        if statement.lstrip().upper().startswith(f"DELETE FROM {model.__tablename__.upper()}"):
            raise RuntimeError(message)

    event.listen(db.get_bind(), "before_cursor_execute", blow_up)
    return lambda: event.remove(db.get_bind(), "before_cursor_execute", blow_up)


def shift_snapshot_ids(version, offset=1000):
    """模拟「改动前的回滚换过 id」留下的老快照：快照里记的 id 和现在的行对不上"""
    snap = version.snapshot
    for item in snap["apis"]:
        item["id"] += offset
        for template in item.get("templates") or []:
            template["id"] += offset
    for item in snap["cases"]:
        item["id"] += offset
        for cfg in item["node_configs"]:
            if cfg.get("api_id") is not None:
                cfg["api_id"] += offset
            if cfg.get("contract_template_id") is not None:
                cfg["contract_template_id"] += offset
        for node in (item.get("dag_config") or {}).get("nodes", []):
            if (node.get("data") or {}).get("api_id") is not None:
                node["data"]["api_id"] += offset
    for key in ("api_groups", "case_groups"):
        for item in snap.get(key) or []:
            if item.get("id") is not None:
                item["id"] += offset
            if item.get("parent_id") is not None:
                item["parent_id"] += offset
