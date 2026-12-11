"""Stripe sandbox preflight for the billing-reliability driver (Task 004).

Reports only safe status fields — never secret values:
configured, key class, connectivity, Test Clock API availability,
create/retrieve/advance permission probes (only with ``--probe``), and the
selected API version. Default mode performs read-only calls (account +
test-clock list) and creates nothing.

Usage: ``python -m app.services.billing_reliability.stripe_preflight [--probe]``
"""
from __future__ import annotations

import argparse
import asyncio
import json
import time
import uuid
from typing import Any

from app.services.billing_reliability.stripe_gateway import (
    StripeBillingGateway,
    StripeLiveModeError,
    StripeSdkGateway,
    resolve_stripe_api_version,
    validate_test_secret_key,
)


def _classify_stripe_error(exc: Exception) -> dict[str, Any]:
    """Safe diagnostic dict for a failed probe call (never contains secrets)."""
    diagnostics = getattr(exc, "stripe_diagnostics", None)
    if isinstance(diagnostics, dict):
        return diagnostics
    gateway = object.__new__(StripeSdkGateway)
    return gateway.classify_stripe_error(exc)


async def run_preflight(
    gateway: StripeBillingGateway | None,
    *,
    api_version: str,
    key_class: str | None,
    probe: bool = False,
    probe_timeout_seconds: float = 30.0,
) -> dict[str, Any]:
    report: dict[str, Any] = {
        "test_key_configured": gateway is not None,
        "key_class": key_class,
        "api_version": api_version,
        "connectivity": "skipped_no_key" if gateway is None else "unknown",
        "test_clock_api_available": "unknown",
        "permissions": {"create": "unknown", "retrieve": "unknown", "advance": "unknown"},
    }
    if gateway is None:
        return report

    try:
        await gateway.retrieve_account()
        report["connectivity"] = "ok"
    except Exception as exc:
        report["connectivity"] = "failed"
        report["diagnostics"] = _classify_stripe_error(exc)
        return report

    try:
        await gateway.list_test_clocks()
        report["test_clock_api_available"] = True
    except Exception as exc:
        report["test_clock_api_available"] = False
        report["diagnostics"] = _classify_stripe_error(exc)
        return report

    if not probe:
        return report

    # Explicit probe: create a clock, retrieve it, advance +60s, poll ready.
    try:
        clock = await gateway.create_test_clock(
            name=f"ariv-preflight-probe-{uuid.uuid4()}",
            metadata={"ariv_preflight": "1"},
            idempotency_key=f"ariv-preflight-{uuid.uuid4()}",
        )
        report["permissions"]["create"] = "ok"
    except Exception as exc:
        report["permissions"]["create"] = "denied_or_failed"
        diag = _classify_stripe_error(exc)
        report["diagnostics"] = diag
        return report
    try:
        await gateway.retrieve_test_clock(clock["id"])
        report["permissions"]["retrieve"] = "ok"
    except Exception as exc:
        report["permissions"]["retrieve"] = "denied_or_failed"
        report["diagnostics"] = _classify_stripe_error(exc)
        return report
    try:
        target = int(clock.get("frozen_time") or time.time()) + 60
        await gateway.advance_test_clock(
            clock["id"], frozen_time=target,
            idempotency_key=f"ariv-preflight-advance-{uuid.uuid4()}",
        )
        deadline = time.monotonic() + probe_timeout_seconds
        while time.monotonic() < deadline:
            current = await gateway.retrieve_test_clock(clock["id"])
            if current.get("status") == "ready":
                break
            await asyncio.sleep(0.5)
        report["permissions"]["advance"] = "ok"
    except Exception as exc:
        report["permissions"]["advance"] = "denied_or_failed"
        report["diagnostics"] = _classify_stripe_error(exc)
    return report


def _build_gateway_from_settings() -> tuple[StripeBillingGateway | None, str | None, str]:
    from app.core.config import settings

    api_version = resolve_stripe_api_version(settings.STRIPE_API_VERSION)
    key = settings.STRIPE_SECRET_KEY or ""
    if not key:
        return None, None, api_version
    try:
        key_class = validate_test_secret_key(key)
    except StripeLiveModeError:
        return None, None, api_version
    except Exception:
        return None, None, api_version
    return StripeSdkGateway(key, api_version=api_version), key_class, api_version


async def _amain(probe: bool) -> dict[str, Any]:
    gateway, key_class, api_version = _build_gateway_from_settings()
    return await run_preflight(gateway, api_version=api_version, key_class=key_class, probe=probe)


def main() -> None:
    parser = argparse.ArgumentParser(description="Stripe billing sandbox preflight")
    parser.add_argument(
        "--probe", action="store_true",
        help="Create/retrieve/advance a probe test clock (creates a sandbox resource)",
    )
    args = parser.parse_args()
    report = asyncio.run(_amain(probe=args.probe))
    print(json.dumps(report, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
