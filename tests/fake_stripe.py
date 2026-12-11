"""In-memory fake Stripe gateway for mocked Task 004 tests.

Simulates sandbox semantics needed by the driver: test clocks with frozen
time + advancing/ready/internal_failure states, customers attached to
clocks, payment methods, subscriptions with monthly periods, initial and
renewal (subscription_cycle) invoices with lines, lookup-key prices.
Failure injection supports definitive errors, ambiguous after-accept
losses, and hard crashes (BaseException) after a request is accepted.
"""
from __future__ import annotations

import copy
from collections import Counter
from datetime import datetime, timezone

from app.services.billing_reliability.stripe_gateway import (
    PINNED_STRIPE_API_VERSION,
    StripeAmbiguousOutcome,
    StripeBillingGateway,
)

BASE_TIME = 1767225600  # 2026-01-01T00:00:00Z


class FakeCrash(BaseException):
    """Simulates abrupt worker death after Stripe accepted a request."""


def add_one_month(epoch: int) -> int:
    dt = datetime.fromtimestamp(epoch, tz=timezone.utc)
    year = dt.year + (1 if dt.month == 12 else 0)
    month = 1 if dt.month == 12 else dt.month + 1
    day = min(dt.day, 28)
    return int(dt.replace(year=year, month=month, day=day).timestamp())


class FakeStripeGateway(StripeBillingGateway):
    def __init__(self):
        self.api_version = PINNED_STRIPE_API_VERSION
        self.livemode = False
        self.clocks: dict[str, dict] = {}
        self.customers: dict[str, dict] = {}
        self.payment_methods: dict[str, dict] = {}
        self.subscriptions: dict[str, dict] = {}
        self.invoices: dict[str, dict] = {}
        self.lines: dict[str, list[dict]] = {}
        self.prices: dict[str, dict] = {}
        self.products: dict[str, dict] = {}
        self.created = Counter()
        self.calls: list[str] = []
        self.idempotency_keys: list[str | None] = []
        self.fail_before: dict[str, Exception] = {}
        self.ambiguous_after_once: set[str] = set()
        self.crash_after_once: set[str] = set()
        self.clock_ready_after_retrieves = 2
        self.clock_never_ready = False
        self.clock_internal_failure = False
        self._seq = Counter()
        self._clock_polls: dict[str, int] = {}
        self._clock_targets: dict[str, int] = {}

    # -- plumbing --------------------------------------------------------------
    def _next_id(self, prefix: str) -> str:
        self._seq[prefix] += 1
        return f"{prefix}_{self._seq[prefix]:04d}"

    def _obj(self, obj: dict) -> dict:
        result = copy.deepcopy(obj)
        result["livemode"] = self.livemode
        return result

    def _before(self, method: str, idempotency_key: str | None = None):
        self.calls.append(method)
        self.idempotency_keys.append(idempotency_key)
        if method in self.fail_before:
            raise self.fail_before[method]

    def _after(self, method: str):
        if method in self.crash_after_once:
            self.crash_after_once.discard(method)
            raise FakeCrash(f"crash after {method} accepted")
        if method in self.ambiguous_after_once:
            self.ambiguous_after_once.discard(method)
            raise StripeAmbiguousOutcome(f"response lost after {method}")

    # -- account -----------------------------------------------------------------
    async def retrieve_account(self):
        self._before("retrieve_account")
        return self._obj({"id": "acct_test_fake", "object": "account",
                          "charges_enabled": True, "payouts_enabled": True})

    # -- test clocks ---------------------------------------------------------------
    async def create_test_clock(self, *, name, metadata=None, idempotency_key=None,
                                frozen_time=None):
        self._before("create_test_clock", idempotency_key)
        clock = {
            "id": self._next_id("clock_test"), "object": "test_clock",
            "name": name, "status": "ready",
            "frozen_time": frozen_time or BASE_TIME,
            "metadata": dict(metadata or {}), "created": BASE_TIME,
        }
        self.clocks[clock["id"]] = clock
        self.created["test_clock"] += 1
        result = self._obj(clock)
        self._after("create_test_clock")
        return result

    async def retrieve_test_clock(self, clock_id):
        self._before("retrieve_test_clock")
        clock = self.clocks[clock_id]
        if clock["status"] == "advancing" and not self.clock_never_ready:
            self._clock_polls[clock_id] = self._clock_polls.get(clock_id, 0) + 1
            if self._clock_polls[clock_id] >= self.clock_ready_after_retrieves:
                self._finalize_advance(clock)
        return self._obj(clock)

    def _finalize_advance(self, clock: dict) -> None:
        target = self._clock_targets.get(clock["id"], clock["frozen_time"])
        clock["status"] = "ready"
        clock["frozen_time"] = target
        for sub in list(self.subscriptions.values()):
            customer = self.customers.get(sub["customer"]) or {}
            if customer.get("test_clock") != clock["id"]:
                continue
            guard = 0
            while sub["current_period_end"] <= target and guard < 3:
                guard += 1
                self._create_invoice(
                    sub, billing_reason="subscription_cycle",
                    period_start=sub["current_period_end"],
                    created=sub["current_period_end"],
                )
                sub["current_period_end"] = add_one_month(sub["current_period_end"])

    async def list_test_clocks(self, *, name=None):
        self._before("list_test_clocks")
        return [self._obj(c) for c in self.clocks.values()
                if name is None or c.get("name") == name]

    async def advance_test_clock(self, clock_id, *, frozen_time, idempotency_key=None):
        self._before("advance_test_clock", idempotency_key)
        clock = self.clocks[clock_id]
        self._clock_targets[clock_id] = frozen_time
        self._clock_polls[clock_id] = 0
        clock["status"] = "internal_failure" if self.clock_internal_failure else "advancing"
        result = self._obj(clock)
        self._after("advance_test_clock")
        return result

    # -- customers & payment methods ---------------------------------------------
    async def create_customer(self, *, test_clock_id, email, metadata=None,
                              idempotency_key=None, default_payment_method_id=None):
        self._before("create_customer", idempotency_key)
        customer = {
            "id": self._next_id("cus_test"), "object": "customer",
            "email": email, "test_clock": test_clock_id,
            "metadata": dict(metadata or {}), "created": BASE_TIME,
            "invoice_settings": {"default_payment_method": default_payment_method_id},
        }
        self.customers[customer["id"]] = customer
        self.created["customer"] += 1
        result = self._obj(customer)
        self._after("create_customer")
        return result

    async def retrieve_customer(self, customer_id):
        self._before("retrieve_customer")
        return self._obj(self.customers[customer_id])

    async def list_customers(self, *, email=None, metadata=None):
        self._before("list_customers")
        result = []
        for customer in self.customers.values():
            if email is not None and customer.get("email") != email:
                continue
            if metadata and not all(
                (customer.get("metadata") or {}).get(k) == v for k, v in metadata.items()
            ):
                continue
            result.append(self._obj(customer))
        return result

    async def create_payment_method(self, *, card_number="4242424242424242",
                                    exp_month=12, exp_year=2034, cvc="123",
                                    metadata=None, idempotency_key=None):
        self._before("create_payment_method", idempotency_key)
        pm = {
            "id": self._next_id("pm_test"), "object": "payment_method",
            "type": "card", "customer": None, "metadata": dict(metadata or {}),
            "card": {"brand": "visa", "last4": card_number[-4:],
                     "exp_month": exp_month, "exp_year": exp_year},
            "created": BASE_TIME,
        }
        self.payment_methods[pm["id"]] = pm
        self.created["payment_method"] += 1
        result = self._obj(pm)
        self._after("create_payment_method")
        return result

    async def retrieve_payment_method(self, payment_method_id):
        self._before("retrieve_payment_method")
        return self._obj(self.payment_methods[payment_method_id])

    async def attach_payment_method(self, payment_method_id, customer_id, *, idempotency_key=None):
        self._before("attach_payment_method", idempotency_key)
        pm = self.payment_methods[payment_method_id]
        pm["customer"] = customer_id
        return self._obj(pm)

    async def set_default_payment_method(self, customer_id, payment_method_id, *, idempotency_key=None):
        self._before("set_default_payment_method", idempotency_key)
        customer = self.customers[customer_id]
        customer.setdefault("invoice_settings", {})["default_payment_method"] = payment_method_id
        return self._obj(customer)

    # -- subscriptions & invoices --------------------------------------------------
    def _create_invoice(self, sub: dict, *, billing_reason: str,
                        period_start: int, created: int) -> dict:
        price = self.prices[sub["items"][0]["price_id"]]
        amount = price["unit_amount"] * sub["items"][0]["quantity"]
        invoice = {
            "id": self._next_id("in_test"), "object": "invoice",
            "customer": sub["customer"], "subscription": sub["id"],
            "currency": price["currency"], "amount_due": amount,
            "amount_paid": amount, "total": amount, "subtotal": amount,
            "status": "paid", "billing_reason": billing_reason,
            "period_start": period_start, "period_end": add_one_month(period_start),
            "created": created, "metadata": {},
        }
        self.invoices[invoice["id"]] = invoice
        self.lines[invoice["id"]] = [{
            "id": self._next_id("il_test"), "object": "line_item",
            "invoice": invoice["id"], "amount": amount, "currency": price["currency"],
            "quantity": sub["items"][0]["quantity"],
            "price": copy.deepcopy(price),
            "period": {"start": period_start, "end": add_one_month(period_start)},
            "description": "Pro Monthly subscription",
            "created": created,
        }]
        self.created["invoice"] += 1
        return invoice

    async def create_subscription(self, *, customer_id, price_id, metadata=None, idempotency_key=None):
        self._before("create_subscription", idempotency_key)
        price = self.prices[price_id]
        customer = self.customers[customer_id]
        clock = self.clocks[customer["test_clock"]]
        frozen = clock["frozen_time"]
        sub = {
            "id": self._next_id("sub_test"), "object": "subscription",
            "customer": customer_id, "status": "active",
            "current_period_start": frozen,
            "current_period_end": add_one_month(frozen),
            "metadata": dict(metadata or {}), "created": frozen,
            "items": {"data": [{"id": "si_test_0001", "quantity": 1, "price_id": price_id,
                                "price": copy.deepcopy(price)}]},
            # normalized below for executor/snapshot code
            "items_data": [{"price_id": price_id, "quantity": 1}],
        }
        # Executor/snapshot code reads items.data[].price; keep a price_id
        # view and also expose items[0] style used by fake invoice creation.
        sub["items"] = [
            {"id": "si_test_0001", "quantity": 1, "price_id": price_id,
             "price": copy.deepcopy(price)}
        ]
        self.subscriptions[sub["id"]] = sub
        self.created["subscription"] += 1
        invoice = self._create_invoice(sub, billing_reason="subscription_create",
                                       period_start=frozen, created=frozen)
        sub["latest_invoice"] = invoice["id"]
        result = self._subscription_view(sub)
        self._after("create_subscription")
        return result

    def _subscription_view(self, sub: dict) -> dict:
        view = copy.deepcopy(sub)
        view.pop("items_data", None)
        view["items"] = {"data": [
            {"id": item["id"], "quantity": item["quantity"],
             "price": copy.deepcopy(item["price"])}
            for item in sub["items"]
        ]}
        return self._obj(view)

    async def retrieve_subscription(self, subscription_id):
        self._before("retrieve_subscription")
        return self._subscription_view(self.subscriptions[subscription_id])

    async def list_subscriptions(self, *, customer_id):
        self._before("list_subscriptions")
        return [self._subscription_view(s) for s in self.subscriptions.values()
                if s["customer"] == customer_id]

    async def retrieve_invoice(self, invoice_id):
        self._before("retrieve_invoice")
        return self._obj(self.invoices[invoice_id])

    async def list_invoices(self, *, customer_id, subscription_id=None):
        self._before("list_invoices")
        return [self._obj(i) for i in self.invoices.values()
                if i["customer"] == customer_id
                and (subscription_id is None or i.get("subscription") == subscription_id)]

    async def list_invoice_lines(self, invoice_id):
        self._before("list_invoice_lines")
        return [self._obj(line) for line in self.lines.get(invoice_id, [])]

    def add_extra_lines(self, invoice_id: str, count: int) -> None:
        """Test helper: append extra lines to simulate multi-line invoices."""
        base = self.lines[invoice_id][0]
        for _ in range(count):
            extra = copy.deepcopy(base)
            extra["id"] = self._next_id("il_test")
            self.lines[invoice_id].append(extra)

    # -- prices/products -------------------------------------------------------------
    async def retrieve_price(self, price_id):
        self._before("retrieve_price")
        return self._obj(self.prices[price_id])

    async def find_price_by_lookup_key(self, lookup_key):
        self._before("find_price_by_lookup_key")
        for price in self.prices.values():
            if price.get("lookup_key") == lookup_key:
                return self._obj(price)
        return None

    async def create_product(self, *, name, metadata=None, idempotency_key=None):
        self._before("create_product", idempotency_key)
        product = {
            "id": self._next_id("prod_test"), "object": "product",
            "name": name, "active": True, "metadata": dict(metadata or {}),
            "created": BASE_TIME,
        }
        self.products[product["id"]] = product
        self.created["product"] += 1
        result = self._obj(product)
        self._after("create_product")
        return result

    async def create_price(self, *, product_id, unit_amount_minor, currency, interval,
                           lookup_key, metadata=None, idempotency_key=None):
        self._before("create_price", idempotency_key)
        price = {
            "id": self._next_id("price_test"), "object": "price",
            "product": product_id, "unit_amount": unit_amount_minor,
            "currency": currency, "lookup_key": lookup_key, "active": True,
            "type": "recurring",
            "recurring": {"interval": interval, "interval_count": 1},
            "metadata": dict(metadata or {}), "created": BASE_TIME,
        }
        self.prices[price["id"]] = price
        self.created["price"] += 1
        result = self._obj(price)
        self._after("create_price")
        return result
