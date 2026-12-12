# Article 50(2) compliance record

Hivegent is developed in-house and put into service under its own name, which makes the operator a provider under Article 50(2) of Regulation (EU) 2024/1689.
The system generates free-form text that natural persons read, so the marking and detection obligation applies.
None of the three exceptions in Article 50(2) fit: the system generates rather than performs standard editing, and the industrial and business-to-business carve-out in the Commission guidelines needs strictly technical output, which a retrieval assistant does not produce.

This record follows the Commission's Code of Practice as a reference for the state of the art.
Hivegent is not a signatory, so this record is the gap analysis the Commission guidelines expect from non-signatories (point 148).

## What is marked

Free-form text is marked at inference time by the watermark of the LLM inference endpoint.
A negative result counts as conclusive only with at least 200 scored tokens, and no length guarantees a positive result.
A single watermark layer is what the Code considers sufficient for free-form text, since such text carries no metadata, and very short text is exempt from it (Sub-measure 1.1.2).

Conversation exports carry a `provenance` field, a JWT signed with the report key that states the content is AI-generated (Code, Sub-measure 1.1.1).
Its claims are `ai_generated`, the `conversation` id, and `generated`, the `id`, `sha256`, `position`, and `parent` of each message the deployment generated.
The `sha256` is the digest of the message's JSON in the exported file, serialized with sorted keys, no whitespace, and unescaped unicode, and `parent` holds the `id` and `sha256` of the message before it, `null` for the first.
A message that was imported is never listed, and an export that generated none carries no `provenance`.
Its JWS `typ` is `ai-provenance+jwt`, while detection reports use `JWT`, so neither passes for the other.
Documents Hivegent writes into the workspace carry no metadata layer yet.
This gap is open and is reviewed together with the detector interoperability work due by 2 February 2027.

Structured output consumed only by machines is out of scope under the Commission guidelines and is not marked.

## What is disclosed

The web UI shows a persistent notice under the composer, and the Teams bridge opens every conversation with the same notice (Article 50(1) and (5)).

## Runtime configuration

Watermarking is a property of the LLM inference endpoint, not of Hivegent, so its algorithm and parameters are configured there.
On NixOS, enable it with llmhop's [`watermark` option](https://github.com/mirkolenz/llmhop#vllm-watermarking), which reads the key from a systemd credential and also runs the matching detector.
Elsewhere, keep the key in a file readable only by the inference server, for example a vLLM `--config` file, and never pass it on the command line, which every local user can read.

Hivegent sets no sampling parameters, so the server's configuration decides them.
A request can leave its output unmarked through greedy decoding or a per-request opt-out, so the server must be configured for stochastic sampling and no other client may reach it.
Keep the inference endpoint private to Hivegent, or require a token that only Hivegent holds.
With vLLM's Gumbel algorithms, set `deduplicate_contexts = "all"`, since Gumbel sampling is deterministic per context and an agent retrying a failed tool call would otherwise regenerate the same tokens on every attempt.
This leaves tokens whose context already occurs in the prompt unmarked, such as text copied from a tool result, so include agentic answers built on tool results in the tests below.

Configuring the `[transparency]` section enables detection and signing:

```toml
[transparency]
endpoint = "local"
detector_path = "/llmhop/proxy/watermark/detect"
report_issuer = "https://hivegent.example.eu"
contact_email = "responsible-operator@example.eu"
```

`secret_key` is a secret, so pass it as the credential `hivegent.TRANSPARENCY__SECRET_KEY`, never in the TOML file.
On NixOS, store the signing secret in the root-only system credential store:

```bash
(umask 077; openssl rand -base64 32 > /etc/credstore/hivegent.TRANSPARENCY__SECRET_KEY)
```

`endpoint` names the `llm.providers` entry serving the watermarked model, and `detector_path` the path of vLLM's reference detector, resolved against the provider's `base_url` like a link, so an absolute path lands on its origin, here the llmhop detector named `watermark`, which takes `{"text": "..."}` and answers with `score`, `p_value`, `num_scored_tokens`, and `is_watermarked`.
Hivegent speaks that contract directly so that no Hivegent-specific detection format exists.
The detector takes the provider's key as its bearer token, if it requires one.

## Keys

Generate a random watermark key at deployment time, keep it outside the Nix store, readable only by the inference server and its detector, and back it up in the secret manager.
vLLM generates and detects with exactly one key, so rotating it makes text marked before the rotation undetectable.
Rotate it only after a compromise and record the date.
Signed reports and export provenance stay verifiable across such a rotation, since they depend on the signing key below, not on the watermark key.
Never publish watermark keys.

Hivegent derives its Ed25519 key for reports and export provenance from `transparency.secret_key`, so the signing key itself is never stored and only its JWKS is published.
Set it to at least 32 random characters, for example `openssl rand -base64 32`, back it up in the secret manager, and keep it stable across deployments: changing it rotates the signing key.
Restoring a backup needs the same secret, or earlier reports and exports stop verifying.
For a planned rotation, add the old key's public `x` value from `/api/v1/transparency/jwks` to `transparency.retired_public_keys` before changing the secret, so earlier reports and exports keep verifying.
After a compromise, leave the old key out, since its holder could sign backdated reports, and not listing it is how those reports are revoked.

## Detection

`POST /api/v1/transparency/detect` answers for signed-in users, which covers the persons exposed to the content.
Each result can be downloaded as a signed report with the text hash, the detector URL, and a timestamp (Code, Sub-measure 2.1.2).
`GET /api/v1/transparency/jwks` publishes the verification key without authentication, since reports and exports travel to people without a sign-in.
Access to detection is free and unlimited on request through the contact address above for competent authorities, regulators, law enforcement, media, fact-checkers, researchers, and civil society organisations.
Granting that access means granting a sign-in.

Submitted text is processed in memory only.
It is never logged, retained, used for analytics or training, or placed in a signed report.
Scores and p-values are not returned, since they are the feedback signal an attacker needs to strip or forge the watermark.

## Testing

Test before putting a configuration into service and again after any change to vLLM, the model, the tokenizer, the sampler, or the watermark settings.

Measure false positives and false negatives on marked, lightly edited marked, and unmarked samples in German and English, using samples not drawn from development.
Record the configuration, software versions, sample definitions, aggregate results, limitations, reviewer, and date.
Do not retain confidential sample content.

Act on any shortcoming found here or reported by a third party, and disable affected generation if marking stops being reliable.

## Acceptable use and ownership

Removing, forging, concealing, or circumventing the watermark is prohibited, and this prohibition is stated in the user documentation.
Hivegent does not distribute tools for circumventing markings.

Assign an owner and a backup for this record.
Keep it and the test results available for competent market surveillance authorities, and reassess before enabling image, audio, or video generation.

Sources:

- [Article 50 of Regulation (EU) 2024/1689](https://eur-lex.europa.eu/eli/reg/2024/1689/oj)
- [Code of Practice on Transparency of AI-generated Content](https://ec.europa.eu/newsroom/dae/redirection/document/129555)
- [Commission guidelines on AI-generated content transparency obligations](https://ec.europa.eu/newsroom/dae/redirection/document/131215)
