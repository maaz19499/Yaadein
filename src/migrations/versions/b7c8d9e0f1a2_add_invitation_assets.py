"""add_invitation_assets

Revision ID: b7c8d9e0f1a2
Revises: a1b2c3d4e5f7
Create Date: 2026-12-27 00:00:00.000000

"""

from typing import Sequence, Union

from alembic import op


# revision identifiers, used by Alembic.
revision: str = "b7c8d9e0f1a2"
down_revision: Union[str, Sequence[str], None] = "a1b2c3d4e5f7"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Photos of an invitation. Rows are removed with their invitation (CASCADE)."""
    op.execute("""
        CREATE TABLE IF NOT EXISTS invitation_assets (
            id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            invitation_id uuid NOT NULL REFERENCES invitations(id) ON DELETE CASCADE,
            kind          text NOT NULL CHECK (kind IN ('portrait', 'gallery')),
            object_key    text NOT NULL,
            width         integer NOT NULL,
            height        integer NOT NULL,
            size_bytes    integer NOT NULL,
            created_at    timestamptz DEFAULT now()
        );
    """)
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_invitation_assets_invitation_id "
        "ON invitation_assets (invitation_id);"
    )
    # Photos are only read and written by the API (service connection). With RLS on
    # and no policy, direct Supabase access from a browser is refused.
    op.execute("ALTER TABLE invitation_assets ENABLE ROW LEVEL SECURITY;")


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS invitation_assets CASCADE;")
