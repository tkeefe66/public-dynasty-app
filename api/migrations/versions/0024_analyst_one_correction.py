"""Give the Weekly Analyst one correction where a saved policy allowed none."""
import json
import time
import uuid

import sqlalchemy as sa
from alembic import op

revision = '0024_analyst_one_correction'
down_revision = '0023_failure_ledger'
branch_labels = None
depends_on = None


def upgrade():
    # Two requests is one draft and one review, so a single wrong figure failed
    # the whole paid job with nothing published. Four allows one correction.
    # Only a saved limit of exactly two is raised; jobs already created keep
    # the limit they were approved with, and no job is authorized here.
    conn = op.get_bind()
    control = sa.table('generation_control', sa.column('id', sa.String))
    conn.execute(sa.select(control.c.id).where(control.c.id == 'global').with_for_update()).all()
    policies = sa.table('generation_policies', sa.column('scope', sa.String),
        sa.column('revision', sa.Integer), sa.column('value_json', sa.String))
    audits = sa.table('generation_audit', sa.column('id', sa.String),
        sa.column('actor_id', sa.String), sa.column('action', sa.String),
        sa.column('target', sa.String), sa.column('reason', sa.String),
        sa.column('before_json', sa.String), sa.column('after_json', sa.String),
        sa.column('created_at', sa.BigInteger))
    for row in conn.execute(sa.select(policies)).mappings().all():
        before = json.loads(row['value_json'])
        analyst = (before.get('features') or {}).get('analyst')
        if not isinstance(analyst, dict) or analyst.get('max_calls') != 2:
            continue
        after = json.loads(row['value_json'])
        after['features']['analyst']['max_calls'] = 4
        revision = row['revision'] + 1
        conn.execute(policies.update().where(policies.c.scope == row['scope']).values(
            revision=revision, value_json=json.dumps(after, sort_keys=True, separators=(',', ':'))))
        conn.execute(audits.insert().values(id=uuid.uuid4().hex,
            actor_id='migration:0024_analyst_one_correction', action='analyst_correction_allowed',
            target=row['scope'], reason='Raise the Weekly Analyst from two requests to four so one correction is possible',
            before_json=json.dumps({'revision': row['revision'], 'max_calls': 2}, sort_keys=True),
            after_json=json.dumps({'revision': revision, 'max_calls': 4}, sort_keys=True),
            created_at=int(time.time())))


def downgrade():
    # Keep the owner's later edits; the older code accepts four.
    pass
