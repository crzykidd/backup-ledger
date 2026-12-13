"""Alert state, known markers and findings

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-13 15:11:13.054173
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

import backup_ledger.server.models

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "alert_states",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("job_id", sa.Integer(), nullable=False),
        sa.Column("kind", sa.String(length=32), nullable=False),
        sa.Column("failing", sa.Boolean(), nullable=False),
        sa.Column("last_sent_at", backup_ledger.server.models.UTCDateTime(), nullable=True),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.ForeignKeyConstraint(
            ["job_id"], ["jobs.id"], name=op.f("fk_alert_states_job_id_jobs"), ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_alert_states")),
        sa.UniqueConstraint("job_id", "kind", name=op.f("uq_alert_states_job_id")),
    )
    op.create_table(
        "job_findings",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("job_id", sa.Integer(), nullable=False),
        sa.Column("kind", sa.String(length=16), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("tier", sa.String(length=32), nullable=True),
        sa.Column("object_key", sa.String(length=1024), nullable=True),
        sa.Column("found_at", backup_ledger.server.models.UTCDateTime(), nullable=True),
        sa.Column("recorded_at", backup_ledger.server.models.UTCDateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["job_id"], ["jobs.id"], name=op.f("fk_job_findings_job_id_jobs"), ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_job_findings")),
    )
    with op.batch_alter_table("job_findings", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_job_findings_job_id"), ["job_id"], unique=False)

    op.create_table(
        "known_markers",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("job_id", sa.Integer(), nullable=False),
        sa.Column("tier", sa.String(length=32), nullable=False),
        sa.Column("object_key", sa.String(length=1024), nullable=False),
        sa.Column("version_id", sa.String(length=255), nullable=False),
        sa.Column("marker_at", backup_ledger.server.models.UTCDateTime(), nullable=True),
        sa.Column("first_seen_at", backup_ledger.server.models.UTCDateTime(), nullable=False),
        sa.Column("acknowledged_at", backup_ledger.server.models.UTCDateTime(), nullable=True),
        sa.Column("acknowledged_by", sa.String(length=64), nullable=True),
        sa.ForeignKeyConstraint(
            ["job_id"], ["jobs.id"], name=op.f("fk_known_markers_job_id_jobs"), ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_known_markers")),
        sa.UniqueConstraint("job_id", "tier", "version_id", name=op.f("uq_known_markers_job_id")),
    )


def downgrade() -> None:
    op.drop_table("known_markers")
    with op.batch_alter_table("job_findings", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_job_findings_job_id"))

    op.drop_table("job_findings")
    op.drop_table("alert_states")
