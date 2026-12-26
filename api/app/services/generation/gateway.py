"""Persist admission before HTTP and receipts before parsing; never resend unknown work."""
from __future__ import annotations

import asyncio
import json
import logging

import httpx
from sqlalchemy import func, select

from app.services.generation.accounting import price_usage, pricing, validate_request_shape
from app.services.generation.recap_budget import admit_provider_allocation, settle_attempt
from app.services.generation.commands import require_actor, require_owner
from app.services.generation.models import (
    GenerationOutbox,
    LeagueSeason,
    ProviderAttempt,
    stamp,
)
from app.services.generation.policy import paid_capabilities, supports_feature
from app.services.generation.store import (
    Held,
    audit,
    digest,
    dump,
    lock_control,
    resolve_policy,
)
from app.services.generation.transport import Receipt
from app.services.generation.provider_control import account_alias, active_attempts, require_provider_ready, record_failure

log = logging.getLogger(__name__)
# Key refused, access refused, too many requests.
REFUSED = (401, 403, 429)


class Gateway:
    def __init__(self, maker, transport, *, epoch: str, stop_event=None):
        self.maker = maker
        self.transport = transport
        self.epoch = epoch
        self.stop_event = stop_event

    async def invoke(self, operation_id: str, generation: int, stage: int, request: dict) -> dict:
        request_hash = digest(request)
        from app.services.generation.yahoo_authorization import renew_expired_grant
        await renew_expired_grant(self.maker, operation_id, generation, stage=stage)
        async with self.maker.begin() as db:
            control = await lock_control(db)
            job = await require_owner(db, operation_id, generation)
            previous = await db.scalar(select(ProviderAttempt).where(
                ProviderAttempt.operation_id == job.id, ProviderAttempt.stage == stage))
            if previous and previous.error_code == "provider_unavailable":
                await self._set_aside(db, job, previous)
                previous = None
            if previous:
                if previous.request_digest != request_hash:
                    raise Held("checkpoint_request_changed")
                if previous.state != "received" or previous.usage_state != "known":
                    raise Held(previous.error_code or "provider_outcome_unknown")
                return self._parse_receipt(previous.receipt_json)
            if self.stop_event is not None and self.stop_event.is_set():
                raise Held("worker_draining")
            config = await resolve_policy(db, job.series_id)
            if config["blocked_by"]:
                raise Held(config["blocked_by"][0])
            if not self.epoch or control.epoch != self.epoch or job.epoch != self.epoch:
                raise Held("restore_quarantine")
            await require_provider_ready(db, "anthropic", account_alias("anthropic"), stamp())
            from app.config import get_settings
            if get_settings().generation_emergency_pause:
                raise Held("emergency_pause")
            await require_actor(db, job)
            if job.feature == "recap_video":
                from app.services.recap_video.workflow import require_script_preflight
                await require_script_preflight(db, json.loads(job.payload_json))
                from app.services.recap_video.contracts import require_script_inputs
                await require_script_inputs(db, job.series_id, job.league_id, json.loads(job.payload_json))
            if job.feature == "analyst" and not job.calls:
                from app.services.recap_video.readiness import require_readiness
                await require_readiness(db, job.series_id, json.loads(job.payload_json), league_id=job.league_id)
            season = await db.get(LeagueSeason, job.league_id)
            if not season or not season.verified_at or not paid_capabilities(json.loads(season.capabilities_json)):
                raise Held("capability_unknown")
            if not supports_feature(json.loads(season.capabilities_json), season.provider, job.feature):
                raise Held("feature_unsupported")
            if job.actor_kind == "scheduler" and job.feature == "recap_video":
                from app.services.generation.planner import automatic_eligibility
                reason = await automatic_eligibility(db, season, job.feature, json.loads(job.payload_json), stamp(),
                                                     started=bool(job.calls))
                if reason:
                    raise Held(reason)
            elif job.actor_kind == "scheduler" and not job.calls:
                # Many older pieces can be queued at once. Each one checks
                # again that it is not spending this week's share.
                from app.services.generation.models import LeagueSeries
                from app.services.generation.planner import waiting_reason
                if await waiting_reason(db, await db.get(LeagueSeries, job.series_id), season, job.feature,
                                        json.loads(job.payload_json)) == "monthly_limit_reserved":
                    raise Held("monthly_limit_reserved")
            if job.feature not in config["policy"]["features"]:
                raise Held("feature_unregistered")
            feature = config["policy"]["features"][job.feature]
            saved = json.loads(job.policy_json)["policy"]["features"][job.feature]
            if feature["paused"] or feature["mode"] == "disabled":
                raise Held("feature_paused")
            if job.actor_kind == "scheduler" and feature["mode"] != "automatic":
                raise Held("manual_only")
            if stage != job.calls + 1 or job.calls >= min(job.max_calls, feature["max_calls"]):
                raise Held("attempt_allowance_exhausted")
            allowed_model = saved["review_model"] if job.feature in ("analyst", "recap_video") and stage > 1 else saved["model"]
            current_model = feature["review_model"] if job.feature in ("analyst", "recap_video") and stage > 1 else feature["model"]
            if request.get("model") != allowed_model or allowed_model != current_model:
                raise Held("request_model_changed")
            if (type(request.get("max_tokens")) is not int or request["max_tokens"] < 1
                    or request["max_tokens"] > min(feature["max_tokens"], saved["max_tokens"])
                    or len(dump(request)) > min(feature["max_prompt_chars"], saved["max_prompt_chars"])):
                raise Held("request_limit_exceeded")
            validate_request_shape(request)
            snapshot = pricing(allowed_model)
            if hasattr(self.transport, "check_ready"):
                self.transport.check_ready()
            pending = await active_attempts(db, provider="anthropic", account_key=account_alias("anthropic"))
            if pending >= config["policy"]["max_concurrency"]:
                raise Held("concurrency_busy")
            series_pending = await active_attempts(db, series_id=job.series_id)
            if series_pending:
                raise Held("series_concurrency_busy")
            allocation = await admit_provider_allocation(db, job, stage, request, saved, feature, stamp())
            # Settle from the admitted immutable rates, including later stages.
            snapshot = json.loads(allocation.rate_json)
            attempt = ProviderAttempt(provider="anthropic", account_key=account_alias("anthropic"), operation_id=job.id, stage=stage, generation=generation,
                request_digest=request_hash, request_json=dump(request), model=allowed_model,
                pricing_json=dump(snapshot))
            db.add(attempt)
            job.calls += 1
            await db.flush()
            attempt_id = attempt.id
            from app.services.generation.recap_budget import bind_dispatch_allocation
            await bind_dispatch_allocation(db, allocation, attempt)
        log.info("provider admitted operation=%s attempt=%s stage=%s", operation_id, attempt_id, stage)
        # No cancellation, restart or exception path repeats this submission.
        try:
            receipt = await self.transport.send(request)
        except (Exception, asyncio.CancelledError) as exc:
            unsent = isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout))
            try:
                async with self.maker.begin() as db:
                    await lock_control(db)
                    row = await db.get(ProviderAttempt, attempt_id)
                    if unsent:
                        # No connection was made, so nothing was asked or charged.
                        row.state, row.error_code = "rejected", "provider_unavailable"
                        row.usage_state, row.cost_microusd, row.settled_at = "not_billed", 0, stamp()
                        await record_failure(db, row.provider, row.account_key, 503, stamp())
                    else:
                        row.state = "unknown"
                        row.error_code = "provider_outcome_unknown"
                    await settle_attempt(db, row, {"outcome": "not_sent" if unsent else "unknown", "attempt_id": attempt_id})
            except Exception:
                log.exception("provider attempt remains unresolved after persistence failure attempt=%s", attempt_id)
            if isinstance(exc, asyncio.CancelledError):
                raise
            raise Held("provider_unavailable" if unsent else "provider_outcome_unknown") from None
        try:
            await self.record_receipt(attempt_id, receipt)
        except Held:
            raise
        except Exception as exc:
            log.exception("receipt persistence failed; attempt cannot be resent attempt=%s", attempt_id)
            raise Held("receipt_persistence_failed") from exc
        async with self.maker.begin() as db:
            await lock_control(db)
            await require_owner(db, operation_id, generation)
            row = await db.get(ProviderAttempt, attempt_id)
            if row.error_code:
                raise Held(row.error_code)
            return self._parse_receipt(row.receipt_json)

    @staticmethod
    async def _set_aside(db, job, refused):
        """Free the step of a refused request so the same request can be sent again.

        The refusal cost nothing and stays on record under a negative step.
        """
        from app.services.generation.recap_budget import reopen_allocation
        lowest = await db.scalar(select(func.min(ProviderAttempt.stage)).where(
            ProviderAttempt.operation_id == job.id))
        refused.stage = min(lowest, 0) - 1
        job.calls -= 1
        await reopen_allocation(db, refused.id)
        await db.flush()

    @staticmethod
    def _parse_receipt(raw: str) -> dict:
        try:
            return json.loads(json.loads(raw)["body"])
        except (TypeError, ValueError, KeyError):
            raise Held("response_invalid") from None

    async def record_receipt(self, attempt_id: str, receipt: Receipt, *, reprice: bool = False):
        """A late response settles accounting regardless of worker ownership."""
        # Save raw body first, in a separate durable transaction from decoding.
        async with self.maker.begin() as db:
            await lock_control(db)
            row = await db.get(ProviderAttempt, attempt_id)
            raw = dump({"status": receipt.status, "body": receipt.body, "headers": receipt.headers})
            if row.receipt_json:
                if row.receipt_json != raw:
                    raise Held("receipt_conflict")
            else:
                row.receipt_json = raw
                row.provider_request_id = receipt.headers.get("request-id", "")
                row.status_code = receipt.status
        async with self.maker.begin() as db:
            await lock_control(db)
            row = await db.get(ProviderAttempt, attempt_id)
            if row.settled_at and (not reprice or row.cost_microusd is not None):
                return
            before = {"state": row.state, "error_code": row.error_code, "usage_state": row.usage_state}
            try:
                body = json.loads(receipt.body)
                usage_state, usage, amount = price_usage(body, json.loads(row.pricing_json))
                # An error answer carries no content and no usage, and is not billed.
                refused = body.get("type") == "error" and "usage" not in body and "content" not in body
                if (refused and (receipt.status in REFUSED or receipt.status >= 500)
                        or refused and receipt.status == 400 and isinstance(body.get("error"), dict)
                        and body["error"].get("type") == "invalid_request_error"):
                    usage_state, usage, amount = "not_billed", {}, 0
            except (ValueError, TypeError, AttributeError):
                usage_state, usage, amount = "unknown", {}, None
            if amount is None and receipt.status < 400:
                # The answer is here, only its price is not readable. Charge the
                # most it could have cost and use it, instead of stopping.
                from app.services.generation.accounting import request_ceiling
                try:
                    amount = request_ceiling(json.loads(row.request_json), json.loads(row.pricing_json))
                except (Held, ValueError, TypeError, KeyError):
                    from app.services.generation.recap_budget import UNKNOWN_CHARGE
                    amount = UNKNOWN_CHARGE
                log.warning("provider charge estimated attempt=%s cost_microusd=%s usage_state=%s usage=%s",
                            attempt_id, amount, usage_state, sorted(usage))
                usage_state = "known"
            if row.settled_at and reprice and amount is None:
                # No new financial evidence: do not restart old cooldowns/holds
                # or duplicate settlement events during operator recovery.
                return
            row.state = "received"
            row.usage_state = usage_state
            row.usage_json = dump(usage)
            row.cost_microusd = amount
            row.settled_at = stamp()
            row.error_code = ""
            if receipt.status >= 400:
                row.error_code = "provider_rejected" if receipt.status < 500 else "provider_outcome_unknown"
                row.state = "rejected" if receipt.status < 500 else "unknown"
                if usage_state == "not_billed" and receipt.status != 400:
                    # Refused or overloaded: the same request is sent again later.
                    row.state, row.error_code = "rejected", "provider_unavailable"
                if receipt.status in (401, 403) or receipt.status >= 500:
                    await record_failure(db, row.provider, row.account_key, receipt.status, stamp())
                if receipt.status == 429:
                    try:
                        delay = max(60, min(86400, int(receipt.headers.get("retry-after", "60"))))
                    except ValueError:
                        delay = 60
                    await record_failure(db, row.provider, row.account_key, receipt.status, stamp(), delay=delay)
            audit(db, "provider", "attempt_settled", attempt_id, "Saved receipt settled provider outcome",
                before, {"state": row.state, "error_code": row.error_code,
                    "usage_state": row.usage_state, "cost_microusd": amount})
            if amount is not None and usage_state == "known":
                db.add(GenerationOutbox(key="usage:" + attempt_id, kind="telemetry",
                    payload_json=dump({"attempt_id": attempt_id, "operation_id": row.operation_id,
                        "model": row.model, "usage": usage, "cost_microusd": amount})))
            await settle_attempt(db, row, {"attempt_id": attempt_id, "receipt_digest": digest(row.receipt_json),
                                           "usage_state": usage_state, "status": receipt.status})
            log.info("provider receipt attempt=%s status=%s usage=%s", attempt_id, receipt.status, usage_state)

    async def reconcile_receipts(self):
        """Complete local accounting after a crash between receipt and parsing."""
        async with self.maker() as db:
            rows = list((await db.scalars(select(ProviderAttempt).where(
                ProviderAttempt.receipt_json.is_not(None), ProviderAttempt.settled_at == 0
            ).limit(100))).all())
            saved = [(row.id, json.loads(row.receipt_json)) for row in rows]
        for attempt_id, raw in saved:
            await self.record_receipt(attempt_id, Receipt(raw["status"], raw["body"], raw["headers"]))
