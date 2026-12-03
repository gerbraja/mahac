"""Phase 2 consolidated baseline schema patches

Revision ID: 0006_phase2_schema_consolidation
Revises: 0005_create_sponsorship_commissions
Create Date: 2026-12-02 00:00:00.000000
"""
from alembic import op
import sqlalchemy as sa

from backend.database.schema_patches import apply_schema_statements

# revision identifiers, used by Alembic.
revision = '0006_phase2_schema_consolidation'
down_revision = '0005_create_sponsorship_commissions'
branch_labels = None
depends_on = None


def upgrade():
    """Apply consolidated idempotent schema patches on PostgreSQL."""
    bind = op.get_bind()
    if bind.dialect.name == 'postgresql':
        apply_schema_statements(bind)


def downgrade():
    # Schema consolidation contains conditional additive DDL and is intentionally non-destructive.
    pass
