"""indexes on hot foreign keys and job polling queries

Revision ID: 4a9c2f7e1b03
Revises: e3b8d1c47a90
Create Date: 2026-12-08 15:00:00.000000
"""

from collections.abc import Sequence

from alembic import op

revision: str = "4a9c2f7e1b03"
down_revision: str | None = "e3b8d1c47a90"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_index(
        op.f("ix_document_doc_type_version_id"), "document", ["doc_type_version_id"], unique=False
    )
    op.create_index(op.f("ix_proposal_block_id"), "proposal", ["block_id"], unique=False)
    op.create_index("ix_job_document_created", "job", ["document_id", "created_at"], unique=False)
    op.create_index("ix_job_status_scope", "job", ["status", "scope"], unique=False)
    op.create_index(op.f("ix_export_document_id"), "export", ["document_id"], unique=False)
    op.create_index(op.f("ix_assessment_document_id"), "assessment", ["document_id"], unique=False)
    op.create_index(
        op.f("ix_check_result_assessment_id"), "check_result", ["assessment_id"], unique=False
    )


def downgrade() -> None:
    op.drop_index(op.f("ix_check_result_assessment_id"), table_name="check_result")
    op.drop_index(op.f("ix_assessment_document_id"), table_name="assessment")
    op.drop_index(op.f("ix_export_document_id"), table_name="export")
    op.drop_index("ix_job_status_scope", table_name="job")
    op.drop_index("ix_job_document_created", table_name="job")
    op.drop_index(op.f("ix_proposal_block_id"), table_name="proposal")
    op.drop_index(op.f("ix_document_doc_type_version_id"), table_name="document")
