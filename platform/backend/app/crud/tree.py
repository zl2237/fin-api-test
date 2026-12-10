"""树形结构（文件分类、接口分组）的公共规则：上级的归属与树的形状。"""
from sqlalchemy.orm import Session

from ..core.errors import AppError


def descendant_ids(db: Session, model, node_id: int) -> list[int]:
    """这个节点的全部后代 id（不含自己），一层一层往下查。
    见过的不再往下查：存量里可能有环（自己指向自己、两个节点互为上级——改动前的接口写得出来），
    不设防的话会一直查下去，请求永远不返回"""
    ids: list[int] = []
    seen = {node_id}
    frontier = [node_id]
    while frontier:
        frontier = [i for (i,) in db.query(model.id).filter(model.parent_id.in_(frontier)).all()
                    if i not in seen]
        seen.update(frontier)
        ids += frontier
    return ids


def check_parent(db: Session, model, *, project_id: int | None, node_id: int | None,
                 parent_id: int | None, kind: str) -> None:
    """上级必须是同一个项目的，不能是自己或自己的后代（否则树就断了）。

    kind 是这类节点的中文名（「分类」「分组」），拼进给用户看的话里。
    上级不存在的不在这里管：落库时外键会拦（409）"""
    if parent_id is None:
        return
    if parent_id == node_id:
        raise AppError(f"不能把{kind}移到它自己或它的子{kind}下面")
    parent = db.get(model, parent_id)
    if parent is None:
        return
    if parent.project_id != project_id:
        raise AppError(f"父{kind}不属于同一个项目")
    if node_id is not None and parent_id in descendant_ids(db, model, node_id):
        raise AppError(f"不能把{kind}移到它自己或它的子{kind}下面")
