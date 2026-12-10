"""add_payment_add_on_ids

Revision ID: e4f5a6b7c8d9
Revises: d3e4f5a6b7c8
Create Date: 2026-12-08 00:00:00.000000

"""

from typing import Sequence, Union

from alembic import op


# revision identifiers, used by Alembic.
revision: str = "e4f5a6b7c8d9"
down_revision: Union[str, Sequence[str], None] = "d3e4f5a6b7c8"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Store the add-ons purchased with a payment (applied once the payment succeeds)."""
    op.execute("ALTER TABLE payments ADD COLUMN IF NOT EXISTS add_on_ids jsonb;")


def downgrade() -> None:
    op.execute("ALTER TABLE payments DROP COLUMN IF EXISTS add_on_ids;")
