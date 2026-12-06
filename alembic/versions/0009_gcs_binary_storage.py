"""Add GCS storage columns to media_files and compliance_records

Revision ID: 0009_gcs_binary_storage
Revises: 0008_exchange_rate_configs
Create Date: 2026-12-05 22:00:00.000000
"""
from alembic import op
import sqlalchemy as sa

revision = "0009_gcs_binary_storage"
down_revision = "0008_exchange_rate_configs"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    if "media_files" in tables:
        media_cols = {col["name"]: col for col in inspector.get_columns("media_files")}
        if "file_bytes" in media_cols and not media_cols["file_bytes"].get("nullable", True):
            if bind.dialect.name == "sqlite":
                with op.batch_alter_table("media_files") as batch_op:
                    batch_op.alter_column(
                        "file_bytes",
                        existing_type=sa.LargeBinary(),
                        nullable=True,
                    )
            else:
                op.alter_column(
                    "media_files",
                    "file_bytes",
                    existing_type=sa.LargeBinary(),
                    nullable=True,
                )

        if "gcs_bucket" not in media_cols:
            op.add_column("media_files", sa.Column("gcs_bucket", sa.String(length=128), nullable=True))
        if "gcs_object_name" not in media_cols:
            op.add_column("media_files", sa.Column("gcs_object_name", sa.String(length=512), nullable=True))
        if "size_bytes" not in media_cols:
            op.add_column("media_files", sa.Column("size_bytes", sa.Integer(), nullable=True))

    if "compliance_records" in tables:
        kyc_cols = {col["name"] for col in inspector.get_columns("compliance_records")}
        for col_name in (
            "rut_gcs_path",
            "cedula_gcs_path",
            "bank_gcs_path",
            "profile_photo_gcs_path",
        ):
            if col_name not in kyc_cols:
                op.add_column(
                    "compliance_records",
                    sa.Column(col_name, sa.String(length=500), nullable=True),
                )


def downgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    if "compliance_records" in tables:
        kyc_cols = {col["name"] for col in inspector.get_columns("compliance_records")}
        for col_name in (
            "profile_photo_gcs_path",
            "bank_gcs_path",
            "cedula_gcs_path",
            "rut_gcs_path",
        ):
            if col_name in kyc_cols:
                op.drop_column("compliance_records", col_name)

    if "media_files" in tables:
        media_cols = {col["name"] for col in inspector.get_columns("media_files")}
        for col_name in ("size_bytes", "gcs_object_name", "gcs_bucket"):
            if col_name in media_cols:
                op.drop_column("media_files", col_name)
