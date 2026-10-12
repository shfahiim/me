# Xiaomi HyperOS Thermal Throttling Internals

## What it is

HyperOS is Android plus a layer of Xiaomi proprietary services. The performance/throttling logic lives in a few places:

- `mi_thermald` (`/vendor/bin/mi_thermald`) — the main knob turner. Polls temperature sensors and hard-caps CPU/GPU/charging/brightness/modem.
- Thermal profile configs in `/odm/etc/thermal-*.conf`, `/vendor/etc/`, `/system/etc/`. AES-128-CBC encrypted, key **and** IV are both the literal ASCII string `thermalopenssl.h`, PKCS#7 padding.
- The framework picks a profile (sconfig 0-700+) via `/sys/class/thermal/thermal_message/sconfig`.
- `com.miui.powerkeeper` — per-app power policies; historically contained a benchmark package list (Geekbench caught Xiaomi throttling benchmarks **by package/binary name** in 2020).
- `com.xiaomi.joyose` — cloud-controlled per-app/game performance profiles downloaded from Xiaomi servers.

The reverse engineering is already done publicly: [`Inventor365/mi-thermal-tools`](https://github.com/Inventor365/mi-thermal-tools) (deep-dive on POCO F6 / Redmi Turbo 3, codename Peridot, SM8635) and [`adithya2306/mi-thermal-crypt`](https://github.com/adithya2306/mi-thermal-crypt) (small C decrypt/encrypt tool).

## Why it matters

It answers "why does my phone feel slow but benchmark well" with data, and gives you the exact file to edit if you want to change the throttling yourself.

Key numbers from the Peridot dump:

| Profile (sconfig) | Trigger | What it does |
|---|---|---|
| 0 `thermal-normal` | 37°C | Daily default. Prime core steps 2.57 GHz → 633 MHz by 48°C |
| 6 `thermal-nolimits` | 51°C | **Benchmark profile: uncapped CPU, explicitly for AnTuTu/Geekbench** |
| 50 `thermal-per-normal` | 45°C | HyperOS "Performance Mode" toggle (just raises the trip point) |
| 19/20/26 (games) | 46-48°C | PUBG/CoD, Genshin, 120Hz titles |
| `thermal-boost` | - | Unlocks full 16A / 90W charging |

## Key idea

Xiaomi ships ~20 scenario profiles and picks **conservative skin-temperature limits for daily use, and the unconstrained profile for benchmarks** — the opposite of planned obsolescence. The "skin temp" is a weighted average of 7 thermistors plus a compensation constant, not a real surface sensor. No age-based slowdown mechanism exists in any of this research; the remote-behavior-change vector is OTA-shipped conf updates + joyose cloud profiles.

## Example

Decrypt, edit, re-encrypt a thermal config (mi_thermald refuses plaintext):

```bash
./mi-thermal-crypt -d -i thermal-normal.conf -o stock.conf    # AES key/IV: "thermalopenssl.h"
# edit stock.conf: raise [SS-CPU7] trig/clr points like Performance Mode does
./mi-thermal-crypt -e -i stock.conf -o thermal-normal.conf
```

Useful extras found in the daemon code:

- Empty file at `/vendor/etc/thermal-decrypt` → daemon loads plaintext configs (bypass).
- `./mi-thermal-editor analyze thermal-mgame.conf` prints every trip point + frequency cap as a table.
- India SKUs ship a separate `thermal-india-*` profile set tuned for higher ambient temps.

## Pitfalls

- The documented numbers are **device-specific** (Peridot / SM8635). Other models ship different thresholds — pull your own ROM before editing.
- `cevente/mi_thermald_re` (full Ghidra RE of the daemon, built for sapphire) is now dead on GitHub — 404, only search-cache snippets survive. Treat it as unverified.
- Battery charging is a PID loop (`algo_type sic`, `thermal_fcc_override`): 15.6A → 0.3A steps as the battery warms. Don't touch it casually.
- Editing requires root (Magisk/KernelSU module or `adb-inject` with remount + SELinux context restore).

## Related

- `battery_logger.sh` on Desktop — homegrown battery logging, pairs well with verifying throttling behavior.
