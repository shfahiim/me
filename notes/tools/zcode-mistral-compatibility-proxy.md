# ZCode Mistral Compatibility Proxy Workaround (`zcode-mistral`)

> **Superseded (2026-12-25):** this setup forwards an API key and bills as API usage. The current setup authenticates with the Vibe CLI's OIDC keyring credentials and rides the plan's quota pool — see [`mistral-vibe-plan-proxying.md`](./mistral-vibe-plan-proxying.md) and `notes/tools/vibe-proxy/zcode/`. The old proxy service is disabled; files remain for reference and rollback.

## What it is

A lightweight Python standard-library proxy (`127.0.0.1:8318` → `https://api.mistral.ai`) that translates OpenAI-style requests and responses between ZCode and Mistral's `/v1/chat/completions` API, plus ZCode `modelConfigRules` for exposing proper reasoning effort dropdowns (`low`, `high`, `max`).

## Why it matters

ZCode does not ship a built-in Mistral provider adapter—custom providers use generic `openai-chat-completions`. Calling `https://api.mistral.ai/v1` directly from ZCode fails at multiple steps:

1. **HTTP 422 on `role: "developer"`:** Mistral only allows `system`, `user`, `assistant`, and `tool`.
2. **HTTP 422 on thinking/reasoning fields:** ZCode sends `thinking`, `enable_thinking`, and `reasoning`, which Mistral rejects as `extra_forbidden`.
3. **HTTP 400 on `reasoning_effort: "none"`:** Models like `zai-glm-5-3` and `zai-glm-5-3-flash` on Mistral only accept `['low', 'high', 'max']` (unlike `deepseek-v4-1-flash-1017`, which also accepts `'none'`).
4. **SSE schema validation error on response:** Mistral streams `choices[0].delta.content` as an array of `{type: "thinking", ...}` and `{type: "text", ...}` objects, whereas ZCode expects `content` to be a `string` (and reads thinking from `reasoning_content`).
5. **HTTP 422 on multi-turn replay:** ZCode replays `reasoning_content` on previous `assistant` messages, which Mistral rejects as `extra_forbidden`.
6. **On/off thinking toggle in UI:** ZCode's built-in rules match `glm*` or `glm-5.3*`, not `zai-glm-5-3*`, so they fall back to `["disabled", "enabled"]` unless overridden in `modelConfigRules`.

## Key idea

Run a small local HTTP proxy on `127.0.0.1:8318` that forwards your `Authorization` header to `api.mistral.ai` while normalizing both directions:

- **Request:**
  - `messages[].role == "developer"` → `"system"`
  - Strip `reasoning_content` from input `messages`
  - Convert `max_completion_tokens` → `max_tokens` and drop unsupported OpenAI fields (`store`, `service_tier`, `prediction`, `audio`, `modalities`, `web_search_options`)
  - Translate `thinking` / `enable_thinking` / `reasoning` → Mistral's `reasoning_effort` (`low`, `high`, `max`), and drop `"none"`/`"off"` for non-DeepSeek models
- **Response (SSE + JSON):**
  - Flatten array-formatted `delta.content` / `message.content` into a plain `string`
  - Concatenate `{type: "thinking"}` text chunks into `reasoning_content`

## Setup

### 1. Proxy script (`~/.local/opt/zcode-mistral-proxy/proxy.py`)

```python
#!/usr/bin/env python3
"""Lightweight OpenAI-to-Mistral compatibility proxy for ZCode."""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import http.client
import json
import os
from pathlib import Path
import time

HOST = os.environ.get("ZCODE_MISTRAL_PROXY_HOST", "127.0.0.1")
PORT = int(os.environ.get("ZCODE_MISTRAL_PROXY_PORT", "8318"))
UPSTREAM_HOST = "api.mistral.ai"
LOG_PATH = Path.home() / ".config" / "zcode-mistral-proxy" / "proxy.log"


def log_line(msg: str) -> None:
    try:
        LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        with LOG_PATH.open("a", encoding="utf-8") as f:
            f.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}\n")
    except OSError:
        pass


def normalize_mistral_payload(data: dict) -> dict:
    payload = dict(data)

    if "max_completion_tokens" in payload:
        max_comp = payload.pop("max_completion_tokens")
        if "max_tokens" not in payload and max_comp is not None:
            payload["max_tokens"] = max_comp

    for unsupported in ("store", "service_tier", "prediction", "audio", "modalities", "web_search_options"):
        payload.pop(unsupported, None)

    effort_map = {
        "minimal": "low",
        "low": "low",
        "medium": "high",
        "high": "high",
        "xhigh": "max",
        "max": "max",
    }

    if "reasoning_effort" in payload:
        raw_effort = str(payload["reasoning_effort"]).lower()
        model_id = str(payload.get("model", "")).lower()
        if raw_effort in ("none", "off", ""):
            if "deepseek" in model_id and raw_effort in ("none", "off"):
                payload["reasoning_effort"] = "none"
            else:
                payload.pop("reasoning_effort", None)
        elif raw_effort in effort_map:
            payload["reasoning_effort"] = effort_map[raw_effort]

    thinking = payload.pop("thinking", None)
    enable_thinking = payload.pop("enable_thinking", None)
    reasoning = payload.pop("reasoning", None)

    thinking_disabled = (
        enable_thinking is False
        or (isinstance(thinking, dict) and thinking.get("type") == "disabled")
    )
    if not thinking_disabled and "reasoning_effort" not in payload:
        effort = reasoning.get("effort") if isinstance(reasoning, dict) else None
        if effort is None and (
            enable_thinking is True
            or (isinstance(thinking, dict) and thinking.get("type") in ("enabled", "adaptive"))
        ):
            effort = "high"
        if effort is not None:
            mapped = effort_map.get(str(effort).lower())
            if mapped:
                payload["reasoning_effort"] = mapped

    messages = payload.get("messages")
    if isinstance(messages, list):
        fixed_messages = []
        for msg in messages:
            if not isinstance(msg, dict):
                fixed_messages.append(msg)
                continue
            m = dict(msg)
            if m.get("role") == "developer":
                m["role"] = "system"
            m.pop("reasoning_content", None)
            fixed_messages.append(m)
        payload["messages"] = fixed_messages

    return payload


def normalize_mistral_content_container(container: dict) -> None:
    content = container.get("content")
    if not isinstance(content, list):
        return
    texts = []
    think_texts = []
    for part in content:
        if not isinstance(part, dict):
            continue
        ptype = part.get("type")
        if ptype == "text" and isinstance(part.get("text"), str):
            texts.append(part["text"])
        elif ptype == "thinking" and isinstance(part.get("thinking"), list):
            for item in part["thinking"]:
                if isinstance(item, dict) and item.get("type") == "text" and isinstance(item.get("text"), str):
                    think_texts.append(item["text"])
    container["content"] = "".join(texts)
    if think_texts:
        existing = container.get("reasoning_content")
        joined = "".join(think_texts)
        container["reasoning_content"] = f"{existing}{joined}" if isinstance(existing, str) else joined


def transform_mistral_response_json(obj: dict) -> dict:
    choices = obj.get("choices")
    if isinstance(choices, list):
        for choice in choices:
            if not isinstance(choice, dict):
                continue
            if isinstance(choice.get("delta"), dict):
                normalize_mistral_content_container(choice["delta"])
            if isinstance(choice.get("message"), dict):
                normalize_mistral_content_container(choice["message"])
    return obj


def _transform_sse_line(line: bytes) -> bytes:
    stripped = line.rstrip(b"\r")
    if not stripped.startswith(b"data: "):
        return line
    payload_bytes = stripped[6:]
    if payload_bytes == b"[DONE]":
        return line
    try:
        parsed = json.loads(payload_bytes.decode("utf-8"))
        if isinstance(parsed, dict):
            transformed = transform_mistral_response_json(parsed)
            suffix = b"\r" if line.endswith(b"\r") else b""
            return b"data: " + json.dumps(transformed).encode("utf-8") + suffix
    except (UnicodeDecodeError, json.JSONDecodeError):
        pass
    return line


class ProxyHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args) -> None:
        return

    def _forward(self, method: str) -> None:
        length = int(self.headers.get("Content-Length", "0") or "0")
        raw_body = self.rfile.read(length) if length > 0 else b""

        if method == "POST" and self.path.split("?", 1)[0].endswith("/chat/completions") and raw_body:
            try:
                parsed = json.loads(raw_body.decode("utf-8"))
                raw_body = json.dumps(normalize_mistral_payload(parsed)).encode("utf-8")
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                log_line(f"JSON parse error on {self.path}: {exc}")

        headers = {}
        for k in ("Authorization", "Content-Type", "Accept"):
            v = self.headers.get(k)
            if v:
                headers[k] = v
        headers["Host"] = UPSTREAM_HOST
        headers["Accept-Encoding"] = "identity"
        if raw_body:
            headers["Content-Length"] = str(len(raw_body))

        conn = http.client.HTTPSConnection(UPSTREAM_HOST, timeout=120)
        try:
            conn.request(method, self.path, body=raw_body if raw_body else None, headers=headers)
            resp = conn.getresponse()

            self.send_response(resp.status, resp.reason)
            hop_by_hop = {
                "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
                "te", "trailers", "transfer-encoding", "upgrade", "content-length",
            }
            for hk, hv in resp.getheaders():
                if hk.lower() not in hop_by_hop:
                    self.send_header(hk, hv)

            is_sse = "text/event-stream" in (resp.getheader("Content-Type") or "").lower()
            if is_sse:
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "close")
                self.end_headers()
                buf = b""
                while True:
                    chunk = resp.read(4096)
                    if not chunk:
                        break
                    buf += chunk
                    while b"\n" in buf:
                        line, buf = buf.split(b"\n", 1)
                        self.wfile.write(_transform_sse_line(line) + b"\n")
                    self.wfile.flush()
                if buf:
                    self.wfile.write(_transform_sse_line(buf))
                    self.wfile.flush()
            else:
                body = resp.read()
                if resp.status >= 400:
                    log_line(f"{method} {self.path} -> HTTP {resp.status}: {body.decode('utf-8', errors='replace')[:1000]}")
                elif "application/json" in (resp.getheader("Content-Type") or "").lower() and body:
                    try:
                        parsed_resp = json.loads(body.decode("utf-8"))
                        if isinstance(parsed_resp, dict):
                            body = json.dumps(transform_mistral_response_json(parsed_resp)).encode("utf-8")
                    except (UnicodeDecodeError, json.JSONDecodeError):
                        pass
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "close")
                self.end_headers()
                if body:
                    self.wfile.write(body)
                    self.wfile.flush()
        except Exception as exc:
            log_line(f"Upstream error on {method} {self.path}: {exc}")
            err = json.dumps({"error": {"message": f"Proxy error: {exc}", "type": "proxy_error"}}).encode("utf-8")
            self.send_response(502, "Bad Gateway")
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(err)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(err)
        finally:
            conn.close()
            self.close_connection = True

    def do_GET(self) -> None:
        self._forward("GET")

    def do_POST(self) -> None:
        self._forward("POST")


def main() -> None:
    server = ThreadingHTTPServer((HOST, PORT), ProxyHandler)
    log_line(f"Listening on http://{HOST}:{PORT} -> https://{UPSTREAM_HOST}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
```

### 2. Systemd user service (`~/.config/systemd/user/zcode-mistral-proxy.service`)

```ini
[Unit]
Description=ZCode Mistral OpenAI-Compatibility Proxy
After=network.target

[Service]
Type=simple
ExecStart=/usr/bin/python3 %h/.local/opt/zcode-mistral-proxy/proxy.py
Restart=on-failure
RestartSec=2

[Install]
WantedBy=default.target
```

Enable and start it:

```bash
chmod +x ~/.local/opt/zcode-mistral-proxy/proxy.py
systemctl --user daemon-reload
systemctl --user enable --now zcode-mistral-proxy.service
```

### 3. Launcher script (`~/.local/bin/zcode-mistral`)

```bash
#!/usr/bin/env bash
set -euo pipefail
umask 077

config_dir="$HOME/.config/zcode-mistral-proxy"
proxy="$HOME/.local/opt/zcode-mistral-proxy/proxy.py"
service=zcode-mistral-proxy.service

mkdir -p "$config_dir"

if [[ ! -x "$proxy" ]]; then
    printf 'The ZCode Mistral proxy installation is missing.\n' >&2
    exit 1
fi

zcode=$(command -v zcode) || {
    printf 'ZCode was not found on PATH.\n' >&2
    exit 1
}

proxy_ready() {
    python3 - <<'PY'
import socket
import sys

try:
    with socket.create_connection(("127.0.0.1", 8318), timeout=1):
        sys.exit(0)
except OSError:
    sys.exit(1)
PY
}

if ! proxy_ready; then
    systemctl --user start "$service"
    for attempt in {1..30}; do
        if proxy_ready; then
            break
        fi
        sleep 0.2
    done
    if ! proxy_ready; then
        printf 'The Mistral proxy failed to start. Check journalctl --user -u %s\n' "$service" >&2
        exit 1
    fi
fi

if [[ -n ${DISPLAY-} && ! -r ${XAUTHORITY-} ]]; then
    desktop_auth=$(systemctl --user show-environment | sed -n 's/^XAUTHORITY=//p')
    if [[ -r "$desktop_auth" ]]; then
        export XAUTHORITY="$desktop_auth"
    fi
fi

nohup "$zcode" "$@" </dev/null >>"$config_dir/zcode.log" 2>&1 &
```

Make it executable:

```bash
chmod +x ~/.local/bin/zcode-mistral
```

### 4. ZCode provider & reasoning dropdown config (`~/.zcode/v2/provider_config.json`)

Point your custom Mistral provider (`baseUrl`) to `http://127.0.0.1:8318/v1` and add `modelConfigRules.providerModelRules` so the UI shows the exact effort levels supported by Mistral:

```json
{
  "providerId": "mistral-proxy",
  "providerName": "Mistral",
  "enabled": true,
  "config": {
    "group": "standard-personal",
    "access": {
      "type": "api-key",
      "apiKey": "<YOUR_MISTRAL_API_KEY>"
    },
    "api": {
      "type": "openai-chat-completions",
      "baseUrl": "http://127.0.0.1:8318/v1"
    },
    "personalModelIds": [
      "zai-glm-5-3-flash",
      "zai-glm-5-3",
      "deepseek-v4-1-flash-1017"
    ],
    "modelOrder": [
      "zai-glm-5-3-flash",
      "zai-glm-5-3",
      "deepseek-v4-1-flash-1017"
    ]
  }
}
```

And under `modelConfigRules.providerModelRules` (matching your `providerId`):

- `zai-glm-5-3-flash` & `zai-glm-5-3`: `reasoningLevel.values = ["low", "high", "max"]`, `maxOutputTokens.max = 131072`, `contextWindow = 1048576`
- `deepseek-v4-1-flash-1017`: `reasoningLevel.values = ["disabled", "low", "high", "max"]` (mapping `"disabled"` to `"none"`), `maxOutputTokens.max = 128000`, `contextWindow = 1048576`

## Pitfalls

- **Mistral Vibe browser login keys:** If you logged into `mistral-vibe` via browser OAuth, the API key (`mstrl_...`) lives in your OS keyring (`service: ai.mistral.vibe`, `username: MISTRAL_API_KEY`), not in `~/.vibe/.env`.
- **Restart ZCode after editing `provider_config.json`:** Do not hit "Save" in the ZCode settings UI before restarting, or the app's in-memory state may overwrite your manual JSON edits.
- **Debugging future 4xx errors:** ZCode logs only the HTTP status code (`422` / `400`). Check `~/.config/zcode-mistral-proxy/proxy.log` for Mistral's full JSON validation message.

## Related

- [`zcode-codex-local-proxy.md`](./zcode-codex-local-proxy.md)
- [`zcode-termux-install.md`](./zcode-termux-install.md)
