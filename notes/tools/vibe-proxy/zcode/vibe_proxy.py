#!/usr/bin/env python3
"""OpenAI-to-Mistral proxy for ZCode, authenticated with the Vibe plan.

Successor to proxy.py in this directory. Same OpenAI<->Mistral payload
normalization, but authentication and billing follow the Vibe CLI:

  - Authorization comes from the OIDC bundle the Vibe CLI keeps in the OS
    keyring (service `ai.mistral.vibe.oidc`, user `cli-oidc:v1:tokens`):
      Authorization: Bearer <id_token>
      x-external-organization-id / x-external-workspace-id from bundle.tenant
    The client's own Authorization header is ignored. Expired id_tokens are
    refreshed via auth.mistral.ai and the rotated bundle is written back to
    the keyring so the Vibe CLI stays in sync (ZCODE_VIBE_NO_WRITEBACK=1
    disables that).

  - /chat/completions bodies get the CLI's attribution `metadata` field
    (see vibe/app_server/_completion_attribution.py upstream), which is what
    routes the request into the Vibe plan's quota pool instead of counting it
    as third-party API usage. Without it Mistral 402s with
    billing_api_budget_exhausted once the plan's API budget is spent.

  - ZCode model ids are mapped to Vibe models (MODEL_MAP below); ids that are
    already real Mistral models pass through untouched.

Requests to api.mistral.ai carry the harness's User-Agent
(mistral-client-python/Mistral-Vibe/<version>).

Run under an interpreter that has `keyring`; the systemd unit points at Vibe's
bundled Python. When started with a plain python3, the script re-executes
itself under Vibe's interpreter instead.

Config via environment:
  ZCODE_VIBE_PROXY_HOST / ZCODE_VIBE_PROXY_PORT   (default 127.0.0.1:8318)
  ZCODE_VIBE_NO_WRITEBACK=1                        (no keyring writeback)
  ZCODE_VIBE_PLAN=Student                          (override user_plan lookup)
"""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import glob
import http.client
import json
import os
import platform
import sys
import threading
import time
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

HOST = os.environ.get("ZCODE_VIBE_PROXY_HOST", "127.0.0.1")
PORT = int(os.environ.get("ZCODE_VIBE_PROXY_PORT", "8318"))
UPSTREAM_HOST = "api.mistral.ai"
CONSOLE_ORIGIN = "https://console.mistral.ai"
ACCOUNT_CONTEXT_PATH = "/api/vibe/account-context"
TOKEN_ENDPOINT = "https://auth.mistral.ai/oauth2/token"
OIDC_SERVICE = "ai.mistral.vibe.oidc"
OIDC_USERNAME = "cli-oidc:v1:tokens"
REFRESH_MARGIN = 120       # seconds before id_token expiry to refresh
RELOAD_INTERVAL = 5        # seconds between keyring re-reads
VIBE_VERSION_FALLBACK = "3.2.9"
LOG_PATH = Path.home() / ".config" / "zcode-mistral-proxy" / "proxy-vibe.log"

# ZCode model id -> Vibe model overrides. The vibe catalog natively carries
# the GLM, DeepSeek and Mistral families, so real catalog ids are passed
# through untouched; only add entries here to redirect an id to another model.
MODEL_MAP = {}
MISTRAL_MODEL_PREFIXES = (
    "mistral-", "codestral-", "devstral-", "magistral-", "ministral-",
    "pixtral-", "voxtral-", "zai-", "glm-", "deepseek-",
)


def map_model(model_id):
    if model_id in MODEL_MAP:
        return MODEL_MAP[model_id]
    if str(model_id).lower().startswith(MISTRAL_MODEL_PREFIXES):
        return model_id
    log_line(f"unmapped model id {model_id!r}; sending as-is")
    return model_id


def log_line(msg):
    try:
        LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        with LOG_PATH.open("a", encoding="utf-8") as f:
            f.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}\n")
    except OSError:
        pass


def ensure_keyring_or_reexec():
    try:
        import keyring  # noqa: F401
        return
    except ImportError:
        pass
    if os.environ.get("_ZCODE_VIBE_REEXEC"):
        log_line("keyring module unavailable in this interpreter")
        sys.exit(1)
    candidates = sorted(
        glob.glob(os.path.expanduser(
            "~/.local/share/uv/tools/mistral-vibe/bin/python3*")),
        reverse=True,
    )
    if not candidates:
        log_line("no keyring here and Vibe's bundled Python not found")
        sys.exit(1)
    env = dict(os.environ, _ZCODE_VIBE_REEXEC="1")
    os.execve(candidates[0], [candidates[0]] + sys.argv, env)


def detect_vibe_version():
    try:
        from importlib.metadata import version
        return version("mistral-vibe")
    except Exception:
        return VIBE_VERSION_FALLBACK


def user_agent(version):
    return f"mistral-client-python/Mistral-Vibe/{version}"


def platform_fields():
    os_id = {"darwin": "macos", "win32": "windows"}.get(sys.platform, "linux")
    os_version = platform.release()
    try:
        with open("/etc/os-release") as f:
            for line in f:
                if line.startswith("VERSION_ID="):
                    os_version = line.split("=", 1)[1].strip().strip('"')
                    break
    except OSError:
        pass
    return os_id, platform.machine().lower(), os_version


PLAN_LABELS = {
    "CHAT": {"FREE": "Free", "INDIVIDUAL": "Pro", "MAX": "Max",
             "EDU": "Student", "TEAM": "Team"},
    "MISTRAL_CODE": {"F": "Free Codestral", "E": "Code Enterprise"},
}


def derive_user_plan(plan_type, plan_name):
    labels = PLAN_LABELS.get((plan_type or "").upper())
    if labels is not None:
        return labels.get((plan_name or "").strip().upper())
    name = (plan_name or "").strip().upper()
    if (plan_type or "").upper() == "API":
        return ("Free API" if "FREE" in name else "PAYG API") if name else None
    return name or None


class TokenManager:
    """Serves Vibe OIDC auth headers from the Vibe CLI's keyring bundle."""

    def __init__(self, allow_writeback=True):
        self.allow_writeback = allow_writeback
        # Reentrant: auth_headers() holds it while calling refresh().
        self.lock = threading.RLock()
        self.bundle = None
        self.last_read = 0.0
        self.failed_refresh_tokens = set()

    def load(self):
        self._reload(force=True)
        log_line("loaded OIDC bundle from keyring")

    def _read_bundle(self):
        import keyring
        raw = keyring.get_password(OIDC_SERVICE, OIDC_USERNAME)
        if not raw:
            raise RuntimeError(
                f"no OIDC bundle in keyring service {OIDC_SERVICE}; "
                "sign in with `vibe --setup`")
        return json.loads(raw)

    def _reload(self, force=False):
        now = time.time()
        if not force and now - self.last_read < RELOAD_INTERVAL:
            return
        fresh = self._read_bundle()
        if self.bundle is None or fresh.get("id_token") != self.bundle.get("id_token"):
            if self.bundle is not None:
                log_line("picked up refreshed token bundle from keyring")
            self.bundle = fresh
            self.failed_refresh_tokens.clear()
        self.last_read = now

    def _id_token_expired(self, bundle):
        exp = bundle.get("id_token_expires_at") or 0
        return time.time() >= exp - REFRESH_MARGIN

    def refresh(self):
        """Best-effort id_token refresh; returns True when renewed."""
        with self.lock:
            bundle = self.bundle
            if bundle is None:
                return False
            rt = bundle.get("refresh_token")
            client_id = bundle.get("client_id")
            if not rt or not client_id or rt in self.failed_refresh_tokens:
                return False
            data = urllib.parse.urlencode({
                "grant_type": "refresh_token",
                "client_id": client_id,
                "refresh_token": rt,
            }).encode()
            req = urllib.request.Request(
                TOKEN_ENDPOINT, data=data,
                headers={
                    "Content-Type": "application/x-www-form-urlencoded",
                    "User-Agent": user_agent(VIBE_VERSION_FALLBACK),
                },
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=30) as resp:
                    tok = json.loads(resp.read())
            except Exception as ex:
                log_line(f"token refresh failed: {ex}")
                self.failed_refresh_tokens.add(rt)
                return False
            bundle["access_token"] = tok["access_token"]
            if tok.get("id_token"):
                bundle["id_token"] = tok["id_token"]
            if tok.get("refresh_token"):
                bundle["refresh_token"] = tok["refresh_token"]
            if tok.get("expires_in"):
                bundle["expires_at"] = time.time() + float(tok["expires_in"])
                bundle["id_token_expires_at"] = bundle["expires_at"]
            if self.allow_writeback:
                import keyring
                keyring.set_password(
                    OIDC_SERVICE, OIDC_USERNAME, json.dumps(bundle))
            log_line("id_token refreshed")
            return True

    def auth_headers(self):
        with self.lock:
            self._reload()
            bundle = self.bundle
            if self._id_token_expired(bundle):
                self.refresh()
            headers = {"Authorization": f"Bearer {bundle['id_token']}"}
            tenant = bundle.get("tenant") or {}
            if tenant.get("organization_id"):
                headers["x-external-organization-id"] = tenant["organization_id"]
            if tenant.get("workspace_id"):
                headers["x-external-workspace-id"] = tenant["workspace_id"]
            return headers


class Attribution:
    """The `metadata` body field the CLI rides on completions."""

    def __init__(self, tokens, version, plan_override):
        self.version = version
        self.session_id = str(uuid.uuid4())
        self.os, self.arch, self.os_version = platform_fields()
        self.user_plan = plan_override
        if self.user_plan is None:
            self.user_plan = self._fetch_plan(tokens)
        if self.user_plan:
            log_line(f"attribution user_plan: {self.user_plan}")
        else:
            log_line("attribution user_plan unavailable; sending without it")

    @staticmethod
    def _fetch_plan(tokens):
        url = CONSOLE_ORIGIN.rstrip("/") + ACCOUNT_CONTEXT_PATH
        req = urllib.request.Request(url, headers=tokens.auth_headers(), method="GET")
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                data = json.loads(resp.read())
        except Exception as ex:
            log_line(f"account-context fetch failed: {ex}")
            return None
        return derive_user_plan(data.get("plan_type"), data.get("plan_name"))

    def metadata(self):
        md = {
            "os": self.os,
            "arch": self.arch,
            "os_version": self.os_version,
            "version": self.version,
            "session_id": self.session_id,
            "call_type": "main_call",
            "call_source": "vibe_code",
            "host_kind": "local",
            "agent_entrypoint": "cli",
            "agent_version": self.version,
            "client_name": "vibe-cli",
            "client_version": self.version,
        }
        if self.user_plan:
            md["user_plan"] = self.user_plan
        return md


# ---------------- OpenAI -> Mistral payload normalization (from proxy.py) ----

UNSUPPORTED_FIELDS = (
    "store", "service_tier", "prediction", "audio", "modalities",
    "web_search_options",
)

EFFORT_MAP = {
    "minimal": "low",
    "low": "low",
    "medium": "high",
    "high": "high",
    "xhigh": "max",
    "max": "max",
}


def _is_empty_assistant(msg) -> bool:
    """Assistant message with neither usable content nor tool_calls.

    Mistral rejects these on replay with HTTP 400 code 3240 ('Assistant
    message must have either content or tool_calls, but not none'). They
    appear when a turn produced only reasoning (flattened to empty content)
    or was cut off mid-generation, e.g. by a model switch.
    """
    content = msg.get("content")
    if isinstance(content, (str, list)):
        has_content = bool(content)
    else:
        has_content = content is not None
    tool_calls = msg.get("tool_calls") or msg.get("toolCalls")
    has_tools = isinstance(tool_calls, list) and len(tool_calls) > 0
    return not has_content and not has_tools


def normalize_mistral_payload(data: dict, attribution: Attribution) -> dict:
    payload = dict(data)

    if "max_completion_tokens" in payload:
        max_comp = payload.pop("max_completion_tokens")
        if "max_tokens" not in payload and max_comp is not None:
            payload["max_tokens"] = max_comp

    for unsupported in UNSUPPORTED_FIELDS:
        payload.pop(unsupported, None)

    if "reasoning_effort" in payload:
        raw_effort = str(payload["reasoning_effort"]).lower()
        model_id = str(payload.get("model", "")).lower()
        if raw_effort in ("none", "off", ""):
            if "deepseek" in model_id and raw_effort in ("none", "off"):
                payload["reasoning_effort"] = "none"
            else:
                payload.pop("reasoning_effort", None)
        elif raw_effort in EFFORT_MAP:
            payload["reasoning_effort"] = EFFORT_MAP[raw_effort]

    # Translate ZCode's thinking/reasoning fields into Mistral's reasoning_effort
    thinking = payload.pop("thinking", None)
    enable_thinking = payload.pop("enable_thinking", None)
    reasoning = payload.pop("reasoning", None)

    thinking_disabled = (
        enable_thinking is False
        or (isinstance(thinking, dict) and thinking.get("type") == "disabled")
    )
    if not thinking_disabled and "reasoning_effort" not in payload:
        effort = None
        if isinstance(reasoning, dict):
            effort = reasoning.get("effort")
        if effort is None and (
            enable_thinking is True
            or (isinstance(thinking, dict) and thinking.get("type") in ("enabled", "adaptive"))
        ):
            effort = "high"
        if effort is not None:
            mapped = EFFORT_MAP.get(str(effort).lower())
            if mapped:
                payload["reasoning_effort"] = mapped

    messages = payload.get("messages")
    if isinstance(messages, list):
        fixed_messages = []
        dropped = 0
        for msg in messages:
            if not isinstance(msg, dict):
                fixed_messages.append(msg)
                continue
            m = dict(msg)
            if m.get("role") == "developer":
                m["role"] = "system"
            m.pop("reasoning_content", None)
            if m.get("role") == "assistant" and _is_empty_assistant(m):
                # Repair poisoned replays: drop assistant messages that carry
                # neither content nor tool_calls instead of letting Mistral
                # reject the whole request with code 3240.
                dropped += 1
                continue
            fixed_messages.append(m)
        if dropped:
            log_line(f"dropped {dropped} empty assistant message(s) from replay")
        payload["messages"] = fixed_messages

    if "model" in payload:
        payload["model"] = map_model(payload["model"])

    if "metadata" not in payload:
        payload["metadata"] = attribution.metadata()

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
        if ptype == "text":
            t = part.get("text")
            if isinstance(t, str):
                texts.append(t)
        elif ptype == "thinking":
            thinking_items = part.get("thinking")
            if isinstance(thinking_items, list):
                for item in thinking_items:
                    if isinstance(item, dict) and item.get("type") == "text":
                        t = item.get("text")
                        if isinstance(t, str):
                            think_texts.append(t)
    container["content"] = "".join(texts)
    if think_texts:
        existing = container.get("reasoning_content")
        joined = "".join(think_texts)
        container["reasoning_content"] = (
            f"{existing}{joined}" if isinstance(existing, str) else joined
        )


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
    tokens = None        # TokenManager, injected by main()
    attribution = None   # Attribution, injected by main()
    agent_ua = None      # User-Agent to relay with

    def log_message(self, format, *args):
        return

    def _is_effort_rejection(self, error_body: bytes) -> bool:
        """A 400 whose body complains about reasoning_effort (code 3051)."""
        try:
            data = json.loads(error_body.decode("utf-8", "replace"))
        except Exception:
            return False
        msg = str(data.get("message") or "")
        return "reasoning_effort" in msg or str(data.get("code") or "") == "3051"

    def _forward(self, method: str) -> None:
        length = int(self.headers.get("Content-Length", "0") or "0")
        raw_body = self.rfile.read(length) if length > 0 else b""

        if method == "POST" and self.path.split("?", 1)[0].endswith("/chat/completions") and raw_body:
            try:
                parsed = json.loads(raw_body.decode("utf-8"))
                normalized = normalize_mistral_payload(parsed, self.attribution)
                raw_body = json.dumps(normalized).encode("utf-8")
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                log_line(f"JSON parse error on {self.path}: {exc}")

        headers = {}
        for k in ("Accept",):
            v = self.headers.get(k)
            if v:
                headers[k] = v
        headers["Content-Type"] = self.headers.get(
            "Content-Type", "application/json")
        headers["User-Agent"] = self.agent_ua
        headers["Host"] = UPSTREAM_HOST
        headers["Accept-Encoding"] = "identity"
        headers.update(self.tokens.auth_headers())
        if raw_body:
            headers["Content-Length"] = str(len(raw_body))

        conn = http.client.HTTPSConnection(UPSTREAM_HOST, timeout=300)
        try:
            conn.request(method, self.path, body=raw_body if raw_body else None, headers=headers)
            resp = conn.getresponse()

            if resp.status == 401 and self.tokens.refresh():
                # once: force a fresh token and retry with rebuilt headers
                headers.update(self.tokens.auth_headers())
                conn.close()
                conn = http.client.HTTPSConnection(UPSTREAM_HOST, timeout=300)
                conn.request(method, self.path, body=raw_body if raw_body else None, headers=headers)
                resp = conn.getresponse()

            # Error bodies are consumed once here: inspected for the effort
            # rejection and still relayed to the client afterwards.
            error_body = None
            if resp.status >= 400:
                error_body = resp.read()
                if (resp.status == 400 and raw_body
                        and self._is_effort_rejection(error_body)):
                    # Some models accept only a subset of efforts (e.g.
                    # none/high); drop the field once and retry with the
                    # model's default.
                    log_line("upstream rejected reasoning_effort; retrying without it")
                    try:
                        parsed = json.loads(raw_body.decode("utf-8"))
                        parsed.pop("reasoning_effort", None)
                        raw_body = json.dumps(parsed).encode("utf-8")
                        headers["Content-Length"] = str(len(raw_body))
                        conn.close()
                        conn = http.client.HTTPSConnection(UPSTREAM_HOST, timeout=300)
                        conn.request(method, self.path, body=raw_body, headers=headers)
                        resp = conn.getresponse()
                        error_body = resp.read() if resp.status >= 400 else None
                    except (UnicodeDecodeError, json.JSONDecodeError):
                        pass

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
                # Line-buffered relay: read1() returns after at most one
                # underlying read instead of blocking until 4KB accumulate,
                # which previously created multi-second client-visible
                # silences on slow (reasoning) streams.
                buf = b""
                saw_done = False
                while True:
                    try:
                        chunk = resp.read1(65536)
                    except Exception as exc:
                        log_line(f"stream interrupted upstream: {exc}")
                        break
                    if not chunk:
                        break
                    buf += chunk
                    while b"\n" in buf:
                        line, buf = buf.split(b"\n", 1)
                        if b"[DONE]" in line:
                            saw_done = True
                        out_line = _transform_sse_line(line)
                        try:
                            self.wfile.write(out_line + b"\n")
                            self.wfile.flush()
                        except (BrokenPipeError, ConnectionResetError):
                            self.close_connection = True
                            return
                if buf:
                    try:
                        self.wfile.write(_transform_sse_line(buf))
                        self.wfile.flush()
                    except (BrokenPipeError, ConnectionResetError):
                        pass
                if not saw_done:
                    log_line("stream ended without [DONE] (truncated upstream)")
            else:
                body = error_body if error_body is not None else resp.read()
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
                    try:
                        self.wfile.flush()
                    except (BrokenPipeError, ConnectionResetError):
                        pass
        except Exception as exc:
            log_line(f"Upstream error on {method} {self.path}: {exc}")
            try:
                err = json.dumps({"error": {"message": f"Proxy error: {exc}", "type": "proxy_error"}}).encode("utf-8")
                self.send_response(502, "Bad Gateway")
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(err)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(err)
            except Exception:
                pass
        finally:
            conn.close()
            self.close_connection = True

    def do_GET(self) -> None:
        self._forward("GET")

    def do_POST(self) -> None:
        self._forward("POST")


def main() -> None:
    ensure_keyring_or_reexec()
    version = detect_vibe_version()
    tokens = TokenManager(
        allow_writeback=os.environ.get("ZCODE_VIBE_NO_WRITEBACK") != "1")
    try:
        tokens.load()
    except (RuntimeError, ValueError) as ex:
        log_line(str(ex))
        sys.exit(1)
    attribution = Attribution(
        tokens, version, os.environ.get("ZCODE_VIBE_PLAN") or None)

    ProxyHandler.tokens = tokens
    ProxyHandler.attribution = attribution
    ProxyHandler.agent_ua = user_agent(version)
    server = ThreadingHTTPServer((HOST, PORT), ProxyHandler)
    log_line(f"Listening on http://{HOST}:{PORT} -> https://{UPSTREAM_HOST} "
             f"(vibe oidc, attribution on, version={version})")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
