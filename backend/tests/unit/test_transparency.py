"""Tests for watermark detection reports and export provenance."""

import hashlib
import json
from datetime import UTC, datetime

import httpx2
import pytest
from joserfc import jws
from joserfc.jwk import OKPKey
from pydantic import HttpUrl, SecretStr
from pydantic_ai.conversation import Conversation as RunConversation
from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    TextPart,
    UserPromptPart,
)
from pydantic_ai.ui.vercel_ai.request_types import TextUIPart, UIMessage

from hivegent import transparency
from hivegent.config.llm import InferenceProvider, LlmProviderSettings
from hivegent.config.observability import TransparencySettings
from hivegent.db.conversations import ConversationSummary, OwnedConversation
from hivegent.security import OperatorUrl
from hivegent.server import export
from hivegent.server.turns import stamp
from hivegent.server.vercel import load_archived
from hivegent.types import ServerConversation
from tests.conftest import Configure
from tests.helpers import owned

ISSUER = "https://example.test"

PROVIDER = LlmProviderSettings(
    base_url=OperatorUrl("https://inference.test/v1"),
    inference_provider=InferenceProvider.VLLM,
    api_key=SecretStr("provider-key"),
)

CONFIG = TransparencySettings(
    endpoint="inference",
    detector_path="/llmhop/proxy/watermark/detect",
    report_issuer=HttpUrl(ISSUER),
    secret_key=SecretStr("test-secret-key-with-enough-entropy"),
)

ROTATED = CONFIG.model_copy(
    update={"secret_key": SecretStr("a-completely-different-secret-key")}
)


def _verified(
    token: str, config: TransparencySettings = CONFIG
) -> tuple[dict[str, object], dict[str, object]]:
    """Verify *token* against the published key its ``kid`` names."""
    kid = jws.extract_compact(token.encode()).headers()["kid"]
    jwk = next(key for key in transparency.public_jwks(config).keys if key.kid == kid)
    signature = jws.deserialize_compact(
        token, OKPKey.import_key(jwk.model_dump()), algorithms=["Ed25519"]
    )

    return signature.headers(), json.loads(signature.payload)


@pytest.mark.parametrize("issuer", [ISSUER, f"{ISSUER}/hivegent"])
async def test_detection_report_is_verifiable_and_contains_only_a_hash(
    issuer: str,
) -> None:
    """A positive result is signed with the key derived from the app secret, below the issuer's path."""

    def detector(request: httpx2.Request) -> httpx2.Response:
        assert (
            str(request.url) == "https://inference.test/llmhop/proxy/watermark/detect"
        )
        assert request.headers["Authorization"] == "Bearer provider-key"
        assert json.loads(request.content) == {"text": "marked text"}

        return httpx2.Response(
            200,
            json={
                "score": 8.1,
                "p_value": 0.0001,
                "num_scored_tokens": 250,
                "is_watermarked": True,
            },
        )

    config = CONFIG.model_copy(update={"report_issuer": HttpUrl(issuer)})
    client = httpx2.AsyncClient(transport=httpx2.MockTransport(detector))

    result = await transparency.detect_text(config, PROVIDER, "marked text", client)
    header, claims = _verified(result.signed_report, config)

    assert result.status == "detected"
    assert claims["method"] == "watermark"
    assert claims["status"] == "detected"
    assert header["typ"] == "JWT"
    assert claims["iss"] == issuer
    assert claims["detector"] == f"{issuer}/api/v1/transparency/detect"
    assert "marked text" not in json.dumps(claims)


def _digest(message: object) -> str:
    canonical = json.dumps(
        message, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )

    return hashlib.sha256(canonical.encode()).hexdigest()


def test_export_provenance_names_the_generated_messages_by_digest() -> None:
    """A verifier recomputes the digest of each listed message from the exported JSON, and an unlisted one is not vouched for."""
    messages = [
        UIMessage(id="q", role="user", parts=[TextUIPart(text="Hi")]),
        UIMessage(id="a", role="assistant", parts=[TextUIPart(text="Grüße")]),
        UIMessage(id="b", role="assistant", parts=[TextUIPart(text="Imported")]),
    ]
    provenance = transparency.sign_provenance(CONFIG, "c1", messages, {"a"})
    assert provenance is not None
    conversation = ServerConversation(
        id="c1", title="Grüße", messages=messages, provenance=provenance
    )

    exported = json.loads(conversation.model_dump_json(indent=2))
    header, claims = _verified(provenance)

    assert header["typ"] == transparency.PROVENANCE_TYPE
    assert claims["ai_generated"] is True
    assert claims["conversation"] == "c1"
    assert claims["generated"] == [
        {
            "id": "a",
            "sha256": _digest(exported["messages"][1]),
            "position": 1,
            "parent": {"id": "q", "sha256": _digest(exported["messages"][0])},
        }
    ]
    assert transparency.sign_provenance(CONFIG, "c1", messages, set()) is None


def test_a_retired_key_still_verifies_after_rotation() -> None:
    """A report signed before a planned rotation verifies against the new JWKS."""
    report = transparency._sign(
        CONFIG,
        transparency._ReportClaims(
            content_sha256="0" * 64, detector=ISSUER, status="detected"
        ),
        "JWT",
    )
    retired = transparency.public_jwks(CONFIG).keys[0]
    rotated = ROTATED.model_copy(update={"retired_public_keys": [retired.x]})

    assert transparency.public_jwks(rotated).keys[0].x != retired.x
    assert _verified(report, rotated)[1]["status"] == "detected"


def test_short_negative_result_is_inconclusive() -> None:
    """Absence of signal below the Code's length threshold is not definitive."""
    result = transparency._DetectorResponse(
        score=0.2,
        p_value=0.4,
        num_scored_tokens=transparency.MINIMUM_WATERMARK_TOKENS - 1,
        is_watermarked=False,
    )

    assert transparency._status(result) == "inconclusive"


async def _archive(
    monkeypatch: pytest.MonkeyPatch, messages: list[ModelMessage]
) -> ServerConversation:
    now = datetime.now(UTC)

    async def summary(conversation: OwnedConversation) -> ConversationSummary:
        return ConversationSummary(
            id=conversation.id, title="t", created_at=now, updated_at=now
        )

    async def loaded(_conversation: OwnedConversation) -> RunConversation:
        return RunConversation(messages=messages)

    monkeypatch.setattr(export, "load_conversation_summary", summary)
    monkeypatch.setattr(export, "load_conversation", loaded)
    archive = await export.conversation_archive(owned("c1"))

    assert archive is not None and archive.backend is not None
    assert archive.backend.messages

    return archive.backend


async def test_provenance_vouches_only_for_what_the_deployment_generated(
    configure: Configure, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An imported history carries none, and one continued with a reply names that reply alone."""
    configure(transparency=CONFIG)
    imported = load_archived(
        [
            UIMessage(id="q", role="user", parts=[TextUIPart(text="Approved?")]),
            UIMessage(id="a", role="assistant", parts=[TextUIPart(text="Yes.")]),
        ]
    )

    assert (await _archive(monkeypatch, imported)).provenance is None

    prompt = ModelRequest(parts=[UserPromptPart("Sure?")])
    reply = ModelResponse(parts=[TextPart("Yes.")], model_name="m")
    stamp([prompt], "q2")
    stamp([reply], "a2")
    server = await _archive(monkeypatch, [*imported, prompt, reply])

    assert server.provenance is not None
    generated = _verified(server.provenance)[1]["generated"]
    dumped = [m.model_dump(mode="json") for m in server.messages]
    position = next(i for i, m in enumerate(server.messages) if m.id == "a2")

    assert generated == [
        {
            "id": "a2",
            "sha256": _digest(dumped[position]),
            "position": position,
            "parent": {"id": "q2", "sha256": _digest(dumped[position - 1])},
        }
    ]
