"""Checks that need no database: the model matches the migration and the plan."""

from pathlib import Path

from alembic.config import Config
from alembic.script import ScriptDirectory

from src.core.invitations import ALLOWED_LANGUAGES
from src.models import Base, Invitation, Payment
from src.models.invitation import INVITATION_STATUSES
from src.models.invitation_asset import ASSET_KINDS

ROOT = Path(__file__).resolve().parents[2]


def test_invitation_table_shape() -> None:
    table = Base.metadata.tables["invitations"]
    assert set(table.c.keys()) == {
        "id",
        "owner_id",
        "template_id",
        "slug",
        "slug_reserved_at",
        "status",
        "content",
        "language",
        "event_date",
        "event_id",
        "show_gallery_pin",
        "published_at",
        "expires_at",
        "created_at",
        "updated_at",
    }
    assert table.c.slug.nullable
    assert not table.c.owner_id.nullable
    owner_fk = next(iter(table.c.owner_id.foreign_keys))
    assert owner_fk.ondelete == "CASCADE"
    event_fk = next(iter(table.c.event_id.foreign_keys))
    assert event_fk.ondelete == "SET NULL"


def test_slug_index_is_unique() -> None:
    table = Invitation.__table__
    by_name = {index.name: index for index in table.indexes}
    assert by_name["uq_invitations_slug"].unique
    assert "idx_invitations_owner_id" in by_name
    assert "idx_invitations_expires_at" in by_name


def test_payment_keeps_its_row_when_the_invitation_is_deleted() -> None:
    fk = next(iter(Payment.__table__.c.invitation_id.foreign_keys))
    assert fk.ondelete == "SET NULL"
    assert Payment.__table__.c.invitation_id.nullable


def test_statuses_match_the_state_machine() -> None:
    assert INVITATION_STATUSES == (
        "draft",
        "pending_payment",
        "published",
        "unpublished",
    )


def test_default_language_is_allowed() -> None:
    assert Invitation.__table__.c.language.default.arg in ALLOWED_LANGUAGES  # type: ignore[union-attr]


def test_migration_chain_has_one_head_after_e4f5a6b7c8d9() -> None:
    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(ROOT / "src" / "migrations"))
    script = ScriptDirectory.from_config(config)
    assert script.get_heads() == ["b7c8d9e0f1a2"]
    invitations = script.get_revision("a1b2c3d4e5f7")
    assert invitations is not None
    assert invitations.down_revision == "e4f5a6b7c8d9"
    assets = script.get_revision("b7c8d9e0f1a2")
    assert assets is not None
    assert assets.down_revision == "a1b2c3d4e5f7"


def test_asset_table_shape() -> None:
    table = Base.metadata.tables["invitation_assets"]
    assert set(table.c.keys()) == {
        "id",
        "invitation_id",
        "kind",
        "object_key",
        "width",
        "height",
        "size_bytes",
        "created_at",
    }
    fk = next(iter(table.c.invitation_id.foreign_keys))
    assert fk.ondelete == "CASCADE"
    assert ASSET_KINDS == ("portrait", "gallery")
