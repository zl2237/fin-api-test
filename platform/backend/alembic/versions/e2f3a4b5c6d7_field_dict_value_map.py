"""字段字典加值映射 value_map（中文→编码，translate 来源查表用）

背景：费用录入等场景的编码型参数（cost_id、service_project）对用户不友好——
用户只会填「报关费」「报关」这样的中文。字段字典已有 key→中文含义映射，
本迁移给它加一列「值映射」：{"报关": "customs_clearance", ...}。
参数来源 translate（2026-12-18 增补）执行时按此查表把中文换成编码；
保存节点参数时映射内联进 spec（随快照走），执行期不查库。

可空列，向前兼容：旧代码不读写它，存量字典条目 value_map 为空（无映射的
字段照旧只是展示用中文标签）。

Revision ID: e2f3a4b5c6d7
Revises: e1f2a3b4c5d6
Create Date: 2026-12-18
"""
from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = 'e2f3a4b5c6d7'
down_revision = 'e1f2a3b4c5d6'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        'field_dictionaries',
        sa.Column('value_map', sa.JSON(), nullable=True,
                  comment='值映射（中文→编码），如 {"报关":"customs_clearance"}；translate 来源参数执行时按此查表'),
    )


def downgrade() -> None:
    op.drop_column('field_dictionaries', 'value_map')
