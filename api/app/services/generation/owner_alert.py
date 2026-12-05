"""One email when self-repair has run out of options, never a stream of them.

The sweep already knows what is left for the owner. This sends a single
summary when something NEW lands on that list, at most once per MIN_GAP, and
stays silent while the list only shrinks or stays the same. Anything that
arrives inside the gap is carried in the next email, not dropped.

It authorizes nothing: no request, no allowance, no restart.
"""
import json
import logging
import os
from html import escape

from sqlalchemy import select

from app.config import get_settings
from app.db.models import User
from app.repositories.app_settings import get_setting, set_setting
from app.services.generation.store import digest

log = logging.getLogger(__name__)

KEY = "owner_alert_state"
MIN_GAP = 12 * 3600
ADMIN_URL = "https://dynasty.tomkeefe.ai/admin"
LABELS = {"trade_story": "Trade stories", "gm_rating_blurb": "Franchise Rating blurbs",
          "franchise_blurb": "Franchise blurbs", "analyst": "Weekly Analyst",
          "recap_video": "Recap video", "": "League data imports"}
REASONS = {
    "restore_reapproval_required": "needs your approval again after a database restore",
    "historical_approval_required": "older content waiting for a monthly limit to be set",
    "provider_outcome_unknown": "a request may or may not have been charged",
    "legacy_budget_reached": "the monthly limit is reached",
}


def describe(feature: str, reason: str) -> str:
    label = LABELS.get(feature, feature.replace("_", " ").capitalize())
    return f"{label}: {REASONS.get(reason, 'stopped after every automatic retry')}"


def message(current: dict, new: set, recipient: str, sender: str) -> dict:
    groups: dict = {}
    for key, line in current.items():
        total, fresh = groups.get(line, (0, 0))
        groups[line] = (total + 1, fresh + (key in new))
    rows = [f"{line} ({total}{', ' + str(fresh) + ' new' if fresh else ''})"
            for line, (total, fresh) in sorted(groups.items(), key=lambda g: (-g[1][1], g[0]))]
    count = len(current)
    subject = f"Public Dynasty: {count} thing{'s' if count != 1 else ''} need{'' if count != 1 else 's'} you"
    tail = ["Everything else is being retried automatically.", "",
            "Open admin: " + ADMIN_URL, "", "No new AI calls or spending are authorized by this email."]
    text = "\n".join([subject, "", *rows, "", *tail])
    items = "".join(f'<li style="margin:0 0 8px">{escape(row)}</li>' for row in rows)
    html = (f'<!doctype html><html lang="en"><body style="font-family:Arial,Helvetica,sans-serif;'
            f'color:#202630"><main style="max-width:560px;margin:0 auto;padding:32px 24px">'
            f'<h1 style="font-size:22px;margin:0 0 20px">{escape(subject)}</h1>'
            f'<ul style="font-size:16px;line-height:1.5;padding-left:20px;margin:0 0 20px">{items}</ul>'
            f'<p style="font-size:16px;margin:0 0 20px">Everything else is being retried automatically.</p>'
            f'<p style="margin:0 0 24px"><a href="{ADMIN_URL}">Open admin</a></p>'
            f'<p style="color:#59616d;font-size:13px;margin:0">No new AI calls or spending are '
            f'authorized by this email.</p></main></body></html>')
    return {"from": sender, "to": [recipient], "subject": subject, "text": text, "html": html}


async def _recipient(db) -> str:
    allowed = get_settings().admin_email_list
    rows = (await db.scalars(select(User).where(User.is_admin.is_(True)).order_by(User.created_at))).all()
    return next((u.email for u in rows if u.email.lower() in allowed), "")


async def maybe_send(maker, current: dict, now: int, transport=None) -> bool:
    """``current`` maps a stable key for each thing waiting on the owner to its plain line."""
    async with maker() as db:
        state = json.loads(await get_setting(db, KEY) or "{}")
        recipient = await _recipient(db)
    seen = set(state.get("seen", [])) & set(current)
    new = set(current) - seen
    if not new:
        if len(seen) != len(state.get("seen", [])):
            # Resolved items are forgotten, so the same problem coming back alerts again.
            async with maker.begin() as db:
                await set_setting(db, KEY, json.dumps({**state, "seen": sorted(seen)}))
        return False
    if now - state.get("sent_at", 0) < MIN_GAP:
        return False
    sender = os.getenv("RECAP_MONITOR_FROM_EMAIL", "")
    api_key = os.getenv("RESEND_API_KEY", "")
    if transport is None:
        if not api_key or not sender or "\n" in sender or "\r" in sender or not recipient:
            log.warning("owner alert not sent: email is not configured (items=%s)", len(current))
            return False
        from app.services.recap_monitor.mail import resend

        async def transport(ident, payload):
            return await resend(ident, payload, api_key)
    if not recipient:
        log.warning("owner alert not sent: no admin recipient (items=%s)", len(current))
        return False
    payload = message(current, new, recipient, sender)
    # The same new set always uses the same key, so a crash before the state is
    # saved replays one email at the provider and does not send a second.
    await transport("owner-alert/" + digest(sorted(new))[:40], payload)
    async with maker.begin() as db:
        await set_setting(db, KEY, json.dumps({"seen": sorted(current), "sent_at": now}))
    log.info("owner alert sent items=%s new=%s", len(current), len(new))
    return True
