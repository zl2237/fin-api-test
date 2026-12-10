"""执行记录加「方案运行标识」plan_run_id（重构路线图批次 3b）

同一次「执行方案」产生的记录带同一个运行标识：终止一个成员时只连带这一次运行——
同一个方案跑了两遍时，终止其中一遍的成员不该把另一遍也停掉。

可空列 + 索引，向前兼容：旧代码不读它；这一列上线之前的记录为 NULL，按方案整体算（旧行为）。

Revision ID: c9d4e6f8a0b1
Revises: b7c8d9e0f1a2
Create Date: 2026-12-10
"""
from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = 'c9d4e6f8a0b1'
down_revision = 'b7c8d9e0f1a2'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        'execution_records',
        sa.Column('plan_run_id', sa.String(length=32), nullable=True,
                  comment='方案运行标识：同一次「执行方案」产生的记录相同；终止成员时只连带这一次运行'
                          '（NULL=该列上线之前的记录，按方案整体算）'),
    )
    op.create_index('ix_execution_records_plan_run_id', 'execution_records', ['plan_run_id'])


def downgrade() -> None:
    op.drop_index('ix_execution_records_plan_run_id', table_name='execution_records')
    op.drop_column('execution_records', 'plan_run_id')
