"""用户表加「令牌版本」token_version（重构路线图 R2）

令牌里带着签发时的版本号：改密码、管理员重置密码、改角色时版本加一，此前签发的登录令牌
立刻失效（此前一经签发 7 天内一直有效，没有任何办法提前作废）。

NOT NULL + 服务端默认值 0，向前兼容：发版那一刻旧代码还在跑，它新建用户时不写这一列；
已有的令牌没有版本号，按 0 算，发版后谁都不用重新登录。

Revision ID: d0e1f2a3b4c5
Revises: c9d4e6f8a0b1
Create Date: 2026-12-12
"""
from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = 'd0e1f2a3b4c5'
down_revision = 'c9d4e6f8a0b1'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        'users',
        sa.Column('token_version', sa.Integer(), nullable=False, server_default=sa.text('0'),
                  comment='令牌版本：改密码 / 重置密码 / 改角色时加一，此前签发的令牌全部作废'),
    )


def downgrade() -> None:
    op.drop_column('users', 'token_version')
