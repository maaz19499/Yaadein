"""add_invitations

Revision ID: a1b2c3d4e5f7
Revises: e4f5a6b7c8d9
Create Date: 2026-12-26 00:00:00.000000

"""

from typing import Sequence, Union

from alembic import op


# revision identifiers, used by Alembic.
revision: str = "a1b2c3d4e5f7"
down_revision: Union[str, Sequence[str], None] = "e4f5a6b7c8d9"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Create invitations, link payments to them, and turn on RLS."""
    op.execute("""
        CREATE TABLE IF NOT EXISTS invitations (
            id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            owner_id         uuid NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            template_id      text NOT NULL,
            slug             text,
            slug_reserved_at timestamptz,
            status           text NOT NULL DEFAULT 'draft'
                CHECK (status IN ('draft', 'pending_payment', 'published', 'unpublished')),
            content          jsonb NOT NULL DEFAULT '{}'::jsonb,
            language         text NOT NULL DEFAULT 'en',
            event_date       date,
            event_id         uuid REFERENCES events(id) ON DELETE SET NULL,
            show_gallery_pin boolean NOT NULL DEFAULT false,
            published_at     timestamptz,
            expires_at       timestamptz,
            created_at       timestamptz DEFAULT now(),
            updated_at       timestamptz DEFAULT now()
        );
    """)
    op.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_invitations_slug ON invitations (slug);"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_invitations_owner_id ON invitations (owner_id);"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_invitations_expires_at ON invitations (expires_at);"
    )

    op.execute("""
        ALTER TABLE payments
        ADD COLUMN IF NOT EXISTS invitation_id uuid
        REFERENCES invitations(id) ON DELETE SET NULL;
    """)
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_payments_invitation_id ON payments (invitation_id);"
    )

    # RLS: owners can manage their own rows through Supabase. The public page is
    # served by the API (service connection), never by direct anonymous table reads.
    # The policies need Supabase's `authenticated` role and `auth.uid()`. A plain local
    # Postgres (docker-compose) has neither, so the policies are created only when both
    # exist. RLS itself is always enabled, which blocks non-owner roles either way.
    op.execute("ALTER TABLE invitations ENABLE ROW LEVEL SECURITY;")
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'authenticated')
               AND EXISTS (
                   SELECT 1 FROM pg_proc p
                   JOIN pg_namespace n ON n.oid = p.pronamespace
                   WHERE n.nspname = 'auth' AND p.proname = 'uid'
               ) THEN
                DROP POLICY IF EXISTS "Owners can view own invitations" ON invitations;
                CREATE POLICY "Owners can view own invitations"
                    ON invitations FOR SELECT TO authenticated
                    USING (auth.uid() = owner_id);

                DROP POLICY IF EXISTS "Owners can create invitations" ON invitations;
                CREATE POLICY "Owners can create invitations"
                    ON invitations FOR INSERT TO authenticated
                    WITH CHECK (auth.uid() = owner_id);

                DROP POLICY IF EXISTS "Owners can update own invitations" ON invitations;
                CREATE POLICY "Owners can update own invitations"
                    ON invitations FOR UPDATE TO authenticated
                    USING (auth.uid() = owner_id);

                DROP POLICY IF EXISTS "Owners can delete own invitations" ON invitations;
                CREATE POLICY "Owners can delete own invitations"
                    ON invitations FOR DELETE TO authenticated
                    USING (auth.uid() = owner_id);
            END IF;
        END
        $$;
    """)


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS idx_payments_invitation_id;")
    op.execute("ALTER TABLE payments DROP COLUMN IF EXISTS invitation_id;")
    op.execute("DROP TABLE IF EXISTS invitations CASCADE;")
