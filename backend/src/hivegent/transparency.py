"""AI-generated text watermark detection, signed reports and export provenance."""

import json
import time
from collections.abc import Collection, Sequence
from functools import cache
from typing import Literal

import httpx2
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from joserfc import jws
from joserfc.jwk import OKPKey
from pydantic import Field
from pydantic_ai.ui.vercel_ai.request_types import UIMessage

from .config import API_PREFIX, reveal, settings
from .config.llm import LlmProviderSettings
from .config.observability import TransparencySettings
from .http_client import get_trusted_http_client
from .shared.models import ApiModel
from .shared.text import sha256
from .types import (
    TransparencyConfig,
    TransparencyDetectionResponse,
    TransparencyJwk,
    TransparencyJwks,
)

__all__ = [
    "MINIMUM_WATERMARK_TOKENS",
    "PROVENANCE_TYPE",
    "TransparencyUnavailable",
    "detect_text",
    "get_transparency_config",
    "public_jwks",
    "sign_provenance",
]

_ALG = "Ed25519"

#: The JWS ``typ`` of export provenance, so it is never mistaken for a report.
PROVENANCE_TYPE = "ai-provenance+jwt"

_DetectionStatus = Literal["detected", "not_detected", "inconclusive"]

# Application threshold for inconclusive negative results, not a vLLM
# recommendation or a guarantee of detection above this length.
MINIMUM_WATERMARK_TOKENS = 200


class TransparencyUnavailable(RuntimeError):
    """Raised when the configured watermark detector cannot answer safely."""


class _DetectorRequest(ApiModel, frozen=True):
    text: str


class _DetectorResponse(ApiModel, frozen=True):
    """vLLM's reference detector response.

    The field names are upstream's, so no adapter sits between the detector
    every other vLLM deployment runs and the one this reads.
    """

    score: float
    p_value: float = Field(ge=0, le=1)
    num_scored_tokens: int = Field(ge=0)
    is_watermarked: bool


class _ReportClaims(ApiModel, frozen=True):
    content_sha256: str
    detector: str
    method: Literal["watermark"] = "watermark"
    status: _DetectionStatus


class _Message(ApiModel, frozen=True):
    id: str
    sha256: str


class _Generated(_Message, frozen=True):
    position: int
    parent: _Message | None


class _ProvenanceClaims(ApiModel, frozen=True):
    ai_generated: Literal[True] = True
    conversation: str
    generated: list[_Generated]


def get_transparency_config() -> TransparencyConfig:
    """Return the public subset of the deployment's transparency settings."""
    config = settings.transparency

    if config is None:
        return TransparencyConfig(
            enabled=False,
            contact_email=None,
            minimum_watermark_tokens=MINIMUM_WATERMARK_TOKENS,
        )

    return TransparencyConfig(
        enabled=True,
        contact_email=config.contact_email,
        minimum_watermark_tokens=MINIMUM_WATERMARK_TOKENS,
    )


@cache
def _signing_key(secret_key: str) -> OKPKey:
    """Return the signing key derived from *secret_key* with HKDF.

    Nothing is stored: the key is stable for as long as the secret is, so a
    report downloaded today still verifies tomorrow.
    """
    seed = HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=b"hivegent",
        info=b"transparency-report-signing",
    ).derive(secret_key.encode())

    return OKPKey.import_key(Ed25519PrivateKey.from_private_bytes(seed))


def _key(config: TransparencySettings) -> OKPKey:
    return _signing_key(config.secret_key.get_secret_value())


def _issuer(config: TransparencySettings) -> str:
    """The ``iss`` of the reports, the issuer without the trailing slash a bare origin is spelled with."""
    return str(config.report_issuer).rstrip("/")


def _jwk(key: OKPKey) -> TransparencyJwk:
    return TransparencyJwk(x=str(key.as_dict(private=False)["x"]), kid=key.thumbprint())


def public_jwks(config: TransparencySettings) -> TransparencyJwks:
    """Return the keys that verify detection reports and export provenance.

    The active key comes first, followed by the retired keys that still verify
    what was signed before a rotation.
    """
    active = _jwk(_key(config))
    retired = (
        _jwk(OKPKey.import_key({"kty": "OKP", "crv": _ALG, "x": x}))
        for x in config.retired_public_keys
    )

    return TransparencyJwks(
        keys=[active, *(key for key in retired if key.kid != active.kid)]
    )


def _sign(config: TransparencySettings, claims: ApiModel, typ: str) -> str:
    key = _key(config)
    payload = {"iss": _issuer(config), "iat": int(time.time()), **claims.model_dump()}

    return jws.serialize_compact(
        {"alg": _ALG, "typ": typ, "kid": key.thumbprint()},
        json.dumps(payload).encode(),
        key,
        algorithms=[_ALG],
    )


def _status(result: _DetectorResponse) -> _DetectionStatus:
    if result.is_watermarked:
        return "detected"

    if result.num_scored_tokens < MINIMUM_WATERMARK_TOKENS:
        return "inconclusive"

    return "not_detected"


def _message(status: _DetectionStatus) -> str:
    if status == "detected":
        return "A Hivegent text watermark was detected."

    if status == "inconclusive":
        return "Too few tokens were scored for a conclusive negative result."

    return (
        "No Hivegent text watermark was detected. This does not prove that the "
        "text was written by a person or by another AI system."
    )


def sign_provenance(
    config: TransparencySettings,
    conversation_id: str,
    messages: Sequence[UIMessage],
    generated: Collection[str],
) -> str | None:
    """Return a signed statement naming the *messages* of a conversation this deployment generated, ``None`` when it generated none.

    It binds *conversation_id* and lists each message whose id is in
    *generated* with its digest, its position, and the id and digest of the
    message before it, so a listed message verifies neither in another
    conversation nor after another message.
    A digest is of the message serialized as JSON with sorted keys, no
    whitespace and unescaped unicode, so a verifier recomputes each from the
    exported file.  A message it does not list, such as an imported one, is not
    vouched for, while a parent is bound only as the context of a reply.
    """
    if not any(message.id in generated for message in messages):
        return None

    digests = [
        _Message(
            id=message.id,
            sha256=sha256(
                json.dumps(
                    message.model_dump(mode="json"),
                    sort_keys=True,
                    separators=(",", ":"),
                    ensure_ascii=False,
                )
            ),
        )
        for message in messages
    ]
    listed = [
        _Generated(
            id=message.id,
            sha256=message.sha256,
            position=position,
            parent=digests[position - 1] if position else None,
        )
        for position, message in enumerate(digests)
        if message.id in generated
    ]

    return _sign(
        config,
        _ProvenanceClaims(conversation=conversation_id, generated=listed),
        PROVENANCE_TYPE,
    )


async def detect_text(
    config: TransparencySettings,
    provider: LlmProviderSettings,
    text: str,
    http_client: httpx2.AsyncClient | None = None,
) -> TransparencyDetectionResponse:
    """Detect the configured watermark at *provider* through *http_client*, the shared one of its endpoint when ``None``, without retaining the submitted text."""
    api_key = reveal(provider.api_key)
    client = http_client or get_trusted_http_client(provider.base_url)

    try:
        response = await client.post(
            provider.url(config.detector_path),
            json=_DetectorRequest(text=text).model_dump(),
            headers={"Authorization": f"Bearer {api_key}"} if api_key else None,
        )
        response.raise_for_status()
        result = _DetectorResponse.model_validate(response.json())
    except Exception as exc:
        raise TransparencyUnavailable("Watermark detector request failed") from exc

    status = _status(result)
    # The detection solution is the public endpoint, not the detector behind
    # it: naming the upstream URL would publish internal topology in a report
    # whose whole point is that anyone can re-run the check.
    claims = _ReportClaims(
        content_sha256=sha256(text),
        detector=f"{_issuer(config)}{API_PREFIX}/transparency/detect",
        status=status,
    )

    # The score and the p-value stay here: published, they are the feedback
    # signal an attacker needs to strip or forge the watermark.
    return TransparencyDetectionResponse(
        status=status,
        message=_message(status),
        signed_report=_sign(config, claims, "JWT"),
    )
