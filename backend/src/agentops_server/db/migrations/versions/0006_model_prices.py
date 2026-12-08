"""Model prices, global reference data, and the spans.price_id foreign key.

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-08
"""

import json
from datetime import date
from decimal import Decimal
from importlib.resources import files

import sqlalchemy as sa
from alembic import op

from agentops_server.core.ids import uuid7

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None

# Shipped seed files never change: a price change comes as a new dated file and migration.
SEED = "model_prices_2026_12.json"


def upgrade() -> None:
    table = op.create_table(
        "model_prices",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("provider", sa.Text(), nullable=False),
        sa.Column("model", sa.Text(), nullable=False),
        sa.Column("input_usd_per_mtok", sa.Numeric(12, 6), nullable=False),
        sa.Column("output_usd_per_mtok", sa.Numeric(12, 6), nullable=False),
        sa.Column("effective_from", sa.Date(), nullable=False),
        sa.Column("source_note", sa.Text(), nullable=False),
        sa.UniqueConstraint(
            "provider", "model", "effective_from", name="model_prices_provider_model_effective"
        ),
        sa.CheckConstraint(
            "provider ~ '^[a-z0-9][a-z0-9._-]{0,63}$'", name="model_prices_provider_valid"
        ),
        sa.CheckConstraint(
            "char_length(model) BETWEEN 1 AND 128", name="model_prices_model_length"
        ),
        sa.CheckConstraint(
            "input_usd_per_mtok >= 0 AND output_usd_per_mtok >= 0",
            name="model_prices_prices_not_negative",
        ),
        sa.CheckConstraint(
            "char_length(source_note) BETWEEN 1 AND 500", name="model_prices_source_note_length"
        ),
    )
    rows = json.loads((files("agentops_server.db") / "seed" / SEED).read_text())
    op.bulk_insert(
        table,
        [
            {
                **row,
                "id": uuid7(),
                "input_usd_per_mtok": Decimal(row["input_usd_per_mtok"]),
                "output_usd_per_mtok": Decimal(row["output_usd_per_mtok"]),
                "effective_from": date.fromisoformat(row["effective_from"]),
            }
            for row in rows
        ],
    )
    op.create_foreign_key(
        "spans_price_fkey", "spans", "model_prices", ["price_id"], ["id"], ondelete="RESTRICT"
    )
    op.execute("GRANT SELECT ON model_prices TO agentops_app")


def downgrade() -> None:
    # Reseeding mints new ids, so links to the dropped rows would block the next upgrade.
    op.execute("UPDATE spans SET price_id = NULL WHERE price_id IS NOT NULL")
    op.drop_constraint("spans_price_fkey", "spans", type_="foreignkey")
    op.drop_table("model_prices")
