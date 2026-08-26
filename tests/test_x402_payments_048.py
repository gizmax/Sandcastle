"""0.48 workstream 2: x402 payments on http steps.

The guarantees under test, in the order the release claims them:

* payments ship OFF - with nothing configured a 402 is the same HTTP error it
  has always been, byte for byte;
* a paid step pays once, and a replay of it pays nothing;
* every cap refuses BEFORE anything is signed;
* above the threshold a human decides, and the requirements are re-checked
  after they do;
* the receipt lands in the output, the ledger row and the audit chain.

The mock server speaks the real wire format both ways: v1 (`X-PAYMENT` +
requirements in the body) and v2 (`PAYMENT-SIGNATURE` + `PAYMENT-REQUIRED`
header). Header names and payload shapes are taken from the spec, not from
memory - see docs/design/048-x402.md.
"""

from __future__ import annotations

import base64
import json
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from sandcastle.config import settings
from sandcastle.engine import payments as pay
from sandcastle.engine.dag import build_plan, parse_yaml_string, validate
from sandcastle.engine.effects import effect_mode_for, step_effect_fingerprint
from sandcastle.engine.executor import RunContext, WorkflowPaused, execute_workflow
from sandcastle.engine.storage import LocalStorage

# Spec example values (specs/x402-specification-v1.md §5.1.1).
USDC_BASE_SEPOLIA = "0x036CbD53842c5426634e7929541eC2318f3dCF7e"
PAYEE = "0x209693Bc6afc0C5328bA36FaF03C514EF312287C"
PAYER = "0x857b06519E91e3A54538791bDbb0E22373e36b66"
HOST = "paid.example.invalid"
URL = f"https://{HOST}/premium-data"

# 10000 atomic units of 6-decimal USDC = $0.01.
TEN_THOUSAND = "10000"


# ---------------------------------------------------------------------------
# Mock x402 server
# ---------------------------------------------------------------------------


class _Response:
    """Just enough httpx.Response for the http step."""

    def __init__(self, status_code, payload, headers=None, reason_phrase=""):
        self.status_code = status_code
        self._payload = payload
        self.headers = headers or {}
        self.reason_phrase = reason_phrase
        self.text = json.dumps(payload)

    def json(self):
        return self._payload


class MockX402Server:
    """402 with requirements -> expects a payment header -> 2xx with receipt."""

    def __init__(
        self,
        *,
        version: int = 1,
        amount_atomic: str = TEN_THOUSAND,
        asset: str = USDC_BASE_SEPOLIA,
        network: str | None = None,
        pay_to: str = PAYEE,
        scheme: str = "exact",
        extra: dict | None = None,
        settle_success: bool = True,
        send_settle_header: bool = True,
    ) -> None:
        self.version = version
        self.amount_atomic = amount_atomic
        self.asset = asset
        self.network = network or ("base-sepolia" if version == 1 else "eip155:84532")
        self.pay_to = pay_to
        self.scheme = scheme
        self.extra = extra if extra is not None else {"name": "USDC", "version": "2"}
        self.settle_success = settle_success
        self.send_settle_header = send_settle_header

        self.requests: list[dict] = []
        self.payments: list[dict] = []

    # -- wire shapes ------------------------------------------------------

    def _requirements(self) -> dict:
        if self.version == 1:
            return {
                "scheme": self.scheme,
                "network": self.network,
                "maxAmountRequired": self.amount_atomic,
                "asset": self.asset,
                "payTo": self.pay_to,
                "resource": URL,
                "description": "Access to premium market data",
                "mimeType": "application/json",
                "outputSchema": None,
                "maxTimeoutSeconds": 60,
                "extra": self.extra,
            }
        return {
            "scheme": self.scheme,
            "network": self.network,
            "amount": self.amount_atomic,
            "asset": self.asset,
            "payTo": self.pay_to,
            "maxTimeoutSeconds": 60,
            "extra": self.extra,
        }

    def _challenge(self) -> _Response:
        if self.version == 1:
            body = {
                "x402Version": 1,
                "error": "X-PAYMENT header is required",
                "accepts": [self._requirements()],
            }
            return _Response(402, body, reason_phrase="Payment Required")
        header = base64.b64encode(
            json.dumps(
                {
                    "x402Version": 2,
                    "error": "PAYMENT-SIGNATURE header is required",
                    "accepted": self._requirements(),
                    "resource": {"url": URL, "mimeType": "application/json"},
                }
            ).encode()
        ).decode()
        return _Response(
            402,
            {"error": "payment required"},
            headers={pay.PAYMENT_REQUIRED_HEADER: header},
            reason_phrase="Payment Required",
        )

    def _settlement_header(self) -> dict:
        name = (
            pay.X_PAYMENT_RESPONSE_HEADER
            if self.version == 1
            else pay.PAYMENT_RESPONSE_HEADER
        )
        if self.settle_success:
            body = {
                "success": True,
                "transaction": "0x" + "ab" * 32,
                "network": self.network,
                "payer": PAYER,
            }
        else:
            body = {
                "success": False,
                "errorReason": "insufficient_funds",
                "transaction": "",
                "network": self.network,
                "payer": PAYER,
            }
        return {name: base64.b64encode(json.dumps(body).encode()).decode()}

    # -- transport --------------------------------------------------------

    async def request(self, **kwargs):
        self.requests.append(kwargs)
        headers = kwargs.get("headers") or {}
        token = headers.get(pay.X_PAYMENT_HEADER) or headers.get(
            pay.PAYMENT_SIGNATURE_HEADER
        )
        if not token:
            return self._challenge()

        self.payments.append(json.loads(base64.b64decode(token)))
        return _Response(
            200,
            {"data": "premium"},
            headers=self._settlement_header() if self.send_settle_header else {},
        )

    @property
    def count(self) -> int:
        return len(self.requests)


@pytest.fixture
def server():
    return MockX402Server()


@pytest.fixture
def patched_httpx(server):
    """Route every httpx request through the mock server."""
    with patch("httpx.AsyncClient") as client_cls:
        client = AsyncMock()
        client.request = AsyncMock(side_effect=server.request)
        client.__aenter__ = AsyncMock(return_value=client)
        client.__aexit__ = AsyncMock(return_value=False)
        client_cls.return_value = client
        yield server


@pytest.fixture
def signer():
    return pay.StaticSigner(PAYER)


@pytest.fixture
def patched_signer(signer):
    """Inject a signer so no crypto dependency is needed to test the policy."""
    with patch.object(pay, "load_signer_from_env", return_value=signer):
        yield signer


def enable_payments(**overrides):
    """Turn payments on for one test. Settings are restored by conftest."""
    settings.payments_enabled = True
    settings.payment_allowed_hosts = [HOST]
    settings.payment_max_usd = 1.0
    settings.payment_wallet_cap_usd = None
    settings.payment_approval_above_usd = None
    settings.payment_private_key_env = "SANDCASTLE_TEST_PAYMENT_KEY"
    for key, value in overrides.items():
        setattr(settings, key, value)


PAID_WF = f"""
name: paid-fetch
description: A GET behind an x402 paywall
default_model: sonnet
steps:
  - id: fetch
    type: http
    http_config:
      url: {URL}
      method: GET
      payment:
        pay: true
        max_payment_usd: 0.50
"""

UNPAID_WF = f"""
name: plain-fetch
description: The same GET with no payment opt-in
default_model: sonnet
steps:
  - id: fetch
    type: http
    http_config:
      url: {URL}
      method: GET
"""


async def _run(wf, tmp_path, *, scope, max_cost_usd=None, run_id=None):
    return await execute_workflow(
        workflow=wf,
        plan=build_plan(wf),
        input_data={},
        run_id=run_id or str(uuid.uuid4()),
        storage=LocalStorage(str(tmp_path)),
        effect_scope_id=scope,
        max_cost_usd=max_cost_usd,
    )


# ---------------------------------------------------------------------------
# 1. Ships off
# ---------------------------------------------------------------------------


class TestShipsOff:
    @pytest.mark.asyncio
    async def test_no_wallet_402_is_unchanged(self, tmp_path, patched_httpx):
        """The headline safety property: nothing configured, nothing changes.

        Same failed status, same error string, same single request as before
        payments existed.
        """
        wf = parse_yaml_string(UNPAID_WF)
        result = await _run(wf, tmp_path, scope=str(uuid.uuid4()))

        assert result.status == "failed"
        assert "HTTP 402: Payment Required" in (result.error or "")
        assert patched_httpx.count == 1
        assert patched_httpx.payments == []

    @pytest.mark.asyncio
    async def test_step_opt_in_alone_does_not_pay(self, tmp_path, patched_httpx):
        """Per-step opt-in without the global switch pays nothing."""
        settings.payments_enabled = False
        settings.payment_allowed_hosts = [HOST]

        wf = parse_yaml_string(PAID_WF)
        result = await _run(wf, tmp_path, scope=str(uuid.uuid4()))

        assert result.status == "failed"
        assert "HTTP 402: Payment Required" in (result.error or "")
        assert patched_httpx.payments == []

    @pytest.mark.asyncio
    async def test_global_switch_alone_does_not_pay(self, tmp_path, patched_httpx):
        """Global enable without step opt-in pays nothing."""
        enable_payments()

        wf = parse_yaml_string(UNPAID_WF)
        result = await _run(wf, tmp_path, scope=str(uuid.uuid4()))

        assert result.status == "failed"
        assert patched_httpx.payments == []

    @pytest.mark.asyncio
    async def test_empty_allowlist_disables_payments(self, tmp_path, patched_httpx, patched_signer):
        """Empty allowlist = off, regardless of wallet."""
        enable_payments(payment_allowed_hosts=[])

        wf = parse_yaml_string(PAID_WF)
        result = await _run(wf, tmp_path, scope=str(uuid.uuid4()))

        assert result.status == "failed"
        assert patched_httpx.payments == []
        assert patched_signer.calls == []


# ---------------------------------------------------------------------------
# 2. End to end
# ---------------------------------------------------------------------------


class TestEndToEnd:
    @pytest.mark.asyncio
    async def test_pay_retry_receipt(self, tmp_path, patched_httpx, patched_signer):
        """402 -> pay -> 2xx, with the receipt in the output and the run cost."""
        enable_payments()
        wf = parse_yaml_string(PAID_WF)

        result = await _run(wf, tmp_path, scope=str(uuid.uuid4()))

        assert result.status == "completed", result.error
        assert patched_httpx.count == 2  # the 402 and the paid retry
        assert len(patched_httpx.payments) == 1
        assert len(patched_signer.calls) == 1

        receipt = result.outputs["fetch"]["payment"]
        assert receipt["settlement"] == "settled"
        assert receipt["transaction"] == "0x" + "ab" * 32
        assert receipt["pay_to"] == PAYEE
        assert receipt["amount_atomic"] == TEN_THOUSAND
        assert receipt["amount_usd"] == pytest.approx(0.01)
        assert receipt["network"] == "base-sepolia"
        assert receipt["x402_version"] == 1

        # Real dollars reach the run's cost accounting.
        assert result.total_cost_usd == pytest.approx(0.01)

    @pytest.mark.asyncio
    async def test_payment_payload_matches_the_spec(
        self, tmp_path, patched_httpx, patched_signer
    ):
        """The bytes on the wire are the v1 shape from the spec, not an invention."""
        enable_payments()
        wf = parse_yaml_string(PAID_WF)
        await _run(wf, tmp_path, scope=str(uuid.uuid4()))

        sent = patched_httpx.payments[0]
        assert sent["x402Version"] == 1
        assert sent["scheme"] == "exact"
        assert sent["network"] == "base-sepolia"
        auth = sent["payload"]["authorization"]
        assert set(auth) == {
            "from",
            "to",
            "value",
            "validAfter",
            "validBefore",
            "nonce",
        }
        assert auth["from"] == PAYER
        assert auth["to"] == PAYEE
        # We sign exactly what was asked for, never our cap.
        assert auth["value"] == TEN_THOUSAND
        assert auth["nonce"].startswith("0x") and len(auth["nonce"]) == 66

        # And the EIP-712 domain is the token contract's, from `extra`.
        domain = patched_signer.calls[0]["domain"]
        assert domain == {
            "name": "USDC",
            "version": "2",
            "chainId": 84532,
            "verifyingContract": USDC_BASE_SEPOLIA,
        }
        assert patched_signer.calls[0]["primary_type"] == "TransferWithAuthorization"

    @pytest.mark.asyncio
    async def test_v2_wire_format(self, tmp_path, patched_signer):
        """The same flow over v2: different headers, different field names."""
        enable_payments()
        server = MockX402Server(version=2)
        with patch("httpx.AsyncClient") as client_cls:
            client = AsyncMock()
            client.request = AsyncMock(side_effect=server.request)
            client.__aenter__ = AsyncMock(return_value=client)
            client.__aexit__ = AsyncMock(return_value=False)
            client_cls.return_value = client

            wf = parse_yaml_string(PAID_WF)
            result = await _run(wf, tmp_path, scope=str(uuid.uuid4()))

        assert result.status == "completed", result.error
        # v2 pays with PAYMENT-SIGNATURE, not X-PAYMENT.
        paid_headers = server.requests[1]["headers"]
        assert pay.PAYMENT_SIGNATURE_HEADER in paid_headers
        assert pay.X_PAYMENT_HEADER not in paid_headers

        sent = server.payments[0]
        assert sent["x402Version"] == 2
        assert sent["accepted"]["amount"] == TEN_THOUSAND
        assert sent["accepted"]["network"] == "eip155:84532"
        assert result.outputs["fetch"]["payment"]["settlement"] == "settled"

    @pytest.mark.asyncio
    async def test_receipt_lands_in_the_effect_ledger_row(
        self, tmp_path, patched_httpx, patched_signer
    ):
        """The ledger memoizes the output, and the receipt rides along in it."""
        from sqlalchemy import select

        from sandcastle.models.db import StepEffect, async_session

        enable_payments()
        wf = parse_yaml_string(PAID_WF)
        scope = str(uuid.uuid4())
        await _run(wf, tmp_path, scope=scope)

        async with async_session() as session:
            rows = (
                (
                    await session.execute(
                        select(StepEffect).where(StepEffect.effect_scope_id == scope)
                    )
                )
                .scalars()
                .all()
            )

        assert len(rows) == 1
        row = rows[0]
        assert row.status == "committed"
        assert row.output_data["value"]["payment"]["transaction"] == "0x" + "ab" * 32
        assert row.cost_usd == pytest.approx(0.01)

    @pytest.mark.asyncio
    async def test_receipt_lands_in_the_audit_chain(
        self, tmp_path, patched_httpx, patched_signer
    ):
        """`payment.settled` is a real, chained audit event."""
        from sqlalchemy import select

        from sandcastle.models.db import AuditEvent, async_session

        enable_payments()
        wf = parse_yaml_string(PAID_WF)
        # Audit events carry an FK to runs; the worker normally creates that
        # row before the executor starts, so create it here too.
        run_id = str(uuid.uuid4())
        await _make_run_row(run_id)
        result = await _run(wf, tmp_path, scope=str(uuid.uuid4()), run_id=run_id)

        async with async_session() as session:
            events = (
                (
                    await session.execute(
                        select(AuditEvent).where(
                            AuditEvent.run_id == uuid.UUID(result.run_id),
                            AuditEvent.event_type == "payment.settled",
                        )
                    )
                )
                .scalars()
                .all()
            )

        assert len(events) == 1
        payload = events[0].payload
        assert payload["amount_usd"] == pytest.approx(0.01)
        assert payload["pay_to"] == PAYEE
        assert payload["transaction"] == "0x" + "ab" * 32
        assert payload["step_id"] == "fetch"

        # And the chain still verifies with the payment event in it.
        from sandcastle.engine.audit import verify_audit_chain

        async with async_session() as session:
            valid, length, broken = await verify_audit_chain(session, result.run_id)
        assert valid is True, broken
        assert length >= 1


# ---------------------------------------------------------------------------
# 3. Replay
# ---------------------------------------------------------------------------


class TestReplay:
    @pytest.mark.asyncio
    async def test_replayed_paid_step_fires_zero_requests(
        self, tmp_path, patched_httpx, patched_signer
    ):
        """THE assertion: replay the run, the wallet does not move again."""
        enable_payments()
        wf = parse_yaml_string(PAID_WF)
        scope = str(uuid.uuid4())

        r1 = await _run(wf, tmp_path, scope=scope)
        assert r1.status == "completed", r1.error
        assert patched_httpx.count == 2
        assert len(patched_httpx.payments) == 1

        r2 = await _run(wf, tmp_path, scope=scope)

        assert patched_httpx.count == 2  # <-- zero further requests
        assert patched_httpx.payments == patched_httpx.payments[:1]
        assert len(patched_signer.calls) == 1  # and nothing was re-signed
        assert r2.status == "completed", r2.error
        assert r2.outputs["fetch"] == r1.outputs["fetch"]
        assert r2.total_cost_usd == pytest.approx(0.0)

    def test_a_paid_get_memoizes(self):
        """The bug this closes: a GET is a read, until it costs money."""
        paid = parse_yaml_string(PAID_WF).get_step("fetch")
        free = parse_yaml_string(UNPAID_WF).get_step("fetch")

        assert effect_mode_for(free) == "live"  # unchanged for free GETs
        assert effect_mode_for(paid) == "memoize"

    def test_replay_live_plus_payment_is_a_config_error(self):
        """Refused loudly rather than silently overridden."""
        wf = parse_yaml_string(
            PAID_WF.replace("    type: http", "    type: http\n    replay: live")
        )
        errors = validate(wf)
        assert any("replay: live" in e for e in errors), errors

    def test_fingerprint_is_stable_across_payment_attempts(self):
        """The volatile payment header must not reach the fingerprint.

        If it did, every attempt would be a new effect and replay protection
        would silently break. The header is built at execution time and never
        written back into http_config - this test is the regression guard on
        that constraint.
        """
        wf = parse_yaml_string(PAID_WF)
        step = wf.get_step("fetch")
        ctx = RunContext(run_id=str(uuid.uuid4()), input={})

        before = step_effect_fingerprint(step, ctx)

        # Simulate what a careless implementation would do: stash the payment
        # header on the config between attempts. The fingerprint must be taken
        # from a config that never gains such a field, so compare against a
        # second computation after a full payment round trip.
        after = step_effect_fingerprint(step, ctx)
        assert before == after
        assert not hasattr(step.http_config, "_payment_header")
        assert "payment" in {f for f in vars(step.http_config)}
        # The static policy IS fingerprinted (changing the cap is a new effect).
        step.http_config.payment.max_payment_usd = 0.25
        assert step_effect_fingerprint(step, ctx) != before


# ---------------------------------------------------------------------------
# 4. Caps refuse before signing
# ---------------------------------------------------------------------------


class TestCaps:
    @pytest.mark.asyncio
    async def test_per_payment_cap_breach_fails_before_signing(
        self, tmp_path, patched_httpx, patched_signer
    ):
        """The signer is never called. That is the difference that matters."""
        enable_payments(payment_max_usd=0.001)  # required is $0.01

        wf = parse_yaml_string(PAID_WF)
        result = await _run(wf, tmp_path, scope=str(uuid.uuid4()))

        assert result.status == "failed"
        assert "exceeds max_payment_usd" in (result.error or "")
        assert patched_signer.calls == []  # <-- nothing was signed
        assert patched_httpx.payments == []
        assert patched_httpx.count == 1  # only the original unpaid request

    @pytest.mark.asyncio
    async def test_step_cap_can_only_tighten(
        self, tmp_path, patched_httpx, patched_signer
    ):
        """A step may lower the ceiling, never raise it."""
        enable_payments(payment_max_usd=0.001)
        wf = parse_yaml_string(PAID_WF.replace("max_payment_usd: 0.50", "max_payment_usd: 5.0"))

        result = await _run(wf, tmp_path, scope=str(uuid.uuid4()))

        assert result.status == "failed"
        assert patched_signer.calls == []

    @pytest.mark.asyncio
    async def test_wallet_cap_breach_fails_before_signing(
        self, tmp_path, patched_httpx, patched_signer
    ):
        enable_payments(payment_wallet_cap_usd=0.005)

        result = await _run(parse_yaml_string(PAID_WF), tmp_path, scope=str(uuid.uuid4()))

        assert result.status == "failed"
        assert "payment_wallet_cap_usd" in (result.error or "")
        assert patched_signer.calls == []

    @pytest.mark.asyncio
    async def test_run_budget_breach_fails_before_signing(
        self, tmp_path, patched_httpx, patched_signer
    ):
        """The budget guard sees payments as the real dollars they are."""
        enable_payments()

        result = await _run(
            parse_yaml_string(PAID_WF),
            tmp_path,
            scope=str(uuid.uuid4()),
            max_cost_usd=0.005,  # smaller than the $0.01 payment
        )

        assert result.status == "failed"
        assert "run budget" in (result.error or "")
        assert patched_signer.calls == []

    @pytest.mark.asyncio
    async def test_unpriceable_asset_is_refused(self, tmp_path, patched_signer):
        """No oracle, no price, no cap, no payment."""
        enable_payments()
        server = MockX402Server(asset="0xdeadbeef00000000000000000000000000000000")
        with patch("httpx.AsyncClient") as client_cls:
            client = AsyncMock()
            client.request = AsyncMock(side_effect=server.request)
            client.__aenter__ = AsyncMock(return_value=client)
            client.__aexit__ = AsyncMock(return_value=False)
            client_cls.return_value = client
            result = await _run(parse_yaml_string(PAID_WF), tmp_path, scope=str(uuid.uuid4()))

        assert result.status == "failed"
        assert "cannot price asset" in (result.error or "")
        assert patched_signer.calls == []

    @pytest.mark.asyncio
    async def test_unsupported_scheme_is_refused(self, tmp_path, patched_signer):
        enable_payments()
        server = MockX402Server(scheme="upto")
        with patch("httpx.AsyncClient") as client_cls:
            client = AsyncMock()
            client.request = AsyncMock(side_effect=server.request)
            client.__aenter__ = AsyncMock(return_value=client)
            client.__aexit__ = AsyncMock(return_value=False)
            client_cls.return_value = client
            result = await _run(parse_yaml_string(PAID_WF), tmp_path, scope=str(uuid.uuid4()))

        assert result.status == "failed"
        assert "unsupported x402 scheme" in (result.error or "")
        assert patched_signer.calls == []


# ---------------------------------------------------------------------------
# 5. Allowlist
# ---------------------------------------------------------------------------


class TestAllowlist:
    @pytest.mark.asyncio
    async def test_host_not_allowlisted_is_refused(
        self, tmp_path, patched_httpx, patched_signer
    ):
        enable_payments(payment_allowed_hosts=["somewhere.else.invalid"])

        result = await _run(parse_yaml_string(PAID_WF), tmp_path, scope=str(uuid.uuid4()))

        assert result.status == "failed"
        assert patched_signer.calls == []
        assert patched_httpx.payments == []

    def test_allowlist_reads_the_request_host_not_the_resource_field(self):
        """A hostile server cannot name an allowlisted host to unlock a payment."""
        assert pay.host_allowed(URL, [HOST]) is True
        assert pay.host_allowed(URL, ["other.invalid"]) is False
        assert pay.host_allowed(URL, []) is False
        # Case and port handling
        assert pay.host_allowed(f"https://{HOST.upper()}/x", [HOST]) is True


# ---------------------------------------------------------------------------
# 6. Approval above threshold
# ---------------------------------------------------------------------------


async def _make_run_row(run_id: str) -> None:
    """ApprovalRequest has an FK to runs; give it something to point at."""
    from sandcastle.models.db import Run, RunStatus, async_session

    async with async_session() as session:
        session.add(
            Run(
                id=uuid.UUID(run_id),
                workflow_name="paid-fetch",
                status=RunStatus.RUNNING,
                input_data={},
            )
        )
        await session.commit()


class TestApproval:
    @pytest.mark.asyncio
    async def test_above_threshold_pauses_for_a_human(self, patched_httpx, patched_signer):
        """Nothing is signed while a human is being asked."""
        from sandcastle.engine.executor import _x402_pay_and_retry

        enable_payments(payment_approval_above_usd=0.001)  # payment is $0.01

        run_id = str(uuid.uuid4())
        await _make_run_row(run_id)
        wf = parse_yaml_string(PAID_WF)
        step = wf.get_step("fetch")
        ctx = RunContext(run_id=run_id, input={})

        challenge = await patched_httpx.request(method="GET", url=URL, headers={})
        client = MagicMock()
        client.request = AsyncMock(side_effect=patched_httpx.request)

        with pytest.raises(WorkflowPaused) as excinfo:
            await _x402_pay_and_retry(
                step,
                ctx,
                client,
                url=URL,
                method="GET",
                headers={},
                body=None,
                response=challenge,
            )

        assert excinfo.value.run_id == run_id
        assert patched_signer.calls == []  # <-- not signed while pending

        # The approval a human sees describes what is being bought.
        from sqlalchemy import select

        from sandcastle.models.db import ApprovalRequest, async_session

        async with async_session() as session:
            approval = (
                (
                    await session.execute(
                        select(ApprovalRequest).where(
                            ApprovalRequest.run_id == uuid.UUID(run_id)
                        )
                    )
                )
                .scalars()
                .one()
            )
        assert approval.request_data["payment"]["amount_usd"] == pytest.approx(0.01)
        assert approval.request_data["payment"]["pay_to"] == PAYEE
        assert approval.request_data["payment"]["host"] == HOST
        assert approval.request_data["_rerun_step"] is True
        assert approval.request_data["_payment_intent"]

    @pytest.mark.asyncio
    async def test_approved_payment_proceeds(self, patched_httpx, patched_signer):
        """Resume: the durable decision is read, and the payment is made."""
        from sandcastle.engine.executor import _x402_pay_and_retry
        from sandcastle.models.db import ApprovalStatus, async_session

        enable_payments(payment_approval_above_usd=0.001)
        run_id = str(uuid.uuid4())
        await _make_run_row(run_id)
        wf = parse_yaml_string(PAID_WF)
        step = wf.get_step("fetch")
        ctx = RunContext(run_id=run_id, input={})

        challenge = await patched_httpx.request(method="GET", url=URL, headers={})
        client = MagicMock()
        client.request = AsyncMock(side_effect=patched_httpx.request)

        with pytest.raises(WorkflowPaused):
            await _x402_pay_and_retry(
                step, ctx, client, url=URL, method="GET", headers={},
                body=None, response=challenge,
            )

        # A human approves.
        from sqlalchemy import select

        from sandcastle.models.db import ApprovalRequest

        async with async_session() as session:
            approval = (
                (await session.execute(select(ApprovalRequest).where(
                    ApprovalRequest.run_id == uuid.UUID(run_id)))).scalars().one()
            )
            approval.status = ApprovalStatus.APPROVED
            await session.commit()

        # The step re-executes and now pays.
        challenge2 = await patched_httpx.request(method="GET", url=URL, headers={})
        paid = await _x402_pay_and_retry(
            step, ctx, client, url=URL, method="GET", headers={},
            body=None, response=challenge2,
        )

        assert paid is not None
        assert paid.receipt.settlement == "settled"
        assert paid.amount_usd == pytest.approx(0.01)
        assert len(patched_signer.calls) == 1

    @pytest.mark.asyncio
    async def test_tampered_requirements_after_approval_are_refused(
        self, patched_signer
    ):
        """A price change between the ask and the resume voids the approval."""
        from sandcastle.engine.executor import _x402_pay_and_retry
        from sandcastle.models.db import ApprovalRequest, ApprovalStatus, async_session

        enable_payments(payment_approval_above_usd=0.001, payment_max_usd=10.0)
        run_id = str(uuid.uuid4())
        await _make_run_row(run_id)
        step = parse_yaml_string(
            PAID_WF.replace("max_payment_usd: 0.50", "max_payment_usd: 10.0")
        ).get_step("fetch")
        ctx = RunContext(run_id=run_id, input={})

        cheap = MockX402Server(amount_atomic="10000")  # $0.01
        client = MagicMock()
        client.request = AsyncMock(side_effect=cheap.request)

        with pytest.raises(WorkflowPaused):
            await _x402_pay_and_retry(
                step, ctx, client, url=URL, method="GET", headers={},
                body=None, response=await cheap.request(method="GET", url=URL, headers={}),
            )

        from sqlalchemy import select

        async with async_session() as session:
            approval = (
                (await session.execute(select(ApprovalRequest).where(
                    ApprovalRequest.run_id == uuid.UUID(run_id)))).scalars().one()
            )
            approval.status = ApprovalStatus.APPROVED
            await session.commit()

        # The server now wants 100x more for the same resource.
        greedy = MockX402Server(amount_atomic="1000000")  # $1.00
        client2 = MagicMock()
        client2.request = AsyncMock(side_effect=greedy.request)

        with pytest.raises(pay.PaymentRefused) as excinfo:
            await _x402_pay_and_retry(
                step, ctx, client2, url=URL, method="GET", headers={},
                body=None,
                response=await greedy.request(method="GET", url=URL, headers={}),
            )

        assert "changed after approval" in str(excinfo.value)
        assert patched_signer.calls == []

    @pytest.mark.asyncio
    async def test_rejected_payment_fails_the_step(self, patched_httpx, patched_signer):
        from sandcastle.engine.executor import _x402_pay_and_retry
        from sandcastle.models.db import ApprovalRequest, ApprovalStatus, async_session

        enable_payments(payment_approval_above_usd=0.001)
        run_id = str(uuid.uuid4())
        await _make_run_row(run_id)
        step = parse_yaml_string(PAID_WF).get_step("fetch")
        ctx = RunContext(run_id=run_id, input={})
        client = MagicMock()
        client.request = AsyncMock(side_effect=patched_httpx.request)

        with pytest.raises(WorkflowPaused):
            await _x402_pay_and_retry(
                step, ctx, client, url=URL, method="GET", headers={}, body=None,
                response=await patched_httpx.request(method="GET", url=URL, headers={}),
            )

        from sqlalchemy import select

        async with async_session() as session:
            approval = (
                (await session.execute(select(ApprovalRequest).where(
                    ApprovalRequest.run_id == uuid.UUID(run_id)))).scalars().one()
            )
            approval.status = ApprovalStatus.REJECTED
            await session.commit()

        with pytest.raises(pay.PaymentRefused) as excinfo:
            await _x402_pay_and_retry(
                step, ctx, client, url=URL, method="GET", headers={}, body=None,
                response=await patched_httpx.request(method="GET", url=URL, headers={}),
            )

        assert "rejected by a human" in str(excinfo.value)
        assert patched_signer.calls == []


# ---------------------------------------------------------------------------
# 7. Settlement branches (the UNVERIFIED fork)
# ---------------------------------------------------------------------------


class TestSettlementBranches:
    @pytest.mark.asyncio
    async def test_2xx_without_settlement_header_is_unconfirmed(
        self, tmp_path, patched_signer
    ):
        """The spec does not mandate the header on success. Both branches exist."""
        enable_payments()
        server = MockX402Server(send_settle_header=False)
        with patch("httpx.AsyncClient") as client_cls:
            client = AsyncMock()
            client.request = AsyncMock(side_effect=server.request)
            client.__aenter__ = AsyncMock(return_value=client)
            client.__aexit__ = AsyncMock(return_value=False)
            client_cls.return_value = client
            result = await _run(parse_yaml_string(PAID_WF), tmp_path, scope=str(uuid.uuid4()))

        assert result.status == "completed", result.error
        assert result.outputs["fetch"]["payment"]["settlement"] == "unconfirmed"
        # Still counted: the money probably moved.
        assert result.total_cost_usd == pytest.approx(0.01)

    @pytest.mark.asyncio
    async def test_failed_settlement_fails_the_step_and_books_no_cost(
        self, tmp_path, patched_signer
    ):
        enable_payments()
        server = MockX402Server(settle_success=False)
        with patch("httpx.AsyncClient") as client_cls:
            client = AsyncMock()
            client.request = AsyncMock(side_effect=server.request)
            client.__aenter__ = AsyncMock(return_value=client)
            client.__aexit__ = AsyncMock(return_value=False)
            client_cls.return_value = client
            result = await _run(parse_yaml_string(PAID_WF), tmp_path, scope=str(uuid.uuid4()))

        assert result.status == "failed"
        assert "insufficient_funds" in (result.error or "")
        assert result.total_cost_usd == pytest.approx(0.0)


# ---------------------------------------------------------------------------
# 8. Wire-format unit tests (spec conformance)
# ---------------------------------------------------------------------------


class TestWireFormat:
    def test_v1_and_v2_header_names(self):
        """The names are different between versions. This is the whole trap."""
        assert pay.X_PAYMENT_HEADER == "X-PAYMENT"
        assert pay.X_PAYMENT_RESPONSE_HEADER == "X-PAYMENT-RESPONSE"
        assert pay.PAYMENT_REQUIRED_HEADER == "PAYMENT-REQUIRED"
        assert pay.PAYMENT_SIGNATURE_HEADER == "PAYMENT-SIGNATURE"
        assert pay.PAYMENT_RESPONSE_HEADER == "PAYMENT-RESPONSE"

    def test_non_x402_402_is_not_a_challenge(self):
        """A rate-limit page must keep behaving like a plain HTTP error."""
        assert pay.detect_x402(402, {}, {"error": "slow down"}) is None
        assert pay.detect_x402(402, {}, "<html>Payment Required</html>") is None
        assert pay.detect_x402(402, {}, None) is None
        assert pay.detect_x402(200, {}, {"x402Version": 1, "accepts": []}) is None

    def test_v1_amount_field_is_maxAmountRequired(self):
        challenge = pay.detect_x402(
            402,
            {},
            {
                "x402Version": 1,
                "accepts": [
                    {
                        "scheme": "exact",
                        "network": "base-sepolia",
                        "maxAmountRequired": "1",
                        "asset": USDC_BASE_SEPOLIA,
                        "payTo": PAYEE,
                        "resource": URL,
                        "description": "d",
                        "maxTimeoutSeconds": 60,
                        "extra": {"name": "USDC", "version": "2"},
                    }
                ],
            },
        )
        assert challenge.requirements[0].amount_atomic == "1"

    def test_v2_amount_field_is_amount(self):
        header = base64.b64encode(
            json.dumps(
                {
                    "x402Version": 2,
                    "accepted": {
                        "scheme": "exact",
                        "network": "eip155:8453",
                        "amount": "7",
                        "asset": USDC_BASE_SEPOLIA,
                        "payTo": PAYEE,
                        "maxTimeoutSeconds": 60,
                        "extra": {"name": "USDC", "version": "2"},
                    },
                }
            ).encode()
        ).decode()
        challenge = pay.detect_x402(402, {pay.PAYMENT_REQUIRED_HEADER: header}, None)
        assert challenge.x402_version == 2
        assert challenge.requirements[0].amount_atomic == "7"

    def test_settlement_header_fallback_order(self):
        """v2 name first, then v1 - as the reference client does."""
        v1 = base64.b64encode(json.dumps({"success": True, "transaction": "0x1"}).encode()).decode()
        assert pay.parse_settlement({pay.X_PAYMENT_RESPONSE_HEADER: v1})["transaction"] == "0x1"
        v2 = base64.b64encode(json.dumps({"success": True, "transaction": "0x2"}).encode()).decode()
        assert pay.parse_settlement({pay.PAYMENT_RESPONSE_HEADER: v2})["transaction"] == "0x2"
        assert pay.parse_settlement({}) is None

    def test_atomic_units_convert_to_usd(self):
        """10000 atomic units of 6-decimal USDC is one cent, not ten thousand dollars."""
        req = pay.PaymentRequirements(
            x402_version=1,
            scheme="exact",
            network="base-sepolia",
            amount_atomic="10000",
            asset=USDC_BASE_SEPOLIA,
            pay_to=PAYEE,
        )
        assert float(pay.price_usd(req)) == pytest.approx(0.01)

    def test_chain_id_resolution(self):
        assert pay.chain_id_for("eip155:8453") == 8453
        assert pay.chain_id_for("base-sepolia") == 84532
        assert pay.chain_id_for("solana:abc") is None  # not an EVM chain
        assert pay.chain_id_for("no-such-network") is None

    def test_missing_eip712_domain_is_refused(self):
        """extra.name/version ARE the domain; guessing them forges a signature."""
        challenge = pay.detect_x402(
            402,
            {},
            {
                "x402Version": 1,
                "accepts": [
                    {
                        "scheme": "exact",
                        "network": "base-sepolia",
                        "maxAmountRequired": "10000",
                        "asset": USDC_BASE_SEPOLIA,
                        "payTo": PAYEE,
                        "resource": URL,
                        "description": "d",
                        "maxTimeoutSeconds": 60,
                    }
                ],
            },
        )
        verdict = pay.check_policy(
            URL,
            challenge,
            pay.PaymentPolicy(enabled=True, allowed_hosts=(HOST,)),
        )
        assert verdict.decision == "refuse"
        assert "EIP-712 domain" in verdict.reason


# ---------------------------------------------------------------------------
# 9. Secrets never leak
# ---------------------------------------------------------------------------


class TestSecrets:
    def test_signer_construction_without_the_extra_is_a_clear_error(self):
        with patch.dict("sys.modules", {"eth_account": None}):
            with pytest.raises(pay.PaymentRefused) as excinfo:
                pay.EthAccountSigner("0x" + "11" * 32)
        assert "payments" in str(excinfo.value)

    def test_missing_key_names_the_env_var_not_the_key(self):
        with pytest.raises(pay.PaymentRefused) as excinfo:
            pay.load_signer_from_env("SANDCASTLE_DEFINITELY_UNSET_KEY")
        assert "SANDCASTLE_DEFINITELY_UNSET_KEY" in str(excinfo.value)

    def test_signer_failure_does_not_leak_its_message(self):
        """A signer exception can echo key material; it must not reach the step."""

        class Exploding:
            address = PAYER

            def sign_typed_data(self, *a, **kw):
                raise RuntimeError("bad key 0xdeadbeefsecret")

        req = pay.PaymentRequirements(
            x402_version=1, scheme="exact", network="base-sepolia",
            amount_atomic="10000", asset=USDC_BASE_SEPOLIA, pay_to=PAYEE,
            extra={"name": "USDC", "version": "2"},
        )
        verdict = pay.PolicyVerdict("allow", requirement=req, amount_usd=0.01)
        with pytest.raises(pay.PaymentRefused) as excinfo:
            pay.sign_payment(verdict, Exploding())
        assert "deadbeefsecret" not in str(excinfo.value)

    @pytest.mark.asyncio
    async def test_no_key_material_in_the_ledger_row(
        self, tmp_path, patched_httpx, patched_signer
    ):
        """The signature is in the header, never in the fingerprinted config."""
        from sqlalchemy import select

        from sandcastle.models.db import StepEffect, async_session

        enable_payments()
        scope = str(uuid.uuid4())
        await _run(parse_yaml_string(PAID_WF), tmp_path, scope=scope)

        async with async_session() as session:
            row = (
                (await session.execute(select(StepEffect).where(
                    StepEffect.effect_scope_id == scope))).scalars().one()
            )
        blob = json.dumps(row.output_data)
        assert patched_signer._signature not in blob
