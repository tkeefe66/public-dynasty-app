"""Error reporting shared by the API and the processes it starts."""
from __future__ import annotations


def init_error_monitoring(settings) -> None:
    # Error monitoring (inert unless TRADE_GRADER_SENTRY_DSN is set). The SDK
    # auto-instruments FastAPI/Starlette, so unhandled errors are captured.
    if settings.sentry_dsn:
        import sentry_sdk
        from app.services.oauth_telemetry import before_send

        sentry_sdk.init(
            dsn=settings.sentry_dsn,
            traces_sample_rate=0.0,
            send_default_pii=False,
            # Frame locals default to ON and would ship whatever a failing
            # frame happened to hold — Settings objects, credentials, tokens.
            # A routine R2 outage must not become a secret disclosure.
            include_local_variables=False,
            before_send=before_send,
        )
