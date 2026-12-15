"""sos admin handled

Emergency SOS alerts IrisClick administrators inside the admin account instead of
by email: one sos_history row per activation with channel "admin". An administrator
presses "I'm handling it", which clears the alert for every admin and tells the person
on their SOS screen. Adds two nullable columns to sos_history:
handled_at (when) and handled_by (which administrator; NULL if that account is deleted).

Revision ID: 0013
Revises: 0012
Create Date: 2026-12-15 12:00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '0013'
down_revision: Union[str, Sequence[str], None] = '0012'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    with op.batch_alter_table('sos_history') as batch:
        batch.add_column(sa.Column('handled_at', sa.DateTime(timezone=True), nullable=True))
        batch.add_column(sa.Column('handled_by', sa.Integer(), nullable=True))
        batch.create_foreign_key('fk_sos_history_handled_by_users', 'users',
                                 ['handled_by'], ['user_id'], ondelete='SET NULL')


def downgrade() -> None:
    """Downgrade schema."""
    with op.batch_alter_table('sos_history') as batch:
        batch.drop_constraint('fk_sos_history_handled_by_users', type_='foreignkey')
        batch.drop_column('handled_by')
        batch.drop_column('handled_at')
