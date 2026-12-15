# Shelly Cloud DIY — Home Assistant integration

<img src="https://raw.githubusercontent.com/notDIRK/shelly-cloud-diy-ha/main/images/icon.png" alt="Shelly Cloud DIY" width="128">

[![hacs_badge](https://img.shields.io/badge/HACS-Default-41BDF5.svg)](https://github.com/hacs/integration)
[![GitHub Release](https://img.shields.io/github/v/release/notDIRK/shelly-cloud-diy-ha)](https://github.com/notDIRK/shelly-cloud-diy-ha/releases)

> 🇩🇪 **Deutsch** · 🇬🇧 **English (you are here)** — [`README.de.md`](README.de.md) is the German mirror of this page.

**Shelly Cloud DIY** connects Home Assistant to your Shelly fleet through the
self-service **Cloud Control API** — reaching the devices a local-only
integration can never see (shared devices, remote sites, the Shelly BLU family
behind a gateway), while keeping your switching **local-first**: the cloud is an
overlay, never in the control path.

Available in the Home Assistant **Marketplace** (HA 2026.11+) and the
**[HACS default store](https://hacs.xyz)** (older HA) — just search for
*Shelly Cloud DIY*, no custom-repository URL needed.

---

## Why this integration

The official Home Assistant Shelly integration is excellent — and **you should
keep using it** for the devices on your LAN. It is sub-second fast and works
when the internet is down. Shelly Cloud DIY does **not** replace it. It fills
the gaps the LAN integration cannot reach:

### No gatekeeping — start in 2 minutes

**You can set this up yourself, right now, without asking anyone for
permission.** Open the Shelly app, copy your cloud `auth_key`, paste it into
Home Assistant — done in about two minutes. There is no application form, no
support email, no approval queue, no waiting on a vendor's "yes". You own your
access.

That matters because the *other* cloud route — the **Integrator API** used by
`engesin/shelly-integrator-ha` — needs a token that **Shelly gates**. In
Shelly's own words, *"licenses for personal use are not provided"*, so a private
user must apply and **depend on Shelly's goodwill** — and may simply be refused.
This project never puts you in that position.

| | This project | Integrator-API route |
|---|---|---|
| **Auth** | `auth_key` you generate yourself (M1) / OAuth (M2) | Integrator API token, **gated by Shelly** |
| **Getting access** | **Self-serve, now** — copy & paste in ~2 min | **Ask, then hope** — apply, no private-use licences |

- **Shared devices.** Cloud Control API can see devices that other Shelly users
  have shared into your account — something a LAN integration structurally
  cannot do. (Verified empirically against a real ECOWITT WS90 weather station
  shared from another person's account.)
- **Remote / cloud-only devices.** Devices at another site, or any device that
  is only reachable through the cloud, become visible in Home Assistant.
- **Self-service access — no gatekeeper.** You generate an `auth_key` yourself
  in the Shelly app in seconds (OAuth is the Milestone 2 path; either way it is
  self-service). No gated Integrator-API token, no application form, no support
  email, no approval queue. Your access never hinges on a vendor's discretionary
  "yes" to a private user.

> **Local-first, cloud-optional.** For locally-controlled devices, keep the
> native local `shelly` integration — it is faster and offline-resilient. This
> integration adds cloud-only and shared devices, remote visibility, and
> migration tooling on top. The cloud is an **overlay for visibility**, never a
> dependency for turning your lights on. Entity creation is **opt-in**, so you
> don't get duplicate control entities for devices you already manage locally.

### A concrete example: a shared weather station

Imagine a neighbour or family member owns an ECOWITT WS90 weather station paired
to *their* Shelly account, and shares it with you in the Shelly app. The local
HA Shelly integration will never see it — the hardware isn't on your LAN and
isn't yours. With Shelly Cloud DIY, that shared station shows up in Home
Assistant as ordinary sensor entities (temperature, wind, rain, UV, …), ready to
drop onto a dashboard or drive automations — without ever touching the owner's
account beyond the share they granted you.

<img src="https://raw.githubusercontent.com/notDIRK/shelly-cloud-diy-ha/main/images/shared-weather-station-ws90.png" alt="Home Assistant dashboard of a shared ECOWITT WS90 weather station: temperature, feels-like and humidity gauges, wind compass, 24h temperature and pressure graph, station battery and voltage, hourly and 5-day forecast, UV and rain sensors" width="760">

*A shared ECOWITT WS90 weather station — paired to someone else's Shelly account — surfaced as native Home Assistant sensor entities via the Cloud Control API.*

### How it compares

Reading down the **Reaches** column is the whole story: everything else on this
list talks either to your LAN or to an API you have to be granted.

| Project | Reaches | Reads state | Switches | Virtual components | Maintained |
|---|---|---|---|---|---|
| **`shelly-cloud-diy-ha`** *(this repo)* | ☁️ your whole account — owned, **shared**, remote, BLU | ✅ | ✅ | ✅ *(opt-in)* | 🔄 active |
| [HA Core — official Shelly](https://www.home-assistant.io/integrations/shelly/) | 🏠 your LAN only | ✅ | ✅ | ✅ | ✅ |
| [`engesin/shelly-integrator-ha`](https://github.com/engesin/shelly-integrator-ha) | ☁️ Integrator API ¹ | ✅ | ✅ | ❌ | ✅ |
| [`StyraHem/ShellyForHASS`](https://github.com/StyraHem/ShellyForHASS) | 🏠 your LAN only | ✅ | ✅ | ❌ | ❌ discontinued |
| [`vincenzosuraci/hassio_shelly_cloud`](https://github.com/vincenzosuraci/hassio_shelly_cloud) | ☁️ user + password | ✅ | ✅ | ❌ | ❌ last push 2019 |
| [HA YAML blueprint (2025)](https://community.home-assistant.io/t/controlling-shelly-cloud-devices-in-home-assistant/928462) | ☁️ `auth_key` | ❌ | ✅ | ❌ | ✅ |

¹ Gated by Shelly: *"licenses for personal use are not provided"* — private
users have to apply and can be refused. This project exists because that door
is closed; the Cloud Control API it uses instead is self-service.

No other maintained integration combines cloud access, state reading,
shared-device support and Gen1 / Gen2 / BLU coverage in one package. That is the
gap this project closes.

**Use the official integration wherever you can.** It is local, faster, and it
keeps working when your internet does not. This one is for the Shellys it
cannot see — and the two run side by side.

---

## Features

| | What it does | Status |
|---|---|---|
| ☁️ **Cloud polling** | Reads device state for every device visible to your Shelly account — owned, shared, remote, and BLE-bridged (Shelly BLU family via a BLU Gateway). | ✅ shipped |
| 🔌 **Opt-in entities** | Switches, lights, covers, sensors, binary sensors, buttons — materialised only for the devices you choose, so you avoid duplicates with the LAN integration. | ✅ shipped |
| 📡 **Offline detection** | A per-device **Reporting** sensor that turns off when a device stops checking in — the signal `cloud.connected` cannot give you (see below). | ✅ shipped |
| ⚡ **Stuck-contact warning** | Warns when a relay reports itself as open while the device's own meter still sees a load — a welded contact (see below). | ✅ shipped |
| 🩺 **Health checks** | Warns when a device runs hot, its Wi-Fi signal is weak, or it is short of memory or storage — from data the poll already returns, at no extra request (see below). | ✅ shipped |
| 🎛️ **Cloud control** | Writes the documented API cannot do at all: virtual components (an irrigation controller's zones, a script's boolean, a number, a text, a dropdown), starting and stopping scripts, and setting a BLU TRV's target temperature. Off by default, rides an **unsupported** channel, and works only on devices your account owns (see below). | 🧪 opt-in |
| 📜 **Script state** | Whether each of a device's scripts is running — the one way to notice a script that died on a device you can only reach through the cloud. No opt-in needed; starting and stopping one does need cloud control. | ✅ shipped |
| 🌡️ **BLU TRV valves** | Thermostatic valves behind a BLU Gateway Gen3 become climate entities — room temperature, setpoint, valve position, battery — under the names you gave them in the Shelly app. A diagnostic *Calibration* sensor flags a valve whose motor calibration failed (`not_calibrated`). Changing the setpoint, and starting a calibration with the *Calibrate* button, needs cloud control (see below). | ✅ shipped |
| 🌡️ **Gen1 Shelly TRV** | A Gen1 valve (`SHTRV-01`) becomes a **read-only** climate entity with room temperature and setpoint, plus sensors for valve position, battery and open window. The setpoint cannot be changed from Home Assistant: this integration has no write path to a Gen1 valve. | 🧪 unconfirmed |
| 📶 **BLU gateway signal** | The signal the bridging gateway reports for a Bluetooth device — the only signal figure a BLU sensor has, with the gateway's id as an attribute. | ✅ shipped |
| 🆙 **Firmware update flag** | Tells you a Gen2+ device has an update waiting, with the offered version. Also on sleeping battery devices, and it survives a Home Assistant restart (verified on an H&T Gen3, [#32](https://github.com/notDIRK/shelly-cloud-diy-ha/issues/32)) — the built-in integration loses it on restart. A flag, not an installer. | ✅ shipped |
| 🏷️ **BLU firmware version** | The firmware a Bluetooth device runs, as a diagnostic sensor — the only firmware figure a BLU device has. | ✅ shipped |
| 📈 **Energy history import** | Imports historical energy data into Home Assistant long-term statistics. | ✅ shipped |
| ⚙️ **Config + options flow** | Paste your `auth_key`; tune the poll interval and per-device enablement later. | ✅ shipped |
| 🌍 **Localised UI** | English and German translations for every user-visible string. | ✅ shipped |
| 🎨 **Brand icon** | Ships its own brand icon (HA 2026.3+). | ✅ shipped |
| 🗺️ **Fleet-Map** | Read-only overlay matching cloud devices to their local twins by MAC. | 🧪 beta |
| 🔁 **Replace device** | Transplant a dead Shelly's HA identity onto a new unit of the same model. | 🧪 beta |
| 🧹 **Account cleanup** | Find (and opt-in remove) HA devices whose Shelly hardware is no longer in your account — sold, reset, or deleted. | 🧪 beta |

It runs **alongside** Shelly Cloud and the Shelly app — it does not take over or
lock out other clients — and **does not require** Home Assistant to be exposed to
the public internet.

### Knowing when a device dies

Every device gets a **Reporting** binary sensor (diagnostic category). It turns
off when the device stops checking in with Shelly Cloud — which is what a power
cut looks like from the cloud's side.

To be clear about what this does and does not buy you: for a device Home
Assistant can reach on your LAN, the native integration already notices when it
goes away, and probably sooner. The cloud view earns its keep for devices Home
Assistant has **no local path to at all** — a shared device, a second site, a
BLU sensor behind someone else's gateway — where there is otherwise no liveness
signal whatsoever. It is not a way to survive your own outage: if your network
is down, Home Assistant cannot reach the cloud either, and the sensor says so by
going unavailable rather than guessing.

It exists because the obvious signals do not work. Measured against a live
64-device account:

- `cloud.connected` still read **connected** thirteen minutes after a device was
  physically unplugged, and read connected for *every* device on the account —
  including ones silent for hours. It is a transport flag the cloud caches, not
  a liveness signal. (The separate `Cloud` sensor still exposes it, disabled by
  default, for anyone who wants the raw value.)
- Devices do eventually vanish from the cloud's fleet listing, but that took up
  to ten minutes, and the listing also omits healthy devices at random.

So the verdict is based on the one thing the cloud cannot fake — the device
having pushed a new snapshot — timed on Home Assistant's own clock.

**The window is per device, and adapts.** Normal cadences differ by orders of
magnitude: a metering plug reports every 60 s, an idle Plus RGBW PM went 29
minutes between reports, a BLE beacon three days — all perfectly healthy. So the
configured value (Options → *Report a device as offline after*, default 30 min)
is a **base**: a device that is naturally quieter earns a wider window on its
own, battery and BLE devices get their own, and until a device's cadence is
known it gets an hour of grace. Lowering the setting therefore speeds up
detection on devices that report continuously — a freezer's metering plug, say —
without turning your quiet devices into false alarms.

If polling itself breaks (cloud outage, rejected `auth_key`), the sensor goes
**unavailable** rather than reporting your whole fleet as dead.

### Knowing when a relay stops switching off

A switching Shelly reports what it *commanded* and what it *measures* in the
same payload. When the relay says open while the meter still sees a load, the
contact has welded shut — the actuator keeps accepting commands and keeps
reporting *off*, but the load never actually switches off. Anything built on
switching it off (an automation, a schedule, a motion sensor) silently stops
working, and nothing in Home Assistant says so.

Every switching channel that meters its own output therefore gets a **Relay
fault** binary sensor (diagnostic, `problem` class), and a repair notification
appears when one trips. The measured wattage rides along as an attribute,
because that number is the whole argument.

This was built against a unit that actually failed this way — a Shelly 1PM Mini
Gen3 reporting `output: false` and 85.2 W at the same time, for as long as it
was watched, with the lamp visibly on and unswitchable from software. Two things
that run taught, both of which are in the detector:

- **The moment right after a command lies.** One switch-off produced a reading
  of 0 W for about 45 seconds while the load was demonstrably still running. So
  the disagreement has to persist — five check-ins *and* two minutes — before
  anything is said, and a single agreeing reading does **not** retract a
  standing warning. Clearing needs five quiet minutes.
- **The energy counter is too coarse to help.** It stood still for 80 seconds
  and then jumped by 1.0 Wh at once. It is not part of the verdict.

Counted are the device's own check-ins, not our polls: a device that freezes
keeps re-serving its last payload, and counting polls would let one stale
snapshot be repeated into an accusation. A warning already raised is kept when a
device goes quiet — a welded contact does not unweld because the device dropped
off the cloud.

Deliberately conservative: anything under 5 W is ignored (snubbers, LED drivers
and meter noise all put a trickle on an open contact), clamp-metering devices
are never judged because their measurement has no defined relationship to any
contact next to it, and Gen1 roller-shutter devices are skipped entirely — there
"relay off, power flowing" is just a moving shutter. If a Shelly of yours sits in
a two-way circuit, where the other switch can push current through the meter
while the relay is genuinely open, switch the detector off in the options.


### Knowing when a device is unwell

Every poll already returns each device's Wi-Fi signal, the temperature its
components report about themselves, how much memory and storage it has left,
whether a restart is still pending and whether any component is reporting an
error of its own. Until v0.11.0 none of that was interpreted — it sat in the
payload and went nowhere.

It is interpreted now, as **one repair card for the whole account** rather than
one per device, and it costs **no extra request** to Shelly Cloud: the data was
already on its way.

| Check | Warning | Error |
|---|---|---|
| Wi-Fi signal | -70 dBm | -85 dBm |
| Component temperature | 70 °C | 85 °C |
| Free memory / storage | under 20 % | under 10 % |
| Restart still pending | — | yes |
| A component reporting its own error | — | yes |

The thresholds were set against a real 64-device account rather than picked in
the abstract, and on that account the check reports 19 findings across 14 of the
64 — neither silent nor a wall of noise. A finding must survive three of the
device's own check-ins *and* five minutes before it is mentioned, so a device
briefly warm after a firmware flash never raises a card.

Three deliberate limits, because a health check that cries wolf is worse than
none:

- **Only a component's own heat counts.** An external probe on a Shelly Add-on
  does not: a sensor in a boiler flow pipe or a sauna is hot by design, and the
  data offers no way to tell that apart from an overheating device. A *broken*
  probe is still reported, through the component-error check.
- **Bluetooth (BLU) devices are judged on the one figure they have** — the
  signal their gateway reports for them. They carry none of the other fields,
  and "unknown" must never be read as "unhealthy".
- **Gen1 devices are not judged at all.** No Gen1 payload was available to
  verify a threshold against, and a check nobody can verify is worse than no
  check.

**Pending firmware updates are a finding only if you switch that on.** On a
typical account most devices have one; a card that is permanently lit is a card
you stop reading, including on the day it reports a device cooking at 85 °C.

Alongside the card, four diagnostic entities surface readings that were in the
data all along and went nowhere:

- **Wi-Fi signal** on every Gen2+ device.
- **Gateway signal** on every Bluetooth (BLU) device — how well the bridging
  gateway hears it. Named after the gateway on purpose: a BLU sensor has no
  radio figure of its own, so a poor reading may mean the gateway is in the
  wrong place rather than the sensor.
- **Firmware update**, a flag on every Gen2+ device that reports one, with the
  offered version as an attribute. It is a flag, not an installer — flashing
  firmware stays with the local integration.
- **Firmware version** on every Bluetooth (BLU) device that reports one — the
  counterpart to the flag above for devices that have no update block. It is
  how a sensor still running a release candidate stands out from its siblings.

Device diagnostics also carry a *coverage* section naming the parts of a
device's payload that still produce no entity, so a gap turns up in a bug report
instead of waiting for someone to notice it.

The whole check has an off switch in the options.

### Switching what the documented API cannot switch *(opt-in, unsupported)*

Some things a Shelly can do have no route in the documented Cloud Control API.
An irrigation controller's zones, the boolean a script exposes, a setpoint kept
in a virtual number, a mode kept in a virtual dropdown — these are *virtual
components*: the cloud will happily tell you their state, and offers no way to
change it. A script is the same story: the cloud reports whether it runs and
has no route to start it. Every documented route answers "no such route" — measured, with a
known-good call answering something else, so it really is absence and not a
wrong parameter.

There is another way, and it is worth being blunt about what it is. Shelly's own
app talks to devices over a cloud WebSocket relay that carries a device's own
RPC, and that relay does accept the write. It is **undocumented**, and Shelly
support stated on 2026-07-27 that undocumented endpoints are not part of the
supported API. It can change or disappear without notice.

So it is **off by default**, and switching it on is a decision with a price
tag:

- It needs your **Shelly account sign-in**, because the relay accepts an account
  token and not the Authorization cloud key. The password is used once to sign
  in and is **never stored** — only the resulting token is, in the same place
  the cloud key lives, and switching the option off again deletes it.
- It opens a **second connection** to Shelly Cloud, used for commands only. Your
  device state still comes from the ordinary poll, so nothing that already works
  changes behaviour.
- It works **only on devices your account owns**. Shelly's relay refuses to
  route to a device that was shared with you, and there is no way around that
  from here. Every device that carries such a component is asked once per
  session — not on every poll — and the answer, owned or not routable or "could
  not tell", is in the integration's diagnostics, so *"why has my device no
  switch"* is answerable from a bug report.

**The new switch appears next to the existing read-only sensor, not instead of
it.** That redundancy is deliberate: replacing the sensor would silently break
every automation and dashboard card already pointing at it, and "silently stops
working" is the exact failure this feature is designed against.

**A command that fails, fails loudly.** If the zone did not switch, you get an
error in the UI and in the automation trace — never a quiet success. The state
you see afterwards comes from the next poll rather than from an optimistic
guess, because an optimistic guess is precisely what would hide a valve that
accepted the command and did not move. If the channel itself is down, the switch
says so by going **unavailable**, rather than looking operable and throwing on
every press.

Turn it on under *Settings → Devices & services → Shelly Cloud DIY → Configure*.

---

## Requirements

- A Shelly Cloud account with at least one device paired to it.
- Home Assistant **2025.11** or newer.
- Outbound HTTPS reachability from Home Assistant to `*.shelly.cloud` (standard).
- No inbound internet reachability needed on the Home Assistant side.

---

## Installation (Marketplace / HACS)

The integration is in the **HACS default catalog**. Since Home Assistant 2026.11
that catalog is built into Home Assistant as the **Marketplace**; on older
versions you install it through HACS. Either way, no custom-repository URL is
needed.

<!-- ha-marketplace:exclude-start -->
### Home Assistant 2026.11 and newer — Marketplace

[![Open your Home Assistant instance and open a repository in the Marketplace.](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=notDIRK&repository=shelly-cloud-diy-ha&category=integration)

1. Go to **Settings** → **Marketplace** (administrators only).
2. Search for **Shelly Cloud DIY** and open it.
3. Select **Install**. If Home Assistant needs a restart, it tells you with a
   repair that can do the restart for you.
4. Continue with *Getting your credentials* and *Setup* below.

A separate HACS installation is no longer possible on 2026.11. If you had HACS
before, the update migrated your installed integrations to the Marketplace
automatically — this one included — and it keeps receiving updates there.

### Home Assistant 2025.11 – 2026.10 — HACS

[![Open your Home Assistant instance and open a repository inside the Home Assistant Community Store.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=notDIRK&repository=shelly-cloud-diy-ha&category=integration)

1. Open **HACS** in Home Assistant.
2. Search for **Shelly Cloud DIY**.
3. Click **Download** and pick the latest version.
4. Restart Home Assistant.
5. Continue with *Getting your credentials* and *Setup* below.
<!-- ha-marketplace:exclude-end -->

> 🧪 **Want a pre-release?** Some features ship in beta releases first (the
> Fleet-Map and Replace-device features started as `0.5.0-beta…`). Beta
> features are **opt-in**; the stable line keeps working unchanged if you stay
> on a non-beta version.
> - **Marketplace:** Settings → Devices & services → Marketplace → open the
>   *Shelly Cloud DIY* device, enable its disabled-by-default **Pre-release**
>   entity, then turn that switch on.
> - **HACS:** open the integration's three-dot menu → **Redownload** → enable
>   **Show beta versions**, then pick the latest `…-beta` build.

### Upgrading from the custom repository

If you previously added this integration as a HACS *custom repository* (under the
old `notDIRK/shelly-integrator-ha` URL), moving to the default-store entry is
safe — the integration **domain stays `shelly_cloud_diy`**, so your config entry,
entities (and therefore your dashboards) are preserved. On Home Assistant 2026.11
and newer the Marketplace carries custom repositories over as they are, so the
notes below are written for HACS. Notes from a real migration:

- **HACS removes the redundant custom-repository entry automatically** once the
  repo is served from the default store. If your custom entry "disappears on its
  own", that is expected — not a bug.
- When HACS asks during removal whether to **also remove the configuration**,
  **decline it**. That option deletes the Home Assistant config entry (devices,
  area assignments, entity IDs). Remove only the downloaded code; keep the config
  entry.
- **Order matters:** re-download from the default store **first**, then restart
  Home Assistant. Removing the files leaves the integration running in memory (it
  looks fine), so restarting in that state briefly marks all entities
  `unavailable`.
- The harmless log line *"custom integration shelly_cloud_diy which has not been
  tested by Home Assistant"* is normal for any `custom_components/` integration
  and is not an error.

### Updating

**Marketplace (HA 2026.11+):** a new version shows up as an update for
*Shelly Cloud DIY* under **Settings** → **Updates**, next to Home Assistant's
own updates. Install it there, then restart when the repair asks you to. A new
release can take **several hours** to appear after I publish it — the catalog
is regenerated every 4 hours and the Marketplace reads it every 6.

**HACS (HA 2025.11 – 2026.10):** when HACS shows a new version:

1. In **HACS**, open **Shelly Cloud DIY** → three-dot menu → **Redownload** and
   pick the latest version.
2. **Restart Home Assistant** (Settings → System → Restart).

The restart is the easy-to-forget step. New entities from a release — for
example a sensor for a newly supported device — **only appear after the
restart**, so a missing entity right after updating is almost always "updated,
but Home Assistant has not been restarted yet" rather than a bug. If an
entity is still missing after the restart, reloading the integration (Settings →
Devices & Services → Shelly Cloud DIY → ⋮ → Reload) forces a fresh cloud poll.

---

## Getting your credentials

The Cloud Control API is self-service. You do not need to contact Shelly, file a
form, or wait for approval.

1. Open the **Shelly Smart Control app**.
2. Go to **Settings → Access and permissions**. Depending on the app version
   that section sits under *Home* or under *User settings*; the section name is
   the reliable part.
3. Tap **Get key**.
4. You receive two values: an **`auth_key`** (a long opaque string) and a
   **server URI** (e.g. `shelly-42-eu.shelly.cloud`).
5. Both values are pasted into the Home Assistant config flow during setup.

> 🔐 **Security** — The `auth_key` grants control of every device visible to your
> Shelly Cloud account (including devices shared with you). Treat it like a
> password. To rotate it, change your Shelly account password in the App — the
> old key invalidates server-side and a new one is generated.

You are installing code from a stranger and handing it an account-wide
credential, so **[what this integration does with your auth key](docs/AUTH_KEY.md)**
spells out where the key travels, where it is stored, where it never goes, and
how to verify every one of those claims yourself in about two minutes — with
commands you type, not a script I wrote. It also names the parts I am not happy
about, because a page that only listed good news would not be worth reading.

---

## Setup

1. Home Assistant → **Settings → Devices & Services → Add Integration →
   "Shelly Cloud DIY"**.
2. Paste your `auth_key`.
3. Paste your `server URI` (e.g. `shelly-42-eu.shelly.cloud`).
4. Click **Submit**. Devices are fetched immediately; pick which ones become
   entities.

---

## Rate limits and latency (open communication)

Shelly documents a rate limit of **1 API request per second per account**
([source](https://shelly-api-docs.shelly.cloud/cloud-control-api/)). The
integration respects this budget by consolidating state fetches into a single
`POST /device/all_status` call per poll cycle — one request returns the full
state of every device visible to the account.

| | Current (Milestone 1) | Future (Milestone 2) |
|---|---|---|
| Transport | HTTP polling | WebSocket push |
| State-update latency (p50 / p99) | ~2.5 s / ~5 s | < 100 ms / < 500 ms |
| Outbound traffic (≈ 50-device account) | ≈ 12 KB/s at 5 s poll interval | ~0 bytes steady |
| Commands (switch, dim, cover) | immediate HTTP POST, independent of poll timing | via WebSocket |
| Credentials | `auth_key` + server URI | Shelly email + password (OAuth2) |

The 5-second poll default stays well under the 1 req/s budget while leaving
command headroom. Sensor values (temperature, energy, weather data) feel live;
switch feedback in the UI feels gentle — Milestone 2's WebSocket push closes that
gap. You can tune the poll interval between 3 s and 60 s via the options flow.

Shelly also notes that the HTTP endpoints are *intentionally only lightly
documented* and that parameter formats may change. The integration pins to the v1
endpoint shape and will react to changes if and when they occur — a real
long-term risk worth being aware of.

---

## Troubleshooting

If a device misbehaves — wrong state, a value that won't change, an entity
that doesn't appear — the fastest way to a fix is to attach that device's
**diagnostics** to a bug report.

1. **Settings → Devices & Services → Shelly Cloud DIY**
2. Open the affected device → **⋮ → Download diagnostics**
3. Attach the `.json` file to a [new issue](https://github.com/notDIRK/shelly-cloud-diy-ha/issues/new/choose)

The download is the raw Shelly Cloud status the integration builds entity
state from, so it usually turns guesswork into a precise fix. Your privacy
is respected: device names and network identifiers (name, SSID, IP, MAC) are
redacted automatically, and the file lists exactly what was withheld under
`redacted_keys`. It also includes the integration's coordinator health (last
update success and last error) to speed up diagnosis.

If the question is about the **Reporting** sensor — a device flagged offline
that is demonstrably fine, or one that never flags at all — the same download
answers it directly: the `reporting` block states how long the device has
actually been silent, how much silence it is currently allowed, whether that
allowance is the configured one or a wider one the device earned, and whether
its cadence has been learned yet.

For errors, enabling debug logging for `custom_components.shelly_cloud_diy`
(Settings → Devices & Services → Shelly Cloud DIY → Enable debug logging)
and reproducing the problem adds a useful timeline.

### Most of your devices suddenly went unavailable

If nearly every device of the integration goes unavailable at once while the
integration itself shows no error, check whether Shelly has **moved your account
to a different cloud server**. This has happened to a user
([#71](https://github.com/notDIRK/shelly-cloud-diy-ha/issues/71)): the account
moved from one `shelly-<n>-eu.shelly.cloud` host to another, and the old host
kept answering — but with only a single stale device. The integration keeps
asking the server you entered during setup. There is no documented way to ask
Shelly which server an account lives on, so the integration watches for the
symptom instead: when three quarters of the devices Home Assistant knows for
an entry (all but one on an entry with two to four devices) have not been
reported for **more than an hour** although the connection works,
it raises a repair under Settings → System → Repairs that names the configured
server. With cloud control switched on there is a faster signal too: every
cloud-control token names the account's server, and if that differs from the
configured one the repair appears at once and names both. The repair clears by
itself once the devices report again.

1. Look up your current server address where you got the key (see
   [Getting your credentials](#getting-your-credentials)) and compare it with the
   one shown in the repair (or the one you entered during setup).
2. If it differs, open the repair and select **Repair**. The dialog is
   prefilled with the server Shelly reports (if it reports one), and the key
   field can stay empty to keep your current key — if the new server refuses
   it, enter the key the app shows for that server. The dialog then asks the
   new server **once** for its devices and shows the comparison, for example
   *current server: 1 of 20 known devices reported; new server: 20 of 20
   (23 devices in total)*. Only when the new server reports more of your
   devices is it a plain confirm; otherwise you have to tick "switch anyway",
   and by default nothing changes. On confirm the entry is changed in place:
   devices, entities and your settings on them stay, and the entry reloads.
   If Shelly's 1 request per second limit is hit, the dialog says so — wait a
   minute and try again. Settings → Devices & Services → **Shelly Cloud DIY** →
   ⋮ → **Reconfigure** changes the server too, without the comparison. Do not
   add the account a second time — a second entry next to the old one does not
   replace it.

**Visible even if you ignore the repair.** Each entry has a service device
**Shelly Cloud account _\<entry name\>_** with two diagnostic entities:
**Cloud server** (the host this entry polls) and **Server move suspected**
(a problem sensor that is on while either signal holds; its attributes name the
server Shelly reports, if known, and how many of the entry's known devices are
missing). Ignoring the repair card does not switch it off — use it in an
automation or on a dashboard if you want a reminder that cannot be dismissed.

If you removed many devices from your Shelly account on purpose, the same repair
can appear; run the **Find Shelly devices no longer in your account** action
instead to see which Home Assistant devices are left over.

If the key from the app is rejected as `invalid_token`, try the key shown in the
Shelly **web interface** (control.shelly.cloud, user settings). In the same case
the app showed a different key than the web interface, and only the web
interface key worked. I have not been able to reproduce this myself.

---

## Roadmap

Full plan with per-milestone scope, non-goals, and limitations:
[`docs/ROADMAP.md`](docs/ROADMAP.md). Feature deep-dives:
[`docs/FEATURE-HIGHLIGHTS.md`](docs/FEATURE-HIGHLIGHTS.md). What every stable
release changed: [`CHANGELOG.md`](CHANGELOG.md).

### ✅ Milestone 1 — Cloud polling *(shipped, in the HACS default store)*

HTTP polling with `auth_key`; opt-in per-device entities; shared / remote /
BLE-bridged device support; historical energy import; English + German UI.

### 🧪 Device-swap overlay *(beta — `0.5.0-beta`, opt-in)*

An **opt-in, beta** overlay for people who run Shellys both locally and through
the cloud. Install it as a pre-release (see *Installation* above). Not finished —
try it, but don't depend on it yet.

- **Fleet-Map** — a *read-only* overlay that matches every cloud device to its
  local Home Assistant twin **by MAC** (both Wi-Fi Shellys and Bluetooth / BLU
  sensors), suggests names, and flags any device whose *control* would secretly
  depend on the cloud. Offline devices are included. It never touches the control
  path.
- **Replace device** — transplant a dead Shelly's Home Assistant identity (entity
  IDs, device, name, area, long-term history, and every automation / script /
  scene / dashboard reference) onto a **new unit of the same model**, so you
  don't reconfigure Home Assistant after a hardware swap. **Cloud devices are
  supported now.** The **upstream Home Assistant Core contribution** — an
  ESPHome-style device-replacement repair for the *native* Shelly integration —
  has been **submitted for review**:
  [home-assistant/core#174581](https://github.com/home-assistant/core/pull/174581).
  Native local support in this integration is planned next.
- **Account cleanup** — reconcile the devices this integration created against
  your live Shelly account and report any whose hardware is **no longer in the
  account** (sold, factory-reset, or deleted in the app). *Inform-only by
  default;* removal is strictly opt-in, previewed, and honestly disclosed as not
  automatically reversible. Safe by design: it decides absence only from your
  account's **full device inventory** — never a name list — and refuses to act
  when that inventory looks incomplete.
- **On-device config clone** — *planned.* Clone a Shelly's on-device schedules,
  scripts, and inputs onto its replacement over the LAN, for resilience that
  survives both an internet and a Home Assistant outage.

### 🎛️ Cloud control *(opt-in, unsupported — see above)*

OAuth sign-in plus the cloud WebSocket relay, used for **commands only**, on
devices your account owns: writing the virtual components the documented API
cannot write — booleans, numbers, texts and dropdowns — starting and stopping
scripts, and setting the target temperature of a Shelly BLU TRV behind a BLU
Gateway Gen3 or starting its motor calibration. Every control entity is created *beside* the read-only sensor of
the same component, never instead of it.

### 🔭 Push instead of polling *(not planned as a replacement)*

The same relay can push state, and it was measured: push arrives only for
devices the account **owns**, and sleeping battery and BLU devices never push at
all. So it can sit in front of the poll but can never replace it — and the
freshness bookkeeping the offline sensor is built on is not in the pushed
frames. If it is built, it will be a strictly additive layer, and the honest
promise is "faster where possible, never worse", not "no more polling".

---

## Local-first note

This integration is a deliberate **overlay**. The cloud is used for *visibility*,
*shared/remote devices*, and *migration tooling* — **never** as a dependency in
the control path of a device you can already control locally. For those devices,
keep using the native local `shelly` integration: it is sub-second and works
offline. Shelly Cloud DIY's job is to reach what the LAN cannot, and to stay out
of the way of what it can.

---

## How I work

I maintain this on my own, in my spare time, and I work with AI. I don't hide
that, because the result is what matters and the result is testable: I make the
decisions, I review every change before it ships, and I test against both ends of
the supported Home Assistant range — on real hardware wherever the bug allows it.
Nothing is released that I haven't checked myself. If anything in this code looks
like something I couldn't explain, ask me and I'll answer.

What it buys you is speed, and that is the part I care about most. I hate
waiting. So alerts for new issues reach my phone, and across the issues reported
here so far that has meant a median of **under four hours to a first answer** and
**half a day until the issue was closed** — usually with a beta you can install
straight away. The issue history is public, so check it rather than take my word
for it. The slowest one took five weeks; that was at the very beginning, and it
is the reason the alerts exist.

Two caveats. This is spare time and my own money — the tools aren't free and
nobody pays me for any of this. And I'm one person, so fast is what I aim for,
not something I can promise.

More about me: [github.com/notDIRK](https://github.com/notDIRK)

---

## Help the project

The most direct help costs nothing: a ⭐ on the repo, and a clear bug report or
feature request when something is off.

Enabling **Home Assistant Analytics** (Settings → System → *Analytics*) is also
worthwhile — it is anonymous and opt-in, and it helps the whole HA ecosystem.
One honest caveat: Home Assistant no longer lists *newly added* custom
integrations in its public per-integration statistics (a policy change in HA
2026.3 — the [brands](https://github.com/home-assistant/brands) registry stopped
accepting new custom integrations, and the analytics site only counts domains in
that registry). So enabling analytics won't surface Shelly Cloud DIY by name — but
it still helps the project it lives in, and a ⭐ remains the clearest signal that
this integration is worth maintaining.

---

## License

MIT — see [`LICENSE`](LICENSE).

---

## Fork lineage

Forked from
[`engesin/shelly-integrator-ha`](https://github.com/engesin/shelly-integrator-ha)
(Integrator API implementation). The fork relationship is retained for
git-history traceability only; the project has pivoted to a different API, and no
upstream merges are expected. The legacy `v0.2.x` tags are the inherited
Integrator-API implementation, kept for traceability.
