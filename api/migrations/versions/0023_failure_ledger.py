"""Remember why work fails, and whether repairing it helped."""
import sqlalchemy as sa
from alembic import op

revision = "0023_failure_ledger"
down_revision = "0022_text_reconciliation"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "generation_failures",
        sa.Column("fingerprint", sa.String(), primary_key=True),
        sa.Column("kind", sa.String(), nullable=False, server_default=""),
        sa.Column("feature", sa.String(), nullable=False, server_default=""),
        sa.Column("code", sa.String(), nullable=False, server_default=""),
        sa.Column("error_class", sa.String(), nullable=False, server_default=""),
        sa.Column("sample", sa.String(), nullable=False, server_default=""),
        sa.Column("count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("repairs_tried", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("repairs_worked", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("last_operation_id", sa.String(), nullable=False, server_default=""),
        sa.Column("first_seen", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("last_seen", sa.BigInteger(), nullable=False, server_default="0"),
    )
    op.add_column("generation_operations", sa.Column(
        "failure_fingerprint", sa.String(), nullable=False, server_default=""))


def downgrade():
    op.drop_column("generation_operations", "failure_fingerprint")
    op.drop_table("generation_failures")
