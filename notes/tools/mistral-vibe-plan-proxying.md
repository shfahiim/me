# Using Mistral's Vibe Plan as a Local API (OIDC Proxying)

## What it is

Two local proxies that let non-CLI tools (any OpenAI-compatible client, and ZCode) call `api.mistral.ai` on the **Vibe plan's quota pool** using the credentials the Vibe CLI already keeps in the OS keyring. No API key, no pay-as-you-go.

- `vibe_proxy.py` (this folder) — general-purpose OpenAI-compatible endpoint on `127.0.0.1:8787`
- `zcode/vibe_proxy.py` — same idea plus OpenAI-to-Mistral payload normalization for ZCode, on `127.0.0.1:8318` (see the README in that folder; supersedes the setup in [`zcode-mistral-compatibility-proxy.md`](./zcode-mistral-compatibility-proxy.md))

Both are stdlib-only Python. Verified against Vibe CLI 3.2.9 (2026-12).

## Why it matters

The Vibe subscription includes agent usage that never touches the "API usage" pool. Reconstructing what the CLI actually sends makes every third-party tool draw from the plan instead of the (easily exhausted) API budget. The whole thing rests on two discoveries that are not documented anywhere official.

## Key idea 1: authentication is id_token + tenant headers from the keyring

The CLI signs in with OIDC and stores a plain JSON bundle in the OS keyring:

- service `ai.mistral.vibe.oidc`, username `cli-oidc:v1:tokens`
- fields: `id_token`, `refresh_token`, `client_id`, `id_token_expires_at`, `tenant{organization_id, workspace_id}`, ... (model `OidcTokens` in `vibe/setup/auth/_oidc_credentials.py`)

Every first-party request sends the **id_token, not the access token**:

```
Authorization: Bearer <id_token>
x-external-organization-id: <organization_id>
x-external-workspace-id: <workspace_id>
```

(`oidc_headers()` in `vibe/setup/auth/_oidc_runtime.py`). The proxy re-reads the keyring each request, refreshes via `https://auth.mistral.ai/oauth2/token` when near expiry, and writes the rotated bundle back so the CLI stays in sync.

## Key idea 2: billing attribution rides in the request body's `metadata`

Credentials alone still get `402 billing_api_budget_exhausted` on `/v1/chat/completions` once the API budget is spent. The backend routes the request into the Vibe quota pool only when the body carries the CLI's attribution metadata — per `vibe/app_server/_completion_attribution.py`: *"One session's Vibe attribution, shaped as a provider request's metadata."*

```json
"metadata": {
  "os": "linux", "arch": "x86_64", "os_version": "24.04",
  "version": "3.2.9", "session_id": "<uuid>",
  "call_type": "main_call", "call_source": "vibe_code", "host_kind": "local",
  "agent_entrypoint": "cli", "agent_version": "3.2.9",
  "client_name": "vibe-cli", "client_version": "3.2.9",
  "user_plan": "Student"
}
```

`user_plan` comes from `GET https://console.mistral.ai/api/vibe/account-context` (`plan_type: CHAT` + `plan_name: EDU` → `Student` via `resolve_user_plan()` in `vibe/setup/auth/whoami.py`).

What does **not** matter (all tested, all still 402): `x-vibe-session-id` headers, a CLI-like User-Agent, `metadata` with only `session_id`, streaming, the model name.

## How the proxying works

```
client (OpenAI SDK / curl / ZCode)
   │  any or no Authorization header
   ▼
local proxy (127.0.0.1:8787 or :8318)
   │  1. inject/replace auth: keyring id_token + tenant headers
   │  2. inject attribution metadata into /chat/completions bodies
   │  3. User-Agent: mistral-client-python/Mistral-Vibe/<version>
   │  4. (zcode only) normalize OpenAI <-> Mistral payload shapes
   ▼
api.mistral.ai  → billed to the Vibe plan
```

## Using it as "my API"

```bash
systemctl --user enable --now vibe-api.service   # always-on on 127.0.0.1:8787
```

Point any OpenAI-compatible tool at it — the API key value is ignored:

```python
from openai import OpenAI
client = OpenAI(base_url="http://127.0.0.1:8787/v1", api_key="anything")
client.chat.completions.create(model="mistral-vibe-cli-latest",
                               messages=[{"role": "user", "content": "hi"}])
```

The catalog behind it has 70 models, including the GLM family (`zai-glm-5-3`, `glm-5-latest`, ...), `deepseek-v4-1-flash-1017`, the Mistral-5 series (`mistral-5-flash`, `mistral-5-nano`, ...), and `mistral-vibe-cli-{latest,with-tools,fast}`. Streaming works (SSE passes through).

Quick one-shot CLI: `./ask.py -m "hi"` (`-c` continues, `--stream` streams).

## Pitfalls

- **Every request spends the plan allowance** under the account's identity. Keep the proxy on loopback; it has no auth of its own, so anything local that can reach the port can spend the quota.
- **Empty assistant messages poison replays (fixed 2026-12-25):** thinking-only turns flatten to `content: ""`, and Mistral rejects any replayed assistant message with neither content nor tool_calls (HTTP 400 code 3240) — every turn replaying one died. The zcode proxy now drops such messages from replays (logged), so poisoned threads recover without starting over. Subagents were always immune (fresh histories).
- **Streaming silences (fixed 2026-12-25):** `read(4096)` buffering held back partial data and created multi-second client-visible gaps on slow reasoning streams (measured 6.7s); the read loop also swallowed exceptions, so truncated streams left no log trace. Now `read1()` relays each event as it arrives, interruptions are logged, and streams ending without `[DONE]` are logged as truncated.
- **Reasoning effort subsets differ per model** (they are in the catalog's `reasoning_efforts` field): `mistral-vibe-cli-*` accepts only `none`/`high`; GLM and Mistral-5 accept `low`/`high`/`max`; DeepSeek adds `xhigh`. Sending an unsupported effort is HTTP 400 code 3051 — the zcode proxy retries once without the field, but configure client dropdowns to match.
- **Non-reentrant lock deadlock**: the first zcode proxy froze permanently the moment a request arrived with an expired id_token — `auth_headers()` held a `threading.Lock` and called `refresh()`, which re-acquired the same lock. Every later request queued on it (symptom: client hangs, server sockets pile up in CLOSE-WAIT, no log lines). Use `RLock` when a method that takes the lock can also be called from paths that already hold it.
- **Reasoning models eat small budgets**: `max_tokens: 8` returns empty content because reasoning consumed it first. Give real budgets.
- **The attribution shape is reverse-engineered** from CLI 3.2.9. If Mistral tightens validation, re-check the open-source repo (github.com/mistralai/mistral-vibe) and adjust `Attribution.metadata()`.
- **Token writeback races are tolerated but real**: the proxy and the CLI both rotate refresh tokens; each side re-reads the keyring, so a stale write costs one refresh, not the session.
- **Keyring stores differ per platform**: Linux/Secret Service keeps plain JSON in `cli-oidc:v1:tokens`; Windows/macOS may use a sealed file store — the proxies assume the plain entry.
- **ZCode provider disabled state**: enable the provider in `provider_config.json`; restart ZCode after manual JSON edits or the app may overwrite them.

## Related

- [`zcode-mistral-compatibility-proxy.md`](./zcode-mistral-compatibility-proxy.md) — the API-key predecessor, kept for reference
- [`zcode-codex-local-proxy.md`](./zcode-codex-local-proxy.md)
