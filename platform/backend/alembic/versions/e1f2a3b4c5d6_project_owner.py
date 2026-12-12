"""项目加「创建人」owner_id（重构路线图 R3，审计 SEC-04）

删除项目 / 环境、管理项目的 API 密钥、清理项目的执行记录，只有管理员或项目的创建人能做
（此前任何一个成员都能删任何项目）。

存量项目的归属 = 创建人（created_by）；没有记录创建人、或创建人已经不在了的，归给第一个管理员。

可空列，向前兼容：旧代码不读写它。迁移之后、重启之前旧代码建的项目这一列是空的，
应用按 created_by 兜底（auth.project_owner_id）。

Revision ID: e1f2a3b4c5d6
Revises: d0e1f2a3b4c5
Create Date: 2026-12-12
"""
from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = 'e1f2a3b4c5d6'
down_revision = 'd0e1f2a3b4c5'
branch_labels = None
depends_on = None


def backfill_owners(bind) -> None:
    """存量项目的归属：创建人还在的归创建人，其余（没有记录创建人的、创建人已经被删掉的）归第一个管理员。
    没有管理员时留着为空，只有管理员能管"""
    bind.execute(sa.text(
        "UPDATE projects SET owner_id = created_by "
        "WHERE owner_id IS NULL AND created_by IN (SELECT id FROM users)"))
    first_admin = bind.execute(sa.text("SELECT MIN(id) FROM users WHERE role = 'admin'")).scalar()
    if first_admin is not None:
        bind.execute(sa.text("UPDATE projects SET owner_id = :admin WHERE owner_id IS NULL"),
                     {"admin": first_admin})


def upgrade() -> None:
    op.add_column(
        'projects',
        sa.Column('owner_id', sa.Integer(), nullable=True,
                  comment='项目创建人 user_id：只有管理员或创建人能删除项目、管理它的 API 密钥和执行记录'),
    )
    backfill_owners(op.get_bind())


def downgrade() -> None:
    op.drop_column('projects', 'owner_id')
