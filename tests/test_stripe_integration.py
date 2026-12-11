"""Real Stripe sandbox smoke tests (Task 004). Disabled by default.

Run only when ALL of these hold:
- ``RUN_STRIPE_INTEGRATION=1``
- ``STRIPE_SECRET_KEY`` is a valid sandbox test key (sk_test_/rk_test_)
- ``BILLING_TEST_DATABASE_URL`` points at a disposable PostgreSQL instance

Otherwise every test skips cleanly and no Stripe call is made. Mocked
coverage in test_stripe_executor.py / test_stripe_billing_postgres.py is
not a substitute for this file passing with real credentials.
"""
import os

import pytest
from sqlalchemy import select

from app.core.config import settings
from app.domain.billing_reliability.models import EvidenceObject
from app.services.billing_reliability.billing_worker import BillingReliabilityWorker
from app.services.billing_reliability.demo_merchant import DemoMerchantApp
from app.services.billing_reliability.stripe_executor import StripeTestStepExecutor
from app.services.billing_reliability.stripe_fixtures import ensure_pro_monthly_prices
from app.services.billing_reliability.stripe_gateway import (
    StripeSdkGateway,
    resolve_stripe_api_version,
    validate_test_secret_key,
)
from test_billing_runs_postgres import create_run, fresh_database, load_run, seed

pytestmark = pytest.mark.stripe_integration


def _gateway_or_skip() -> StripeSdkGateway:
    enabled = os.environ.get("RUN_STRIPE_INTEGRATION") == "1"
    key = settings.STRIPE_SECRET_KEY or ""
    if not enabled:
        pytest.skip("stripe_integration disabled (set RUN_STRIPE_INTEGRATION=1)")
    try:
        validate_test_secret_key(key)
    except Exception as exc:
        pytest.fail(f"RUN_STRIPE_INTEGRATION=1 is set, but Stripe secret key configuration is invalid or missing: {exc}")
    return StripeSdkGateway(
        key, api_version=resolve_stripe_api_version(settings.STRIPE_API_VERSION),
    )


async def _run_real_scenario(monkeypatch, *, amount: int, creation_id: str):
    gateway = _gateway_or_skip()
    async with fresh_database(monkeypatch) as maker:
        async with maker() as session:
            tenant_a, _ = await seed(session)
            await session.commit()
            run = await create_run(session, tenant_a, creation_id)

        prices = await ensure_pro_monthly_prices(gateway)
        merchant = DemoMerchantApp(
            gateway, price_mapping={"pro_monthly": prices[amount].price_id})
        executor = StripeTestStepExecutor(
            gateway, merchant_app=merchant,
            poll_interval_seconds=2.0, advance_timeout_seconds=600.0,
        )
        await BillingReliabilityWorker(
            worker_id="stripe-integration", executor=executor,
            lease_seconds=120,
        ).run_until_idle(maker)

        finished = await load_run(maker, run.id)
        async with maker() as session:
            evidence = list((await session.execute(
                select(EvidenceObject).where(
                    EvidenceObject.run_id == run.id,
                    EvidenceObject.source_system == "stripe",
                )
            )).scalars().all())
        return finished, evidence


@pytest.mark.asyncio
async def test_stripe_sandbox_correct_mapping_passes(monkeypatch):
    finished, evidence = await _run_real_scenario(
        monkeypatch, amount=4900, creation_id="stripe-live-pass")
    assert finished.execution_status.value == "COMPLETED"
    assert finished.verdict.value == "PASS"
    assert finished.billing_status.value == "ELIGIBLE"
    invoice_evidence = [e for e in evidence if e.object_type == "invoice"]
    assert invoice_evidence
    assert invoice_evidence[0].snapshot["total"] == 4900
    assert invoice_evidence[0].external_id.startswith("in_")
    assert all(e.api_version for e in evidence)
    assert any(e.object_type == "test_clock" for e in evidence)


@pytest.mark.asyncio
async def test_stripe_sandbox_stale_mapping_is_defect(monkeypatch):
    finished, evidence = await _run_real_scenario(
        monkeypatch, amount=2900, creation_id="stripe-live-stale")
    assert finished.execution_status.value == "COMPLETED"
    assert finished.verdict.value == "DEFECT"
    assert finished.billing_status.value == "ELIGIBLE"
    invoice_evidence = [e for e in evidence if e.object_type == "invoice"]
    assert invoice_evidence
    assert invoice_evidence[0].snapshot["total"] == 2900


def test_integration_config_skips_when_disabled(monkeypatch):
    monkeypatch.delenv("RUN_STRIPE_INTEGRATION", raising=False)
    with pytest.raises(pytest.skip.Exception):
        _gateway_or_skip()


def test_integration_config_fails_when_enabled_without_key(monkeypatch):
    monkeypatch.setenv("RUN_STRIPE_INTEGRATION", "1")
    monkeypatch.setattr(settings, "STRIPE_SECRET_KEY", "")
    with pytest.raises(pytest.failed.Exception):
        _gateway_or_skip()
