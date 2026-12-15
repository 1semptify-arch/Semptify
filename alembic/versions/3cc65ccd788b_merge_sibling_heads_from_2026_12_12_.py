"""merge sibling heads from 2026-12-12 merge train

Revision ID: 3cc65ccd788b
Revises: 20261211_function_access_tokens, 20261212_drop_vault_manifest, 20261212_scrub_deep_ocr_payload
Create Date: 2026-12-14 15:24:18.916078

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '3cc65ccd788b'
down_revision: Union[str, Sequence[str], None] = ('20261211_function_access_tokens', '20261212_drop_vault_manifest', '20261212_scrub_deep_ocr_payload')
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    pass


def downgrade() -> None:
    """Downgrade schema."""
    pass
