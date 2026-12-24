#!/usr/bin/env python3
"""
vibe_proxy.py - local HTTP proxy that authenticates to Mistral's vibe tier with the
credentials the Vibe CLI stores in the OS keyring as such it doesnt hit api tier. but hits the same tier as vibe cli does--so if vibe cli works then it should too..using vibe metadatas as header

Mistral's OIDC setup authenticates with the *id_token* plus tenant headers,
not the access token:

    Authorization: Bearer <id_token>
    x-external-organization-id: <organization_id>
    x-external-workspace-id: <workspace_id>          (when set)

On top of credentials, billing attribution needs the same `metadata` body
field the CLI rides on its completions (vibe/app_server/_completion_attribution.py
in the open-source repo: "One session's Vibe attribution, shaped as a provider
request's metadata"). Without it, /v1/chat/completions is billed as third-party
API usage and 402s once the plan's API budget is spent; with it, the request
lands in the vibe quota pool. The proxy injects that metadata into JSON bodies
of /chat/completions calls when the client did not send one, and mirrors the
CLI's User-Agent (mistral-client-python/Mistral-Vibe/<version>).

The proxy re-reads the token bundle from the OS keyring on each request, so
any token the Vibe CLI refreshes in the background is picked up automatically
here too. If the id_token is expired and no fresher bundle has appeared, it
falls back to the OAuth refresh_token grant and writes the rotated bundle back
to the keyring so the Vibe CLI stays in sync (disable with --no-writeback).

Stdlib only. The `keyring` module is required; if the current interpreter
lacks it, the script re-executes itself with Vibe's bundled Python.

Usage:
    python3 vibe_proxy.py --port 8787
    curl http://127.0.0.1:8787/v1/models
    curl http://127.0.0.1:8787/v1/chat/completions \
        -H 'Content-Type: application/json' \
        -d '{"model":"mistral-vibe-cli-latest","messages":[{"role":"user","content":"hi"}],"max_tokens":8}'

Alternative credential source:
    python3 vibe_proxy.py --auth apikey   # keyring MISTRAL_API_KEY (no attribution, no refresh)
"""

import argparse
import glob
import json
import os
import platform
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

OIDC_SERVICE = "ai.mistral.vibe.oidc"
OIDC_USERNAME = "cli-oidc:v1:tokens"
APIKEY_SERVICE = "ai.mistral.vibe"
APIKEY_USERNAME = "MISTRAL_API_KEY"
DEFAULT_UPSTREAM = "https://api.mistral.ai"
DEFAULT_CONSOLE = "https://console.mistral.ai"
ACCOUNT_CONTEXT_PATH = "/api/vibe/account-context"
DEFAULT_TOKEN_ENDPOINT = "https://auth.mistral.ai/oauth2/token"
REFRESH_MARGIN = 120       # seconds before id_token expiry to refresh
RELOAD_INTERVAL = 5        # seconds between keyring re-reads
VIBE_VERSION_FALLBACK = "3.2.9"

# The auth server's WAF rejects python-urllib UAs; the API also attributes
# completions by client, so relay with the exact UA the CLI's harness sends.
def cli_user_agent(version):
    return f"mistral-client-python/Mistral-Vibe/{version}"

HOP_HEADERS = {
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailers", "transfer-encoding", "upgrade", "host",
    "content-length", "accept-encoding", "authorization", "cookie",
}


def log(msg):
    print(f"[vibe-proxy] {msg}", file=sys.stderr, flush=True)


def detect_vibe_version():
    try:
        from importlib.metadata import version
        return version("mistral-vibe")
    except Exception:
        return VIBE_VERSION_FALLBACK


def platform_fields():
    """The os/arch/os_version triple the CLI's telemetry metadata carries."""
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


# vibe/setup/auth/whoami.py resolve_user_plan: plan_type + plan_name -> label.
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


def ensure_keyring_or_reexec():
    """Import keyring or re-exec under Vibe's bundled Python, which has it."""
    try:
        import keyring  # noqa: F401
        return
    except ImportError:
        pass
    if os.environ.get("_VIBE_PROXY_REEXEC"):
        log("keyring module unavailable; install it (pip install keyring) "
            "or run under Vibe's interpreter")
        sys.exit(1)
    candidates = sorted(
        glob.glob(os.path.expanduser("~/.local/share/uv/tools/mistral-vibe/bin/python3*")),
        reverse=True,
    )
    if not candidates:
        log("no keyring module here and Vibe's bundled Python was not found")
        sys.exit(1)
    env = dict(os.environ, _VIBE_PROXY_REEXEC="1")
    os.execve(candidates[0], [candidates[0]] + sys.argv, env)


class TokenManager:
    """Serves auth headers from the Vibe CLI's keyring-stored OIDC bundle."""

    def __init__(self, mode, allow_writeback=True):
        self.mode = mode            # "oidc" or "apikey"
        self.allow_writeback = allow_writeback
        self.lock = threading.Lock()
        self.bundle = None
        self.api_key = None
        self.last_read = 0.0
        self.failed_refresh_tokens = set()

    def load(self):
        if self.mode == "apikey":
            import keyring
            secret = keyring.get_password(APIKEY_SERVICE, APIKEY_USERNAME)
            if not secret:
                log(f"no {APIKEY_USERNAME} found in keyring service {APIKEY_SERVICE}")
                sys.exit(1)
            self.api_key = secret.strip()
            log(f"loaded MISTRAL_API_KEY from keyring ({len(self.api_key)} chars)")
        else:
            self._reload(force=True)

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
                log("picked up refreshed token bundle from keyring")
            self.bundle = fresh
            self.failed_refresh_tokens.clear()
        self.last_read = now

    def _id_token_expired(self, bundle):
        exp = bundle.get("id_token_expires_at") or 0
        return time.time() >= exp - REFRESH_MARGIN

    def _refresh(self, bundle):
        """Best-effort refresh; returns True when the bundle was renewed."""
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
            DEFAULT_TOKEN_ENDPOINT,
            data=data,
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "User-Agent": cli_user_agent(VIBE_VERSION_FALLBACK),
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                tok = json.loads(resp.read())
        except Exception as ex:
            log(f"token refresh failed: {ex}")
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
            keyring.set_password(OIDC_SERVICE, OIDC_USERNAME, json.dumps(bundle))
        log("id_token refreshed"
            + ("" if self.allow_writeback else " (not written back to keyring)"))
        return True

    def auth_headers(self):
        if self.mode == "apikey":
            return {"Authorization": f"Bearer {self.api_key}"}
        with self.lock:
            self._reload()
            bundle = self.bundle
            if self._id_token_expired(bundle):
                self._refresh(bundle)
            headers = {"Authorization": f"Bearer {bundle['id_token']}"}
            tenant = bundle.get("tenant") or {}
            if tenant.get("organization_id"):
                headers["x-external-organization-id"] = tenant["organization_id"]
            if tenant.get("workspace_id"):
                headers["x-external-workspace-id"] = tenant["workspace_id"]
            return headers


class Attribution:
    """The `metadata` body field the CLI rides on completions.

    Shaped after vibe/core/telemetry/build_metadata.py TelemetryRequestMetadata;
    the backend routes attributed requests to the vibe quota pool instead of
    counting them as third-party API usage.
    """

    def __init__(self, version, user_plan, session_id=None):
        self.version = version
        self.user_plan = user_plan
        self.session_id = session_id or str(uuid.uuid4())
        self.os, self.arch, self.os_version = platform_fields()

    @classmethod
    def build(cls, tokens, version, plan_override, console_origin):
        user_plan = plan_override
        if user_plan is None and tokens is not None and tokens.mode == "oidc":
            user_plan = cls._fetch_plan(tokens, console_origin)
        if user_plan:
            log(f"attribution user_plan: {user_plan}")
        else:
            log("attribution user_plan unavailable; sending without it")
        return cls(version, user_plan)

    @staticmethod
    def _fetch_plan(tokens, console_origin):
        url = console_origin.rstrip("/") + ACCOUNT_CONTEXT_PATH
        req = urllib.request.Request(url, headers=tokens.auth_headers(), method="GET")
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                data = json.loads(resp.read())
        except Exception as ex:
            log(f"account-context fetch failed: {ex}")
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

    def inject(self, path, body):
        """Return `body` with attribution metadata added, when it is a JSON
        chat-completions payload without one; the body otherwise unchanged."""
        if body and "/chat/completions" in path:
            try:
                payload = json.loads(body)
                if isinstance(payload, dict) and "metadata" not in payload:
                    payload["metadata"] = self.metadata()
                    return json.dumps(payload, separators=(",", ":")).encode()
            except (ValueError, UnicodeDecodeError):
                pass
        return body


class ProxyHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"   # close-delimited responses keep SSE simple
    upstream = DEFAULT_UPSTREAM
    tokens = None                   # injected by main()
    attribution = None              # injected by main()
    user_agent = None               # injected by main()

    def _relay(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else None
        if body and self.attribution is not None:
            body = self.attribution.inject(self.path, body)
        base_headers = {k: v for k, v in self.headers.items()
                        if k.lower() not in HOP_HEADERS}
        base_headers["Accept-Encoding"] = "identity"
        if self.user_agent:
            base_headers["User-Agent"] = self.user_agent
        resp = None
        for attempt in (1, 2):
            headers = dict(base_headers)
            headers.update(self.tokens.auth_headers())
            req = urllib.request.Request(
                self.upstream + self.path, data=body, headers=headers,
                method=self.command,
            )
            try:
                resp = urllib.request.urlopen(req, timeout=600)
                break
            except urllib.error.HTTPError as e:
                if e.code == 401 and attempt == 1 and self.tokens.mode == "oidc":
                    try:
                        with self.tokens.lock:
                            if self.tokens._refresh(self.tokens.bundle):
                                continue
                    except Exception as ex:
                        log(f"refresh on 401 failed: {ex}")
                payload = e.read()
                self.send_response(e.code)
                ctype = e.headers.get("Content-Type")
                if ctype:
                    self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                try:
                    self.wfile.write(payload)
                except (BrokenPipeError, ConnectionResetError):
                    pass
                self._log_line(e.code)
                return
            except Exception as e:
                self.send_error(502, str(e))
                return
        if resp is None:
            return
        self.send_response(resp.status)
        for k, v in resp.headers.items():
            if k.lower() in {"transfer-encoding", "content-length", "connection"}:
                continue
            self.send_header(k, v)
        self.end_headers()
        try:
            while True:
                chunk = resp.read(8192)
                if not chunk:
                    break
                self.wfile.write(chunk)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass    # client hung up mid-stream; nothing to relay to
        finally:
            resp.close()
        self._log_line(resp.status)

    def _log_line(self, status):
        log(f"{self.command} {self.path} -> {status}")

    do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = do_OPTIONS = _relay

    def log_message(self, fmt, *args):  # silence the default per-line chatter
        pass


def main():
    ap = argparse.ArgumentParser(description="Proxy with Vibe CLI credentials")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8787)
    ap.add_argument("--auth", choices=("oidc", "apikey"), default="oidc",
                    help="credential source: Vibe CLI OIDC sign-in (default) "
                         "or MISTRAL_API_KEY from the keyring")
    ap.add_argument("--upstream", default=DEFAULT_UPSTREAM,
                    help="base URL to relay requests to (default: %(default)s)")
    ap.add_argument("--console", default=DEFAULT_CONSOLE,
                    help="console origin for account-context plan lookup "
                         "(default: %(default)s)")
    ap.add_argument("--no-writeback", action="store_true",
                    help="do not write refreshed token bundles back to the keyring")
    ap.add_argument("--no-attribution", action="store_true",
                    help="do not inject vibe metadata into chat completions")
    ap.add_argument("--plan", default=None,
                    help="override the attribution user_plan (skips the "
                         "account-context lookup)")
    ap.add_argument("--vibe-version", default=None,
                    help="vibe version stamped into attribution metadata "
                         "(default: autodetect from the installed package)")
    args = ap.parse_args()

    ensure_keyring_or_reexec()
    tokens = TokenManager(args.auth, allow_writeback=not args.no_writeback)
    try:
        tokens.load()
    except (RuntimeError, ValueError) as ex:
        log(str(ex))
        sys.exit(1)

    version = args.vibe_version or detect_vibe_version()
    attribution = None
    if args.no_attribution or args.auth == "apikey":
        if not args.no_attribution:
            log("apikey auth: no vibe attribution injected (billed as API usage)")
    else:
        attribution = Attribution.build(tokens, version, args.plan, args.console)

    ProxyHandler.upstream = args.upstream.rstrip("/")
    ProxyHandler.tokens = tokens
    ProxyHandler.attribution = attribution
    ProxyHandler.user_agent = cli_user_agent(version)
    server = ThreadingHTTPServer((args.host, args.port), ProxyHandler)
    log(f"listening on http://{args.host}:{args.port} -> {ProxyHandler.upstream} "
        f"(auth={args.auth}, attribution={'on' if attribution else 'off'}, "
        f"version={version})")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
