"""Run bounded writers on immutable facts. Invalid output is never published."""
import asyncio
import json
import logging
import re
from dataclasses import dataclass
from datetime import UTC, datetime

from app.services.generation.store import digest
from sleeper_dynasty.llm.managed import ManagedClient

log = logging.getLogger(__name__)

GM_HIGHLIGHT_MAX_WORDS = 24


@dataclass(frozen=True)
class ValidatedOutput:
    payload: dict
    digest: str
    snapshot_digest: str
    stages: int


def validate(feature, result, facts, raw=None):
    if feature == "gm_rating_blurb":
        # The facts builder persists labeled lists; older callers also supply mappings.
        # Read both without rewriting saved facts or changing their generation hashes.
        pillars = (set(facts.pillars) if isinstance(facts.pillars, dict) else
            {item["label"].lower() for item in facts.pillars})
    # TradeStoryWriter's contract is a headline followed by prose/bullets.
    # Its parsed fields still pass all semantic checks below.
    if raw is not None and feature != "trade_story":
        text = "".join(block.get("text", "") for block in raw.get("content", []) if block.get("type") == "text")
        try:
            structured = json.loads(re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip()).strip())
        except (TypeError, ValueError):
            return ["Return valid structured JSON, with every required field"]
        required = {"trade_story": ("verdict",), "gm_rating_blurb": ("blurb",),
                    "franchise_blurb": ("lead", "body")}[feature]
        if not isinstance(structured, dict) or any(not isinstance(structured.get(k), str) for k in required):
            return ["Return an object with text in every required field"]
        if feature == "gm_rating_blurb":
            highlights = structured.get("highlights", {})
            if not isinstance(highlights, dict):
                return ["Highlights must be an object"]
            errors = []
            for label, value in highlights.items():
                if label.lower() not in pillars:
                    errors.append(f"Unsupported pillar {label!r}; use only {', '.join(sorted(pillars))}")
                elif not isinstance(value, str):
                    errors.append(f"{label} highlight must be text")
                elif len(value.split()) > GM_HIGHLIGHT_MAX_WORDS:
                    errors.append(f"{label} highlight has {len(value.split())} words; shorten it to at most {GM_HIGHLIGHT_MAX_WORDS} words, preferably 12")
            if errors:
                return errors
    if feature == "trade_story":
        from sleeper_dynasty.llm.story_validation import find_violations
        prose = "\n".join([result.get("lede", ""), *(result.get("beats") or [])]).strip()
        prose = prose or result.get("body", "")
        errors = find_violations(result.get("verdict", ""), prose, facts)
        if not result.get("verdict") or not prose:
            errors.append("Provide a nonempty verdict and story")
        return errors
    if feature == "franchise_blurb":
        from sleeper_dynasty.llm.franchise_validation import find_violations
        body = result.get("body") or result.get("blurb", "")
        errors = find_violations(body, facts, lead=result.get("lead", ""))
        if not body or not result.get("lead"):
            errors.append("Provide a nonempty lead and body")
        return errors
    errors = []
    if not isinstance(result.get("blurb"), str) or not result["blurb"].strip():
        errors.append("Provide a nonempty GM profile")
    highlights = result.get("pillars", {})
    if not isinstance(highlights, dict):
        return [*errors, "Highlights must be an object"]
    for pillar, text in highlights.items():
        if pillar not in pillars or not isinstance(text, str) or len(text.split()) > GM_HIGHLIGHT_MAX_WORDS:
            errors.append(f"Use only supported pillar highlights of at most {GM_HIGHLIGHT_MAX_WORDS} words")
    return errors


async def generate(job, gateway):
    if job.feature == "analyst":
        from app.services.generation.analyst_review_recovery import generate_recovery
        recovered = await generate_recovery(job, gateway)
        if recovered is not None:
            return recovered
    saved = json.loads(job.payload_json)
    policy = json.loads(job.policy_json)["policy"]["features"][job.feature]
    managed = ManagedClient(gateway, job.id, job.generation, asyncio.get_running_loop(), policy["max_tokens"])
    if saved.get("correction_base") and not saved.get('automatic_recap_correction'):
        managed.correction = ("Revise only the requested issue, preserving other claims and using only the saved facts. "
            "Do not invent facts to satisfy the correction. Requested correction: " + saved["correction_reason"]
            + "\nPrevious content:\n" + json.dumps(saved["previous_content"]))
    kwargs = {"model": policy["model"], "client": managed}
    legacy_repair = False
    grounded_review = True
    grounding_version = None
    repair = saved.get("saved_draft_repair")
    if job.feature == "analyst":
        from sqlalchemy import select

        from app.services.generation.models import ProviderAttempt
        from sleeper_dynasty.llm.recap_writer import REVIEW_GROUNDING_VERSIONS
        # Choose the old contract only when a physical repair request already
        # exists. Gateway still checks every complete request digest on replay.
        async with gateway.maker() as db:
            requests = (await db.scalars(select(ProviderAttempt.request_json).where(
                ProviderAttempt.operation_id == job.id).order_by(ProviderAttempt.stage))).all()
        legacy_repair = any(json.loads(request).get("tool_choice", {}).get("name") == "submit_recap_edits"
                            for request in requests)
        if requests:
            # Select the saved prompt version before replay, including jobs
            # interrupted after drafting. Never relax the gateway digest fence.
            system = json.loads(requests[0]).get("system", [])
            grounding_version = next((version for version in REVIEW_GROUNDING_VERSIONS
                if isinstance(system, list) and any(
                    isinstance(block, dict) and isinstance(block.get("text"), str)
                    and block["text"].startswith(version + "\n") for block in system)), None)
            grounded_review = grounding_version is not None
        if repair:
            grounding_version = repair["grounding_version"]
            grounded_review = grounding_version is not None

    def run():
        if job.feature == "recap_video":
            from sleeper_dynasty.llm.recap_video_writer import RecapVideoWriter
            script = RecapVideoWriter(**kwargs, review_model=policy["review_model"],
                max_calls=job.max_calls, evidence_version=saved.get("script_evidence_version", 1)).write(saved["claims"], saved["published_article"],
                                             recent_premises=saved["recent_premises"])
            return {"script": script, "claims": saved["claims"], "episode_id": saved["episode_id"],
                "article_digest": saved["published_article"]["digest"],
                "source_digest": saved["source_digest"], "recap_facts_digest": saved["recap_facts_digest"],
                "generated_at": datetime.now(UTC).isoformat()}
        if job.feature == "analyst":
            from sleeper_dynasty.llm.recap_packet import ArchivedPacket
            from sleeper_dynasty.llm.recap_writer import RecapWriter
            edition = saved["edition"]
            writer = RecapWriter(**kwargs, review_model=policy["review_model"], legacy_repair=legacy_repair,
                                grounded_review=grounded_review, grounding_version=grounding_version,
                                max_calls=job.max_calls)
            arguments = {"lore": edition.get("lore"),
                "outlook": ArchivedPacket(edition["outlook"]) if edition.get("outlook") else None}
            markdown = (writer.repair_saved(ArchivedPacket(edition["facts"]), repair["draft"],
                repair["findings"], **arguments) if repair
                else writer.write(ArchivedPacket(edition["facts"]), **arguments))
            context = edition["facts"].get("player_context", {})
            return {**edition, "markdown": markdown, "edition_type": "roast",
                "model": policy["model"], "generated_at": datetime.now(UTC).isoformat(),
                "correction_note": saved.get("correction_reason", ""), "sources": context.get("sources", []),
                "context_note": context.get("note")}
        if job.feature == "trade_story":
            from sleeper_dynasty.llm.trade_story_writer import TradeStoryWriter
            from sleeper_dynasty.models.trade_story import TradeStoryFacts
            writer, facts = TradeStoryWriter(**kwargs), TradeStoryFacts(**saved["facts"])
        elif job.feature == "gm_rating_blurb":
            from sleeper_dynasty.llm.gm_rating_blurb_writer import GmRatingBlurbWriter
            from sleeper_dynasty.models.gm_rating_blurb import OwnerRatingFacts
            writer, facts = GmRatingBlurbWriter(**kwargs), OwnerRatingFacts(**saved["facts"])
        elif job.feature == "franchise_blurb":
            from sleeper_dynasty.llm.franchise_outlook_writer import (
                FranchiseOutlookWriter,
            )
            from sleeper_dynasty.models.franchise_outlook import FranchiseFacts
            writer, facts = FranchiseOutlookWriter(**kwargs), FranchiseFacts(**saved["facts"])
        else:
            raise ValueError("Unregistered generation feature")
        for _ in range(min(2, job.max_calls)):
            result = writer.write(facts)
            result.pop("_usage", None)  # Gateway is the authoritative accounting record.
            errors = validate(job.feature, result, facts, managed.last_response)
            if not errors:
                return {**result, "generated_at": datetime.now(UTC).isoformat(),
                    "generation_period": {"season": saved.get("season"), "week": saved.get("week")},
                    "facts_hash": job.request_digest}
            managed.feedback = errors
        if job.feature == "trade_story":
            from sleeper_dynasty.llm.story_validation import only_style
            if only_style(errors):
                # Correction was asked for and not obeyed; the facts are sound.
                log.warning("trade story published with a style lapse operation=%s: %s",
                            job.id, "; ".join(errors))
                return {**result, "generated_at": datetime.now(UTC).isoformat(),
                    "generation_period": {"season": saved.get("season"), "week": saved.get("week")},
                    "facts_hash": job.request_digest}
        raise ValueError("Content validation failed after the bounded correction: " + "; ".join(errors))
    result = await asyncio.to_thread(run)
    return ValidatedOutput(result, digest(result), digest(saved), managed.stage)
