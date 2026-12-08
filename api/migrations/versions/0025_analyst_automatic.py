"""Set the Weekly Analyst to automatic in every league (owner decision 2026-12-08)."""
import json
import time
import uuid

import sqlalchemy as sa
from alembic import op

revision = '0025_analyst_automatic'
down_revision = '0024_analyst_one_correction'
branch_labels = None
depends_on = None


def upgrade():
    # The owner asked for the Weekly Analyst with no approvals in every league.
    # A saved setting of manual, disabled or paused at any level (app, league
    # type, one league) would keep that league waiting, so each is changed, and
    # the app-wide setting is written where none was saved. Spending limits,
    # the app-wide pause and every other feature are untouched, and no job is
    # authorized here.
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
        after = json.loads(row['value_json'])
        features = after.get('features')
        saved = features.get('analyst') if isinstance(features, dict) else None
        if not isinstance(saved, dict):
            if row['scope'] != 'app':
                continue  # this level says nothing about the Weekly Analyst
            saved = {}
        before = {'mode': saved.get('mode'), 'paused': saved.get('paused')}
        if saved.get('mode') == 'automatic' and not saved.get('paused'):
            continue
        after.setdefault('features', {}).setdefault('analyst', {}).update(mode='automatic', paused=False)
        revision = row['revision'] + 1
        conn.execute(policies.update().where(policies.c.scope == row['scope']).values(
            revision=revision, value_json=json.dumps(after, sort_keys=True, separators=(',', ':'))))
        conn.execute(audits.insert().values(id=uuid.uuid4().hex,
            actor_id='migration:0025_analyst_automatic', action='analyst_set_automatic',
            target=row['scope'], reason='Owner decision: the Weekly Analyst is automatic in every league',
            before_json=json.dumps({'revision': row['revision'], **before}, sort_keys=True),
            after_json=json.dumps({'revision': revision, 'mode': 'automatic', 'paused': False}, sort_keys=True),
            created_at=int(time.time())))


def downgrade():
    # Keep the owner's later edits.
    pass
