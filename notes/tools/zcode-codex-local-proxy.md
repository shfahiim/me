# Running ZCode with a Local Codex OAuth Proxy (`zcode-codex`)

## What it is

A local proxy setup that lets ZCode talk to an OpenAI Codex OAuth session over a standard local OpenAI-compatible endpoint (`http://127.0.0.1:8317/v1`), managed by a `systemd --user` service and launched with a `zcode-codex` wrapper script.

## Why it matters

ZCode's custom OpenAI provider expects an API key and a `/v1` base URL, whereas a Codex subscription authenticates via OAuth tokens. Running a local proxy (`cli-proxy-api` from Router-For.ME / CLIProxyAPI) bridges OAuth credentials to a local `127.0.0.1` OpenAI endpoint without exposing your credentials to external servers.

## Key idea

1. Run `cli-proxy-api` bound strictly to `127.0.0.1:8317` under `systemd --user` with `UMask=0077`.
2. Protect the local endpoint with a random bearer key in `config.yaml` and store OAuth tokens in a `0700` directory.
3. Use a `zcode-codex` launcher script that ensures OAuth login exists, starts the service if needed, waits for `/v1/models` to respond, and then launches `zcode`.
4. Point ZCode's `openai` provider `baseUrl` at `http://127.0.0.1:8317/v1` with that local proxy key.

## Setup

### 1. Proxy config (`~/.config/zcode-codex-proxy/config.yaml`)

Generate a local-only API key first:

```bash
openssl rand -hex 32
```

Create `~/.config/zcode-codex-proxy/config.yaml` with `chmod 600`:

```yaml
config-version: 8
server:
  host: "127.0.0.1"
  port: 8317
access:
  api-keys:
    - "<LOCAL_PROXY_API_KEY>"
oauth:
  auth-dir: "/path/to/home/.config/zcode-codex-proxy/auth"
```

*(Replace `/path/to/home` with your `$HOME` path, and restrict the directory with `chmod 700 ~/.config/zcode-codex-proxy`.)*

### 2. Systemd user service (`~/.config/systemd/user/zcode-codex-proxy.service`)

Using `%h` lets systemd resolve your home directory automatically:

```ini
[Unit]
Description=Local Codex proxy for ZCode

[Service]
ExecStart=%h/.local/opt/zcode-codex-proxy/cli-proxy-api --config %h/.config/zcode-codex-proxy/config.yaml
Restart=on-failure
RestartSec=3
UMask=0077
```

Enable and reload systemd:

```bash
systemctl --user daemon-reload
systemctl --user enable --now zcode-codex-proxy.service
```

### 3. Launcher script (`~/.local/bin/zcode-codex`)

```bash
#!/usr/bin/env bash
set -euo pipefail
umask 077

config_dir="$HOME/.config/zcode-codex-proxy"
config="$config_dir/config.yaml"
proxy="$HOME/.local/opt/zcode-codex-proxy/cli-proxy-api"
service=zcode-codex-proxy.service

if [[ ! -x "$proxy" || ! -r "$config" ]]; then
    printf 'The ZCode Codex proxy installation is missing.\n' >&2
    exit 1
fi

zcode=$(command -v zcode) || {
    printf 'ZCode was not found on PATH.\n' >&2
    exit 1
}

# Serialize login and startup if two terminals launch ZCode at once.
exec 9>"$config_dir/launcher.lock"
flock 9

shopt -s nullglob
credentials=("$config_dir"/auth/codex-*.json)
if [[ ${1-} == --login ]]; then
    "$proxy" --config "$config" --codex-login 9>&-
    shift
elif (( ${#credentials[@]} == 0 )); then
    "$proxy" --config "$config" --codex-login 9>&-
fi

proxy_ready() {
    python3 - "$config" <<'PY'
import json
import re
import sys
from pathlib import Path
from urllib.request import Request, urlopen

config = Path(sys.argv[1]).read_text()
key = re.search(r'^    - "([a-f0-9]+)"$', config, re.MULTILINE)
if not key:
    sys.exit(1)

request = Request(
    "http://127.0.0.1:8317/v1/models",
    headers={"Authorization": f"Bearer {key[1]}"},
)
try:
    with urlopen(request, timeout=1) as response:
        models = json.load(response)["data"]
except (OSError, ValueError, KeyError):
    sys.exit(1)
sys.exit(0 if models else 1)
PY
}

if ! proxy_ready; then
    systemctl --user start "$service"
    for attempt in {1..30}; do
        if proxy_ready; then
            break
        fi
        sleep 0.5
    done
    if ! proxy_ready; then
        printf 'The proxy has no available models. Check journalctl --user -u %s or renew sign-in with zcode-codex --login.\n' "$service" >&2
        exit 1
    fi
fi

# Refresh Wayland/X11 authority for long-running terminals if needed.
if [[ -n ${DISPLAY-} && ! -r ${XAUTHORITY-} ]]; then
    desktop_auth=$(systemctl --user show-environment | sed -n 's/^XAUTHORITY=//p')
    if [[ -r "$desktop_auth" ]]; then
        export XAUTHORITY="$desktop_auth"
    fi
fi

nohup "$zcode" "$@" </dev/null >>"$config_dir/zcode.log" 2>&1 9>&- &
```

Make it executable:

```bash
chmod +x ~/.local/bin/zcode-codex
```

### 4. ZCode provider configuration (`~/.zcode/v2/provider_config.json`)

Point the `openai` provider rule to the local proxy:

```json
{
  "providerId": "openai",
  "templateId": "openai",
  "providerName": "OpenAI",
  "enabled": true,
  "config": {
    "group": "standard-personal",
    "access": {
      "type": "api-key",
      "apiKey": "<LOCAL_PROXY_API_KEY>"
    },
    "api": {
      "baseUrl": "http://127.0.0.1:8317/v1"
    }
  }
}
```

## Pitfalls

- **Never bind to `0.0.0.0`:** Always keep `host: "127.0.0.1"` so the local OAuth proxy is unreachable from the network.
- **Keep `auth/` private:** Ensure `~/.config/zcode-codex-proxy` and `auth/` are `0700` and never committed to git.
- **Expired OAuth session:** If `proxy_ready` fails with no models, renew sign-in via `zcode-codex --login`.

## Related

- [`zcode-mistral-compatibility-proxy.md`](./zcode-mistral-compatibility-proxy.md)
- [`zcode-termux-install.md`](./zcode-termux-install.md)
