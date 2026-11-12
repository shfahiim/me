# ZCode CLI on Termux (Android ARM64) Installation Guide

Complete guide to installing and running **ZCode CLI** (`zcode-app-cli`) inside any Termux environment on Android ARM64 devices.

---

## ⚡ Quick 1-Command Automated Setup

Paste this into your Termux terminal prompt to run the entire setup automatically:

```bash
pkg update -y && pkg install -y nodejs-lts git && \
npm install -g zcode-app-cli@latest && \
mkdir -p ~/.zcode/cli && \
PREFIX_DIR="$(npm config get prefix)" && \
cp "$PREFIX_DIR/lib/node_modules/zcode-app-cli/setting.example.json" ~/.zcode/cli/setting.json && \
node -e 'require("fs").writeFileSync(process.env.HOME + "/.zcode/credential-secret", require("crypto").randomBytes(32).toString("hex"), { mode: 0o600 })' && \
grep -q "ZCODE_CREDENTIAL_SECRET_FILE" ~/.bashrc 2>/dev/null || echo 'export ZCODE_CREDENTIAL_SECRET_FILE="$HOME/.zcode/credential-secret"' >> ~/.bashrc && \
export ZCODE_CREDENTIAL_SECRET_FILE="$HOME/.zcode/credential-secret" && \
zcode doctor
```

---

## 📖 Step-by-Step Manual Installation

### Step 1: Install Prerequisites
Ensure Node.js (v22+ recommended, LTS is fine) and Git are installed:
```bash
pkg update -y
pkg install -y nodejs-lts git
```

Verify Node.js version (must be >= 22.19):
```bash
node -v
```

---

### Step 2: Install ZCode CLI Globally
Install the latest community distribution of ZCode agent runtime:
```bash
npm install -g zcode-app-cli@latest
```

---

### Step 3: Fix Android SELinux `link()` Error (`setting.json`)
**Why this is needed:** Android's SELinux policy forbids unprivileged apps (like Termux) from executing hard links (`link(2)`), which causes ZCode to fail with:
> `Error: Unable to create ZCode config file ... EACCES: permission denied, link ...`

**Fix:** Pre-create the directory and initialize `setting.json` from the bundled template:
```bash
mkdir -p ~/.zcode/cli
PREFIX_DIR="$(npm config get prefix)"
cp "$PREFIX_DIR/lib/node_modules/zcode-app-cli/setting.example.json" ~/.zcode/cli/setting.json
```

*(Optional) Patch the binary to permanently fallback to `rename()` if `link()` fails:*
```bash
node -e '
const fs = require("fs");
const prefix = require("child_process").execSync("npm config get prefix").toString().trim();
const files = [
  prefix + "/lib/node_modules/zcode-app-cli/bin/zcode.js",
  prefix + "/lib/node_modules/zcode-app-cli/vendor/node_modules/@zcode/tui/dist/index.js"
];
for (const file of files) {
  if (!fs.existsSync(file)) continue;
  let code = fs.readFileSync(file, "utf8");
  if (!code.includes("linkError")) {
    code = code.replace(/await link\(temporaryPath, configPath\);/, 
      "try { await link(temporaryPath, configPath); } catch (linkError) { if (linkError.code === \"EACCES\" || linkError.code === \"EPERM\") { await rename(temporaryPath, configPath); } else { throw linkError; } }");
    fs.writeFileSync(file, code, "utf8");
    console.log("Patched:", file);
  }
}
'
```

---

### Step 4: Fix Credential Storage (Headless Secret Key)
**Why this is needed:** Android does not have a desktop keyring service (GNOME Keyring / D-Bus Secret Service). Without a key, logging in fails with:
> `Login failed: System credential storage is unavailable ... headless servers require Secret Service, ZCODE_CREDENTIAL_SECRET, or a readable ZCODE_CREDENTIAL_SECRET_FILE ...`

**Fix:** Generate a 64-character random encryption key and set the environment variable:
```bash
# 1. Create the secret file with 0600 permissions
mkdir -p ~/.zcode
node -e 'require("fs").writeFileSync(process.env.HOME + "/.zcode/credential-secret", require("crypto").randomBytes(32).toString("hex"), { mode: 0o600 })'

# 2. Add to ~/.bashrc so it persists in all sessions
grep -q "ZCODE_CREDENTIAL_SECRET_FILE" ~/.bashrc 2>/dev/null || echo 'export ZCODE_CREDENTIAL_SECRET_FILE="$HOME/.zcode/credential-secret"' >> ~/.bashrc

# 3. Export for the current session
export ZCODE_CREDENTIAL_SECRET_FILE="$HOME/.zcode/credential-secret"
```

---

### Step 5: Verify the Installation
Check your configuration and platform health:
```bash
zcode doctor
```
Expected output:
```text
zcode doctor
version: 0.17.1
process: zcode-cli
node: v24.x
platform: android/arm64
Configuration:
  user: /data/data/com.termux/files/home/.zcode/cli/setting.json (loaded)
  providers: /data/data/com.termux/files/home/.zcode/v2/provider_config.json
```

---

### Step 6: Log In & Launch

#### Log in with your Z.AI account:
Run in headless/no-browser mode to print the OAuth URL:
```bash
zcode login --no-browser
```
Copy the printed link, open it in your mobile browser, and authorize.

#### Launch the full-screen Terminal UI:
```bash
zcode
```

#### Run a single prompt (CLI headless mode):
```bash
zcode -p "Hello, write a simple Python script"
```
Or with a specific model:
```bash
zcode --model account:zai-individual-coding-plan/GLM-5.3-Flash --effort high -p "Explain this project"
```

---

## 🛠️ Summary of Android / Termux Specific Pitfalls

| Issue | Cause | Solution |
| :--- | :--- | :--- |
| `EACCES: permission denied, link ...` | Android SELinux blocks `link(2)` hard-links in `/data/data` | Pre-copy `setting.example.json` to `~/.zcode/cli/setting.json` |
| `System credential storage is unavailable` | Android lacks D-Bus Secret Service / GNOME Keyring | Set `ZCODE_CREDENTIAL_SECRET_FILE="$HOME/.zcode/credential-secret"` with 64 random bytes |
| Browser not opening during `/login` | Termux does not have default X11/Wayland browser hooks | Use `zcode login --no-browser` and copy the URL into your phone's browser |
