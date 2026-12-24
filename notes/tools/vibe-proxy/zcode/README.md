# ZCode Mistral Vibe proxy

Replacement for the API-key `proxy.py` in this directory: same OpenAI-to-Mistral
payload normalization, but authentication and billing follow the **Vibe CLI**,
so requests draw from the Vibe plan's quota pool instead of counting as
third-party API usage (which 402s with `billing_api_budget_exhausted` once the
plan's API budget is spent).

## What it does differently from proxy.py

| | proxy.py (old) | vibe_proxy.py (this) |
|---|---|---|
| Auth | forwards client's `Authorization` (API key) | Vibe OIDC from the keyring: `Bearer <id_token>` + `x-external-organization-id` / `x-external-workspace-id` |
| Token lifecycle | static key | re-reads the keyring bundle every request; refreshes near expiry via `auth.mistral.ai` and writes the rotated bundle back so the Vibe CLI stays in sync (`ZCODE_VIBE_NO_WRITEBACK=1` disables) |
| Billing | API usage pool | injects the CLI's attribution `metadata` body field (`call_source: "vibe_code"`, `session_id`, `user_plan`, ...) — `vibe/app_server/_completion_attribution.py` upstream |
| Model ids | passed through | ZCode model ids are sent to Mistral as-is — the vibe catalog natively carries the GLM (`zai-glm-5-3`, `zai-glm-5`, `zai-glm-latest`, `glm-5-latest[-short]`, `zai-glm-5-3-flash`), DeepSeek (`deepseek-v4-1-flash-1017`) and Mistral-5 (`mistral-5-flash`, `mistral-5-0-flash`, `mistral-5-nano`, `mistral-5-0-nano`) families; edit `MODEL_MAP` in the file only to redirect an id |
| User-Agent | client's | `mistral-client-python/Mistral-Vibe/<version>` (matches the CLI harness) |
| Payload fixes | same: strips OpenAI-only fields, maps reasoning efforts, `developer` → `system`, strips `reasoning_content` from history (the old 422), `max_completion_tokens` → `max_tokens`, thinking parts → `reasoning_content` in responses |

## Files

- `vibe_proxy.py` — the proxy (port 8318, same as before; ZCode's provider
  config needs no changes). Runs under Vibe's bundled Python
  (`~/.local/share/uv/tools/mistral-vibe/bin/python3`) because the system
  python3 lacks `keyring`; a plain `python3` start re-executes itself there.
- `~/.config/systemd/user/zcode-mistral-vibe.service` — runs it at login.
- `~/.local/bin/zcode-mistral-vibe` — launcher; stops the old
  `zcode-mistral-proxy.service` (both bind 8318), waits for readiness, then
  starts ZCode. Logs: `~/.config/zcode-mistral-proxy/`
  (`proxy-vibe.log` for the proxy, `zcode.log` for the app).

The old `proxy.py`, `zcode-mistral` launcher, and service unit are untouched;
the old service is disabled (`systemctl --user disable --now
zcode-mistral-proxy.service`) so the port stays free. To go back:

```
systemctl --user disable --now zcode-mistral-vibe.service
systemctl --user enable --now zcode-mistral-proxy.service
```

## Environment knobs

- `ZCODE_VIBE_PROXY_HOST` / `ZCODE_VIBE_PROXY_PORT` (default `127.0.0.1:8318`)
- `ZCODE_VIBE_NO_WRITEBACK=1` — no keyring writeback after refresh
- `ZCODE_VIBE_PLAN=Student` — override the `user_plan` lookup
  (`https://console.mistral.ai/api/vibe/account-context`)

## Status

Verified 2026-12-25 against Vibe CLI 3.2.9 / ZCode 4.2.1:

- `/v1/models` → 200, 70 models (OIDC auth)
- ZCode-shaped payload (developer role, `reasoning_content` in history,
  `max_completion_tokens`, `reasoning_effort`, `service_tier`, dummy API key)
  → 200
- Passthrough completions on the vibe plan: `zai-glm-5-3` ("PONG"),
  `mistral-5-flash` ("OK"), streaming `glm-5-latest` ("1 2 3" over 71 SSE
  chunks), mapped trio (`mistral-vibe-cli-*`), all with reasoning

ZCode's provider config (`~/.zcode/v2/provider_config.json`) was extended to
offer all of these models on the Mistral provider (14 ids, per-model rules,
provider enabled). Backup of the previous config:
`~/.zcode/v2/provider_config.json.bak-20261225`.

Attribution shape is reverse-engineered from CLI 3.2.9; if Mistral tightens
server-side validation, re-check the field set in the open-source repo
(github.com/mistralai/mistral-vibe) and adjust `Attribution.metadata()`.
