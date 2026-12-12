"""A report can go to several people (#218)

Revision ID: f5d9b3a7c246
Revises: e4c8a2f6b135
Create Date: 2026-12-10 15:00:00.000000

websites.email_reports_recipient held one address. It now holds up to five,
separated by a comma and a space, so the column grows from 255 characters to
1300 (five of the longest address there can be, and the separators). Each
address is mailed on its own: nobody on the list sees the others.

Widening only. The release before this one reads one address where there is
one, and a list where there are several, which it would then fail to mail:
the deploy rolls forward, and nothing is lost.
"""
from alembic import op
import sqlalchemy as sa


revision = 'f5d9b3a7c246'
down_revision = 'e4c8a2f6b135'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.alter_column(
        'websites', 'email_reports_recipient',
        existing_type=sa.String(length=255), type_=sa.String(length=1300), existing_nullable=True,
    )


def downgrade() -> None:
    # The first address of each list is kept: it is the one there was before.
    op.execute(
        "UPDATE websites SET email_reports_recipient = split_part(email_reports_recipient, ',', 1)"
        " WHERE email_reports_recipient LIKE '%,%'"
    )
    op.alter_column(
        'websites', 'email_reports_recipient',
        existing_type=sa.String(length=1300), type_=sa.String(length=255), existing_nullable=True,
    )
