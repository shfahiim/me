#!/usr/bin/env python3
"""ask.py - one-shot prompts through vibe_proxy.py.

    ./ask.py -m "hi"
    ./ask.py -m "explain this" --model mistral-small-latest
    ./ask.py -m "count to 5" --stream
    ./ask.py -m "hi" --raw          # full JSON response

Starts vibe_proxy on 127.0.0.1:8787 if it is not already running
(log: /tmp/vibe_proxy.log).
"""
import argparse
import json
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

PROXY_SCRIPT = Path(__file__).resolve().parent / "vibe_proxy.py"
# Dedicated port: a manually started proxy on 8787 (e.g. --auth apikey) would
# otherwise be reused, and apikey mode bills as API usage.
DEFAULT_PORT = 8790
DEFAULT_MODEL = "mistral-vibe-cli-latest"


def base_url(port):
    return f"http://127.0.0.1:{port}"


def proxy_alive(port):
    try:
        with urllib.request.urlopen(f"{base_url(port)}/v1/models", timeout=3):
            return True
    except Exception:
        return False


def ensure_proxy(port):
    if proxy_alive(port):
        return
    if not PROXY_SCRIPT.exists():
        sys.exit(f"proxy script not found: {PROXY_SCRIPT}")
    log = open("/tmp/vibe_proxy.log", "ab")
    subprocess.Popen(
        [sys.executable, str(PROXY_SCRIPT), "--port", str(port)],
        stdout=log, stderr=log,
        start_new_session=True,
    )
    for _ in range(30):
        time.sleep(0.5)
        if proxy_alive(port):
            return
    sys.exit("proxy did not come up; see /tmp/vibe_proxy.log")


def send(base, model, messages, stream, max_tokens):
    payload = {
        "model": model,
        "messages": messages,
        "max_tokens": max_tokens,
        "stream": stream,
    }
    if stream:
        payload["stream_options"] = {"include_usage": True}
    req = urllib.request.Request(
        f"{base}/v1/chat/completions",
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    return urllib.request.urlopen(req, timeout=300)


def read_stream(resp):
    for raw in resp:
        line = raw.decode("utf-8", "replace").strip()
        if not line.startswith("data: "):
            continue
        data = line[6:]
        if data == "[DONE]":
            break
        chunk = json.loads(data)
        for choice in chunk.get("choices", []):
            delta = choice.get("delta") or {}
            if delta.get("content"):
                print(delta["content"], end="", flush=True)
    print()


def read_plain(resp, raw):
    body = json.loads(resp.read())
    if raw:
        print(json.dumps(body, indent=2))
        return
    try:
        print(body["choices"][0]["message"]["content"])
    except (KeyError, IndexError):
        print(json.dumps(body, indent=2))


def main():
    ap = argparse.ArgumentParser(description="One-shot prompt via vibe_proxy")
    ap.add_argument("-m", "--message", required=True, help="the prompt to send")
    ap.add_argument("--model", default=DEFAULT_MODEL)
    ap.add_argument("--system", default=None, help="optional system prompt")
    ap.add_argument("-c", "--continue-chat", action="store_true",
                    help="continue the previous conversation from ~/.ask_history")
    ap.add_argument("--stream", action="store_true")
    ap.add_argument("--max-tokens", type=int, default=1024)
    ap.add_argument("--port", type=int, default=DEFAULT_PORT)
    ap.add_argument("--raw", action="store_true", help="print the full JSON response")
    args = ap.parse_args()

    ensure_proxy(args.port)
    base = base_url(args.port)

    messages = []
    history_file = Path.home() / ".ask_history"
    if args.continue_chat and history_file.exists():
        messages = json.loads(history_file.read_text())
    if args.system and not any(m.get("role") == "system" for m in messages):
        messages.insert(0, {"role": "system", "content": args.system})
    messages.append({"role": "user", "content": args.message})

    try:
        resp = send(base, args.model, messages, args.stream, args.max_tokens)
        if args.stream:
            read_stream(resp)
            reply = None
        else:
            if args.raw:
                read_plain(resp, raw=True)
                reply = None
            else:
                body = json.loads(resp.read())
                reply = body["choices"][0]["message"]["content"]
                print(reply)
    except urllib.error.HTTPError as e:
        print(e.read().decode("utf-8", "replace"))
        sys.exit(1)

    if reply is not None:
        messages.append({"role": "assistant", "content": reply})
        history_file.write_text(json.dumps(messages))


if __name__ == "__main__":
    main()
