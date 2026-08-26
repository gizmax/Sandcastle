"""x402 payments for ``type: http`` steps.

An HTTP 402 is normally just an error. When - and only when - an operator has
turned payments on globally, allowlisted the host, and the step author has
opted in, this module turns that 402 into a payment: parse the requirements,
check them against caps, sign an EIP-3009 authorization, and hand the encoded
header back to the http step so it can retry once.

Everything here is pure except the injected signer, so the whole policy layer
is testable without any crypto dependency present.

Protocol facts and their sources are recorded in ``docs/design/048-x402.md``.
The two things worth repeating here, because they are the ones a
from-memory implementation gets wrong:

1. **x402 v1 and v2 use different header names and different field names.**
   v1 carries requirements in the 402 *body* and pays with ``X-PAYMENT``;
   v2 carries them in a ``PAYMENT-REQUIRED`` *header* and pays with
   ``PAYMENT-SIGNATURE``. The amount is ``maxAmountRequired`` in v1 and
   ``amount`` in v2. We detect the version from what the server sent and
   never from configuration.
2. **We are the payer, not the resource server.** The facilitator's
   ``/verify`` and ``/settle`` endpoints are the server's business. We sign,
   we send, we read the receipt back out of the response header. Sandcastle
   needs no chain RPC and no facilitator credentials.

Nothing in this module may mutate ``step.http_config``: the payment header is
volatile (fresh nonce per attempt) and ``step_effect_fingerprint`` hashes the
step config. Keeping the header out of the config is what keeps a paid step
memoizable. See ``docs/design/048-x402.md`` §4.
"""

from __future__ import annotations

import base64
import binascii
import json
import logging
import os
import secrets
import time
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any, Protocol
from urllib.parse import urlparse

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Wire constants (docs/design/048-x402.md §1)
# ---------------------------------------------------------------------------

# v1 - specs/transports-v1/http.md
X_PAYMENT_HEADER = "X-PAYMENT"
X_PAYMENT_RESPONSE_HEADER = "X-PAYMENT-RESPONSE"

# v2 - specs/transports-v2/http.md
PAYMENT_REQUIRED_HEADER = "PAYMENT-REQUIRED"
PAYMENT_SIGNATURE_HEADER = "PAYMENT-SIGNATURE"
PAYMENT_RESPONSE_HEADER = "PAYMENT-RESPONSE"

SUPPORTED_SCHEMES = frozenset({"exact"})
SUPPORTED_ASSET_TRANSFER_METHODS = frozenset({"eip3009", ""})

# EIP-712 type definitions. Field ORDER is load-bearing - it is hashed into the
# type hash. Source: coinbase/x402 python/x402/mechanisms/evm/types.py
AUTHORIZATION_TYPES: dict[str, list[dict[str, str]]] = {
    "TransferWithAuthorization": [
        {"name": "from", "type": "address"},
        {"name": "to", "type": "address"},
        {"name": "value", "type": "uint256"},
        {"name": "validAfter", "type": "uint256"},
        {"name": "validBefore", "type": "uint256"},
        {"name": "nonce", "type": "bytes32"},
    ]
}

# v1 uses free-form network names with no chain-id mapping anywhere in the
# spec. v2 uses CAIP-2 (``eip155:8453``) where the id is mechanical. This table
# closes the v1 gap with well-known EVM chain ids. UNVERIFIED against the x402
# spec: it is standard EVM knowledge, not a protocol fact. A wrong entry
# produces an invalid signature - a rejected payment, not a misdirected one.
_V1_NETWORK_CHAIN_IDS: dict[str, int] = {
    "base": 8453,
    "base-sepolia": 84532,
    "ethereum": 1,
    "ethereum-sepolia": 11155111,
    "sepolia": 11155111,
    "avalanche": 43114,
    "avalanche-fuji": 43113,
    "polygon": 137,
    "polygon-amoy": 80002,
}

# Atomic units -> USD. x402 amounts are in atomic token units (spec v1 §5.1.2),
# so "10000" of 6-decimal USDC is $0.01. There is no price oracle in the spec
# and none in Sandcastle: an asset that is not in this table cannot be priced,
# therefore cannot be capped, therefore is REFUSED. That is deliberate - an
# uncappable payment is not a payment we will make.
#
# Keys are (chain_id, lowercased contract address). UNVERIFIED against the x402
# spec; these are public USDC deployments. An address that is wrong or missing
# means "refused", never "mispriced".
_ASSET_PRICES: dict[tuple[int, str], tuple[str, int, str]] = {
    # (chain_id, asset): (symbol, decimals, usd_per_whole_token)
    (8453, "0x833589fcd6edb6e08f4c7c32d4f71b54bda02913"): ("USDC", 6, "1.00"),
    (84532, "0x036cbd53842c5426634e7929541ec2318f3dcf7e"): ("USDC", 6, "1.00"),
    (1, "0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48"): ("USDC", 6, "1.00"),
    (43114, "0xb97ef9ef8734c71904d8002f8b6bc66dd9c48a6e"): ("USDC", 6, "1.00"),
    (43113, "0x5425890298aed601595a70ab815c96711a31bc65"): ("USDC", 6, "1.00"),
}


class PaymentRefused(Exception):
    """Policy said no. Carries a reason safe to put in a step error.

    Never constructed from an exception raised by the signer: signer failures
    are logged and replaced, so key-derived text cannot reach a step error.
    """


# ---------------------------------------------------------------------------
# Wire shapes
# ---------------------------------------------------------------------------


@dataclass
class PaymentRequirements:
    """One payment option, normalised across v1 and v2.

    ``amount_atomic`` is ``maxAmountRequired`` (v1) or ``amount`` (v2). The
    original dict is kept because v2 echoes it back verbatim in the payload's
    ``accepted`` field, and re-serialising our normalised view would change it.
    """

    x402_version: int
    scheme: str
    network: str
    amount_atomic: str
    asset: str
    pay_to: str
    resource: str = ""
    description: str = ""
    max_timeout_seconds: int = 60
    extra: dict = field(default_factory=dict)
    raw: dict = field(default_factory=dict)

    @property
    def asset_transfer_method(self) -> str:
        return str(self.extra.get("assetTransferMethod", "") or "").lower()

    @property
    def token_name(self) -> str:
        return str(self.extra.get("name", "") or "")

    @property
    def token_version(self) -> str:
        return str(self.extra.get("version", "") or "")


@dataclass
class X402Challenge:
    """A 402 that really is an x402 challenge."""

    x402_version: int
    requirements: list[PaymentRequirements]
    error: str = ""
    resource_hint: dict = field(default_factory=dict)


@dataclass
class PaymentReceipt:
    """Evidence that money moved (or did not).

    ``settlement`` is ``settled`` when the server returned a success
    settlement header, ``unconfirmed`` when it returned 2xx with no header at
    all, and ``failed`` when the header said so.
    """

    settlement: str
    scheme: str
    network: str
    asset: str
    pay_to: str
    amount_atomic: str
    amount_usd: float
    x402_version: int
    transaction: str = ""
    payer: str = ""
    resource: str = ""
    error_reason: str = ""

    def to_dict(self) -> dict:
        return {
            "settlement": self.settlement,
            "scheme": self.scheme,
            "network": self.network,
            "asset": self.asset,
            "pay_to": self.pay_to,
            "amount_atomic": self.amount_atomic,
            "amount_usd": self.amount_usd,
            "x402_version": self.x402_version,
            "transaction": self.transaction,
            "payer": self.payer,
            "resource": self.resource,
            "error_reason": self.error_reason,
        }


# ---------------------------------------------------------------------------
# Detection and parsing
# ---------------------------------------------------------------------------


def _b64_json(value: str) -> Any:
    """Decode a base64 header value into JSON, or raise ValueError."""
    try:
        raw = base64.b64decode(value, validate=False)
    except (binascii.Error, ValueError) as exc:  # pragma: no cover - defensive
        raise ValueError("not base64") from exc
    return json.loads(raw.decode("utf-8"))


def _b64_encode_json(payload: dict) -> str:
    blob = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    return base64.b64encode(blob).decode("ascii")


def _get_header(headers: Any, name: str) -> str | None:
    """Case-insensitive header lookup that tolerates plain dicts."""
    if headers is None:
        return None
    try:
        value = headers.get(name)
    except AttributeError:  # pragma: no cover - defensive
        return None
    if value:
        return str(value)
    lowered = name.lower()
    try:
        items = headers.items()
    except AttributeError:  # pragma: no cover - defensive
        return None
    for key, item in items:
        if str(key).lower() == lowered and item:
            return str(item)
    return None


def _requirements_from_v1(entry: dict) -> PaymentRequirements:
    return PaymentRequirements(
        x402_version=1,
        scheme=str(entry.get("scheme", "") or ""),
        network=str(entry.get("network", "") or ""),
        amount_atomic=str(entry.get("maxAmountRequired", "") or ""),
        asset=str(entry.get("asset", "") or ""),
        pay_to=str(entry.get("payTo", "") or ""),
        resource=str(entry.get("resource", "") or ""),
        description=str(entry.get("description", "") or ""),
        max_timeout_seconds=int(entry.get("maxTimeoutSeconds", 60) or 60),
        extra=entry.get("extra") if isinstance(entry.get("extra"), dict) else {},
        raw=dict(entry),
    )


def _requirements_from_v2(entry: dict) -> PaymentRequirements:
    return PaymentRequirements(
        x402_version=2,
        scheme=str(entry.get("scheme", "") or ""),
        network=str(entry.get("network", "") or ""),
        amount_atomic=str(entry.get("amount", "") or ""),
        asset=str(entry.get("asset", "") or ""),
        pay_to=str(entry.get("payTo", "") or ""),
        resource=str(entry.get("resource", "") or ""),
        description=str(entry.get("description", "") or ""),
        max_timeout_seconds=int(entry.get("maxTimeoutSeconds", 60) or 60),
        extra=entry.get("extra") if isinstance(entry.get("extra"), dict) else {},
        raw=dict(entry),
    )


def detect_x402(status_code: int, headers: Any, body: Any) -> X402Challenge | None:
    """Return the challenge if this 402 is an x402 one, else ``None``.

    Mirrors the reference client's dispatch: ``PAYMENT-REQUIRED`` header wins
    (v2), else a body whose ``x402Version`` is 1 (v1), else not x402. That last
    branch is what keeps a plain 402 - a rate-limit page, an HTML error -
    behaving exactly as it does today.
    """
    if status_code != 402:
        return None

    header = _get_header(headers, PAYMENT_REQUIRED_HEADER)
    if header:
        try:
            data = _b64_json(header)
        except (ValueError, UnicodeDecodeError, json.JSONDecodeError):
            logger.warning("x402: PAYMENT-REQUIRED header is not base64 JSON; ignoring")
            return None
        if not isinstance(data, dict):
            return None
        accepted = data.get("accepted")
        entries: list[dict] = []
        if isinstance(accepted, dict):
            entries = [accepted]
        elif isinstance(accepted, list):
            entries = [e for e in accepted if isinstance(e, dict)]
        elif isinstance(data.get("accepts"), list):
            # Tolerated: a v2 header carrying a v1-style list.
            entries = [e for e in data["accepts"] if isinstance(e, dict)]
        if not entries:
            return None
        resource = data.get("resource") if isinstance(data.get("resource"), dict) else {}
        return X402Challenge(
            x402_version=int(data.get("x402Version", 2) or 2),
            requirements=[_requirements_from_v2(e) for e in entries],
            error=str(data.get("error", "") or ""),
            resource_hint=resource,
        )

    data = _coerce_body(body)
    if not isinstance(data, dict):
        return None
    if int(data.get("x402Version", 0) or 0) != 1:
        return None
    accepts = data.get("accepts")
    if not isinstance(accepts, list):
        return None
    entries = [e for e in accepts if isinstance(e, dict)]
    if not entries:
        return None
    return X402Challenge(
        x402_version=1,
        requirements=[_requirements_from_v1(e) for e in entries],
        error=str(data.get("error", "") or ""),
    )


def _coerce_body(body: Any) -> Any:
    if isinstance(body, dict):
        return body
    if isinstance(body, bytes):
        try:
            return json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return None
    if isinstance(body, str):
        try:
            return json.loads(body)
        except json.JSONDecodeError:
            return None
    return None


def parse_settlement(headers: Any) -> dict | None:
    """Decode the settlement response header, trying v2's name then v1's."""
    for name in (PAYMENT_RESPONSE_HEADER, X_PAYMENT_RESPONSE_HEADER):
        raw = _get_header(headers, name)
        if not raw:
            continue
        try:
            data = _b64_json(raw)
        except (ValueError, UnicodeDecodeError, json.JSONDecodeError):
            logger.warning("x402: %s is not base64 JSON", name)
            return None
        if isinstance(data, dict):
            return data
    return None


# ---------------------------------------------------------------------------
# Pricing
# ---------------------------------------------------------------------------


def chain_id_for(network: str) -> int | None:
    """Chain id for an x402 network identifier, or ``None`` if unknown.

    v2 networks are CAIP-2 (``eip155:8453``) and mechanical. v1 networks are
    free-form names resolved through an explicit table; an unknown name is
    ``None``, which means refused rather than guessed.
    """
    net = (network or "").strip().lower()
    if not net:
        return None
    if net.startswith("eip155:"):
        try:
            return int(net.split(":", 1)[1])
        except ValueError:
            return None
    if ":" in net:
        # A CAIP-2 namespace we do not support (solana:, sui:, ...).
        return None
    return _V1_NETWORK_CHAIN_IDS.get(net)


def price_usd(req: PaymentRequirements, prices: dict | None = None) -> Decimal | None:
    """Convert atomic token units to USD, or ``None`` if unpriceable."""
    chain_id = chain_id_for(req.network)
    if chain_id is None:
        return None
    table = prices if prices is not None else _ASSET_PRICES
    entry = table.get((chain_id, (req.asset or "").strip().lower()))
    if not entry:
        return None
    _symbol, decimals, usd_per_token = entry
    try:
        atomic = Decimal(str(req.amount_atomic).strip())
    except (InvalidOperation, ValueError):
        return None
    if atomic < 0:
        return None
    return (atomic / (Decimal(10) ** decimals)) * Decimal(usd_per_token)


# ---------------------------------------------------------------------------
# Signing
# ---------------------------------------------------------------------------


class PaymentSigner(Protocol):
    """Signs EIP-712 typed data. Injectable so policy stays testable."""

    @property
    def address(self) -> str:  # pragma: no cover - protocol
        ...

    def sign_typed_data(
        self,
        domain: dict,
        types: dict[str, list[dict[str, str]]],
        primary_type: str,
        message: dict,
    ) -> str:  # pragma: no cover - protocol
        ...


class StaticSigner:
    """A signer that returns a fixed signature. Tests only.

    Records every call so a test can assert the signer was *never* reached
    when policy refused - which is the difference between "we refused" and
    "we signed and then refused".
    """

    def __init__(self, address: str, signature: str = "0x" + "11" * 65) -> None:
        self._address = address
        self._signature = signature
        self.calls: list[dict] = []

    @property
    def address(self) -> str:
        return self._address

    def sign_typed_data(self, domain, types, primary_type, message) -> str:
        self.calls.append(
            {
                "domain": domain,
                "types": types,
                "primary_type": primary_type,
                "message": message,
            }
        )
        return self._signature


class EthAccountSigner:
    """Real EVM signer. Needs the optional ``payments`` extra.

    The private key is read from the environment at construction, kept in a
    local, and never stored on the instance in any form that gets logged or
    serialised. ``__repr__`` is overridden so a stray log line cannot print it.
    """

    def __init__(self, private_key: str) -> None:
        try:
            from eth_account import Account  # type: ignore[import-not-found]
        except ImportError as exc:
            raise PaymentRefused(
                "x402 payment needs the optional 'payments' extra "
                "(pip install 'sandcastle-ai[payments]')"
            ) from exc
        try:
            self._account = Account.from_key(private_key)
        except Exception as exc:
            # Deliberately does not include str(exc): eth-account error text
            # can echo the malformed key back.
            raise PaymentRefused("x402 payment wallet key is not a valid private key") from exc

    def __repr__(self) -> str:  # pragma: no cover - defensive
        return f"<EthAccountSigner {self.address}>"

    @property
    def address(self) -> str:
        return str(self._account.address)

    def sign_typed_data(self, domain, types, primary_type, message) -> str:
        from eth_account.messages import encode_typed_data  # type: ignore[import-not-found]

        full_types = {
            "EIP712Domain": [
                {"name": "name", "type": "string"},
                {"name": "version", "type": "string"},
                {"name": "chainId", "type": "uint256"},
                {"name": "verifyingContract", "type": "address"},
            ],
            **types,
        }
        signable = encode_typed_data(
            full_message={
                "types": full_types,
                "primaryType": primary_type,
                "domain": domain,
                "message": message,
            }
        )
        signed = self._account.sign_message(signable)
        return signed.signature.hex() if hasattr(signed.signature, "hex") else str(signed.signature)


def load_signer_from_env(env_var: str) -> PaymentSigner:
    """Build a signer from a private key in the environment.

    Keys never come from YAML. The env var *name* may be configured; the value
    is read here and nowhere else.
    """
    key = os.environ.get(env_var, "")
    if not key:
        raise PaymentRefused(f"x402 payment wallet not configured ({env_var} is not set)")
    return EthAccountSigner(key)


# ---------------------------------------------------------------------------
# Payload construction
# ---------------------------------------------------------------------------


def build_authorization(
    req: PaymentRequirements,
    from_address: str,
    *,
    now: int | None = None,
    nonce: str | None = None,
) -> dict:
    """The six EIP-3009 fields.

    ``value`` is exactly the required amount - never our cap. ``nonce`` is
    32 random bytes; it is single-use and enforced on-chain by the token
    contract, which is what stops a signed authorization being replayed.
    """
    issued = int(time.time()) if now is None else int(now)
    window = max(int(req.max_timeout_seconds or 60), 1)
    return {
        "from": from_address,
        "to": req.pay_to,
        "value": str(req.amount_atomic),
        # validAfter is backdated by a minute: a resource server whose clock is
        # slightly behind ours would otherwise see a not-yet-valid authorization.
        "validAfter": str(issued - 60),
        "validBefore": str(issued + window),
        "nonce": nonce or ("0x" + secrets.token_hex(32)),
    }


def _typed_data_for(req: PaymentRequirements, authorization: dict, chain_id: int) -> tuple[dict, dict]:
    """EIP-712 (domain, message) for a TransferWithAuthorization.

    Domain is ``{name, version, chainId, verifyingContract}`` where name and
    version come from ``extra`` - they are the token contract's EIP-712 domain
    values, which is why the requirements carry them.
    """
    domain = {
        "name": req.token_name,
        "version": req.token_version,
        "chainId": chain_id,
        "verifyingContract": req.asset,
    }
    message = {
        "from": authorization["from"],
        "to": authorization["to"],
        "value": int(authorization["value"]),
        "validAfter": int(authorization["validAfter"]),
        "validBefore": int(authorization["validBefore"]),
        "nonce": bytes.fromhex(authorization["nonce"].removeprefix("0x")),
    }
    return domain, message


def build_payment_payload(
    req: PaymentRequirements,
    signature: str,
    authorization: dict,
    *,
    resource_hint: dict | None = None,
) -> dict:
    """The JSON that gets base64'd into the payment header.

    v1 is flat (``scheme``/``network`` at the top level); v2 nests the accepted
    requirements object and echoes it back verbatim.
    """
    if req.x402_version == 1:
        return {
            "x402Version": 1,
            "scheme": req.scheme,
            "network": req.network,
            "payload": {"signature": signature, "authorization": authorization},
        }
    payload: dict[str, Any] = {
        "x402Version": 2,
        "accepted": req.raw or {
            "scheme": req.scheme,
            "network": req.network,
            "amount": req.amount_atomic,
            "asset": req.asset,
            "payTo": req.pay_to,
            "maxTimeoutSeconds": req.max_timeout_seconds,
            "extra": req.extra,
        },
        "payload": {"signature": signature, "authorization": authorization},
    }
    if resource_hint:
        payload["resource"] = resource_hint
    return payload


def encode_payment_header(payload: dict, x402_version: int) -> tuple[str, str]:
    """Return ``(header_name, base64_value)`` for the right protocol version."""
    name = X_PAYMENT_HEADER if x402_version == 1 else PAYMENT_SIGNATURE_HEADER
    return name, _b64_encode_json(payload)


# ---------------------------------------------------------------------------
# Policy
# ---------------------------------------------------------------------------


@dataclass
class PaymentPolicy:
    """The resolved policy for one step. Built from settings + step config."""

    enabled: bool = False
    allowed_hosts: tuple[str, ...] = ()
    max_payment_usd: float | None = None
    wallet_cap_usd: float | None = None
    approval_above_usd: float | None = None
    networks: tuple[str, ...] = ()
    key_env_var: str = "SANDCASTLE_PAYMENT_PRIVATE_KEY"


@dataclass
class PolicyVerdict:
    """``allow`` / ``refuse`` / ``approve`` for one candidate requirement."""

    decision: str
    requirement: PaymentRequirements | None = None
    amount_usd: float = 0.0
    reason: str = ""


def host_allowed(url: str, allowed_hosts: tuple[str, ...] | list[str]) -> bool:
    """Exact host match against the allowlist. Empty list = nothing allowed.

    The host checked is the one from the URL we actually requested, never the
    ``resource`` field of the requirements - a hostile server controls that
    field and could otherwise name an allowlisted host to unlock a payment to
    itself.
    """
    if not allowed_hosts:
        return False
    try:
        host = (urlparse(url).hostname or "").lower()
    except ValueError:
        return False
    if not host:
        return False
    return host in {str(h).strip().lower() for h in allowed_hosts if str(h).strip()}


def _supported(req: PaymentRequirements) -> str:
    """Empty string if we can pay this requirement, else the refusal reason."""
    if req.scheme.lower() not in SUPPORTED_SCHEMES:
        return f"unsupported x402 scheme '{req.scheme}'"
    if req.asset_transfer_method not in SUPPORTED_ASSET_TRANSFER_METHODS:
        return f"unsupported asset transfer method '{req.asset_transfer_method}'"
    if chain_id_for(req.network) is None:
        return f"unsupported or unknown x402 network '{req.network}'"
    if not req.pay_to or not req.asset:
        return "x402 requirements are missing payTo or asset"
    if not req.token_name or not req.token_version:
        # extra.name / extra.version ARE the EIP-712 domain. Without them the
        # signature cannot be built correctly, and guessing produces a
        # signature that a facilitator would reject - or worse, accept for the
        # wrong domain.
        return "x402 requirements are missing extra.name/extra.version (EIP-712 domain)"
    return ""


def check_policy(
    url: str,
    challenge: X402Challenge,
    policy: PaymentPolicy,
    *,
    run_spend_usd: float = 0.0,
    run_budget_usd: float | None = None,
    prices: dict | None = None,
) -> PolicyVerdict:
    """Run the gates in order. Nothing here touches a key or signs anything.

    Order matters: every check that can refuse runs before the caller is
    allowed to load wallet material.
    """
    if not policy.enabled:
        return PolicyVerdict("refuse", reason="payments are disabled")
    if not host_allowed(url, policy.allowed_hosts):
        host = (urlparse(url).hostname or "?") if url else "?"
        return PolicyVerdict(
            "refuse", reason=f"host '{host}' is not in payment_allowed_hosts"
        )

    reasons: list[str] = []
    for req in challenge.requirements:
        unsupported = _supported(req)
        if unsupported:
            reasons.append(unsupported)
            continue
        if policy.networks and req.network.strip().lower() not in {
            n.strip().lower() for n in policy.networks
        }:
            reasons.append(f"network '{req.network}' not allowed by this step")
            continue

        amount = price_usd(req, prices)
        if amount is None:
            reasons.append(
                f"cannot price asset {req.asset} on {req.network} - refusing "
                "rather than paying an amount we cannot cap"
            )
            continue
        amount_f = float(amount)

        if policy.max_payment_usd is not None and amount_f > policy.max_payment_usd:
            reasons.append(
                f"payment ${amount_f:.6f} exceeds max_payment_usd "
                f"${policy.max_payment_usd:.6f}"
            )
            continue
        if policy.wallet_cap_usd is not None and amount_f > policy.wallet_cap_usd:
            reasons.append(
                f"payment ${amount_f:.6f} exceeds payment_wallet_cap_usd "
                f"${policy.wallet_cap_usd:.6f}"
            )
            continue
        if run_budget_usd is not None and (run_spend_usd + amount_f) > run_budget_usd:
            reasons.append(
                f"payment ${amount_f:.6f} would breach the run budget "
                f"${run_budget_usd:.6f} (spent ${run_spend_usd:.6f})"
            )
            continue

        if (
            policy.approval_above_usd is not None
            and amount_f > policy.approval_above_usd
        ):
            return PolicyVerdict("approve", requirement=req, amount_usd=amount_f)
        return PolicyVerdict("allow", requirement=req, amount_usd=amount_f)

    return PolicyVerdict(
        "refuse", reason="; ".join(reasons) or "no acceptable x402 payment requirement"
    )


# ---------------------------------------------------------------------------
# The one call the http step makes
# ---------------------------------------------------------------------------


def payment_intent_digest(url: str, req: PaymentRequirements) -> str:
    """A stable identity for "this exact payment, to this exact payee".

    Recorded when a human is asked to approve, and recomputed from the freshly
    re-fetched requirements when the step resumes. A server that changes its
    price, payee or asset between the ask and the resume produces a different
    digest, and the payment is refused rather than silently made on an
    approval that was given for something else.
    """
    import hashlib

    host = ""
    try:
        host = (urlparse(url).hostname or "").lower()
    except ValueError:  # pragma: no cover - defensive
        host = ""
    material = "|".join(
        [
            host,
            req.scheme.lower(),
            req.network.lower(),
            (req.asset or "").lower(),
            (req.pay_to or "").lower(),
            str(req.amount_atomic),
        ]
    )
    return hashlib.sha256(material.encode()).hexdigest()


@dataclass
class SignedPayment:
    """A payment ready to send: the header, and what it cost."""

    header_name: str
    header_value: str
    requirement: PaymentRequirements
    amount_usd: float
    payer: str


def sign_payment(
    verdict: PolicyVerdict,
    signer: PaymentSigner,
    *,
    resource_hint: dict | None = None,
    now: int | None = None,
    nonce: str | None = None,
) -> SignedPayment:
    """Build, sign and encode. Only reached after policy said allow."""
    req = verdict.requirement
    if req is None:  # pragma: no cover - defensive
        raise PaymentRefused("no requirement selected")
    chain_id = chain_id_for(req.network)
    if chain_id is None:  # pragma: no cover - checked in _supported
        raise PaymentRefused(f"unsupported x402 network '{req.network}'")

    authorization = build_authorization(req, signer.address, now=now, nonce=nonce)
    domain, message = _typed_data_for(req, authorization, chain_id)
    try:
        signature = signer.sign_typed_data(
            domain, AUTHORIZATION_TYPES, "TransferWithAuthorization", message
        )
    except PaymentRefused:
        raise
    except Exception as exc:
        # The signer holds key material; its exception text does not reach the
        # step error. It is logged at debug on the assumption operator logs are
        # more trusted than run output - but even there, without the key.
        logger.debug("x402 signer failed: %s", type(exc).__name__)
        raise PaymentRefused("x402 payment could not be signed") from None

    payload = build_payment_payload(
        req, signature, authorization, resource_hint=resource_hint
    )
    name, value = encode_payment_header(payload, req.x402_version)
    return SignedPayment(
        header_name=name,
        header_value=value,
        requirement=req,
        amount_usd=verdict.amount_usd,
        payer=signer.address,
    )


def receipt_from_response(
    payment: SignedPayment,
    headers: Any,
    status_code: int,
) -> PaymentReceipt:
    """Shape the receipt from whatever the server told us.

    Three branches, because the spec does not make the settlement header
    mandatory on success and we have never exercised a live facilitator:
    a success header means settled, no header on a 2xx means unconfirmed, and
    an explicit failure means failed.
    """
    req = payment.requirement
    base = {
        "scheme": req.scheme,
        "network": req.network,
        "asset": req.asset,
        "pay_to": req.pay_to,
        "amount_atomic": req.amount_atomic,
        "amount_usd": payment.amount_usd,
        "x402_version": req.x402_version,
        "resource": req.resource,
    }
    settle = parse_settlement(headers)
    if settle is None:
        settlement = "unconfirmed" if 200 <= status_code < 300 else "failed"
        return PaymentReceipt(
            settlement=settlement,
            payer=payment.payer,
            error_reason="" if settlement == "unconfirmed" else "no settlement header",
            **base,
        )
    success = bool(settle.get("success"))
    return PaymentReceipt(
        settlement="settled" if success else "failed",
        transaction=str(settle.get("transaction", "") or ""),
        payer=str(settle.get("payer", "") or payment.payer),
        error_reason=str(settle.get("errorReason", "") or ""),
        **base,
    )
