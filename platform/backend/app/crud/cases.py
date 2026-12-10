"""用例域：用例的分组归属规则。"""
from sqlalchemy.orm import Session

from .. import models


def refuse_foreign_group(db: Session, case_ids: list[int], group_id: int) -> None:
    """批量移动用例（不带项目视角）：目标分组必须属于每一个要移动的用例所在的项目。
    此前不查——项目 B 的分组能写到项目 A 的用例上，这个用例在两个项目的分组树里都看不到。
    分组不存在的不在这里管：落库时外键会拦（409）"""
    group = db.get(models.CaseGroup, group_id)
    if group is None:
        return
    moved = (db.query(models.TestCase.id, models.TestCase.name, models.TestCase.project_id)
             .filter(models.TestCase.id.in_(case_ids)).all())
    for _, name, project_id in moved:
        if project_id != group.project_id:
            raise ValueError(f"目标分组不属于用例「{name}」所在的项目（分组按项目隔离）")
