"""Set the one monthly limit for AI and voice costs to $50 (owner decision 2026-12-25)."""
import json
import time
import uuid

import sqlalchemy as sa
from alembic import op

revision = '0026_one_monthly_limit'
down_revision = '0025_analyst_automatic'
branch_labels = None
depends_on = None

KEY = 'llm_monthly_budget_usd'


def upgrade():
    # The saved limit wins over the server default, so it is written here. The
    # owner can change it on the admin page at any time.
    conn = op.get_bind()
    settings = sa.table('app_settings', sa.column('key', sa.String), sa.column('value', sa.String))
    before = conn.execute(sa.select(settings.c.value).where(settings.c.key == KEY)).scalar()
    if before is None:
        conn.execute(settings.insert().values(key=KEY, value='50.0'))
    else:
        conn.execute(settings.update().where(settings.c.key == KEY).values(value='50.0'))
    audits = sa.table('generation_audit', sa.column('id', sa.String),
        sa.column('actor_id', sa.String), sa.column('action', sa.String),
        sa.column('target', sa.String), sa.column('reason', sa.String),
        sa.column('before_json', sa.String), sa.column('after_json', sa.String),
        sa.column('created_at', sa.BigInteger))
    conn.execute(audits.insert().values(id=uuid.uuid4().hex,
        actor_id='migration:0026_one_monthly_limit', action='monthly_limit_set', target=KEY,
        reason='Owner decision: one monthly limit of $50 for all AI and voice costs',
        before_json=json.dumps({'value': before}), after_json=json.dumps({'value': '50.0'}),
        created_at=int(time.time())))
    close_old_corrections(conn)


def close_old_corrections(conn):
    """The old code prepared a rewrite for every score change and then refused
    the outdated ones forever. Nothing refuses them now, so they are closed.
    A changed winner prepares its own rewrite from the current scores."""
    candidates = sa.table('generation_candidates', sa.column('key', sa.String), sa.column('event', sa.String),
        sa.column('hold', sa.String), sa.column('eligible_at', sa.BigInteger))
    jobs = sa.table('generation_operations', sa.column('candidate_key', sa.String), sa.column('state', sa.String),
        sa.column('reason', sa.String), sa.column('active_key', sa.String), sa.column('updated_at', sa.BigInteger))
    old = candidates.c.event.like('source-correction:%')
    conn.execute(jobs.update().where(jobs.c.candidate_key.in_(sa.select(candidates.c.key).where(old)),
        jobs.c.state.in_(('queued', 'held', 'needs_attention'))).values(
            state='cancelled', reason='old_correction_closed', active_key=None, updated_at=int(time.time())))
    conn.execute(candidates.update().where(old).values(hold='old_correction_closed', eligible_at=0))


def downgrade():
    # Keep the owner's later edits.
    pass
