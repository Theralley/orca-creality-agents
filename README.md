# Creality printer agents for OrcaSlicer

**Send, start and watch prints on Creality printers straight from OrcaSlicer 2.5, on the factory
firmware.** No rooting, no Creality Cloud, no Creality Print.

[![OrcaSlicer 2.5.1 – 2.5.3](https://img.shields.io/badge/OrcaSlicer-2.5.1%20–%202.5.3-009688)](https://github.com/OrcaSlicer/OrcaSlicer)
[![License: AGPL-3.0](https://img.shields.io/badge/license-AGPL--3.0-blue)](LICENSE)
[![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-3776AB)](#tests)

| Plugin | Printer | What you get |
|---|---|---|
| **Creality KE (stock firmware)**<br>[`creality_ke.py`](creality_ke_stock/creality_ke.py) · v1.0.5 | Ender-3 V3 KE (F005) | Send and print, live status, pause / resume / stop, camera, all over the KE's own LAN protocol. |
| **Creality Hi (CFS)**<br>[`creality_hi.py`](creality_hi_cfs/creality_hi.py) · v1.0.2 | Creality Hi (F018) + CFS box | The CFS slot you pick in the send dialog is the one that actually prints. |

---

## Why

OrcaSlicer 2.5 has two ways to talk to a printer: the older *print hosts* and the new *printer
agents* (**Preferences → Developer → Use printer agents instead of print hosts**). That switch is
global, for every printer at once, and both Creality printers fall through a gap:

- **Hi:** the built-in *crealityprint* agent only treats the K2 family as CFS printers. On a Hi
  the send dialog shows your four CFS slots and lets you map filaments to them, but the print
  starts with a bare `SDCARD_PRINT_FILE`. The mapping is dropped and the Hi pulls from **slot A**,
  whatever you chose.
- **KE:** every built-in agent that could reach a Creality printer needs Moonraker, which the
  stock KE doesn't have. With printer agents on, its send dialog waits forever.

These plugins fill both gaps. The Hi agent sends `BOX_MODIFY_TN` and `BOX_ENABLE_CFS_PRINT`
before the print, exactly as Creality Print does. The KE agent speaks the KE's own HTTP (port 80)
and WebSocket (port 9999) protocol.

## Install

1. Download `creality_ke.py` and/or `creality_hi.py` from the
   **[latest release](https://github.com/Theralley/orca-creality-agents/releases/latest)**.
2. In OrcaSlicer: **Plugins → Install plugin ▾ → Install local plugin**, pick the file, switch it
   on, and accept the permissions it asks for (below).
3. Turn on **Preferences → Developer → Use printer agents instead of print hosts**.
4. Open the printer preset → **Basic information → Advanced**:
   - **Printer Agent:** *Creality KE (stock firmware)* or *Creality Hi (CFS)*
   - **Host:** the printer's IP address. For the Hi, `192.168.x.y` or `192.168.x.y:7125`.
5. Restart OrcaSlicer once, so the plugin can declare that address when it loads.

> **Tip:** give the printer a fixed IP (a DHCP reservation in your router). The preset stores
> the address, not the printer's name.

## Using it

- **Hi:** slice, press **Print**, map each filament to a CFS slot in the send dialog, send. A job
  with no slot mapping is refused rather than silently printing from slot A. A job mapped only to
  the external spool holder prints with the CFS switched off.
- **KE:** slice, press **Print**, send. The KE can't report which filament is loaded, so the
  external spool shows as PETG until you set it in OrcaSlicer's filament settings. The plugin
  remembers that in `ke-spool.json`, next to itself.

Status, progress and temperatures appear on OrcaSlicer's **Device** tab.

## Permissions and security

OrcaSlicer runs plugins under an audit policy (`docs/HLSD/plugin-permissions.md` in the OrcaSlicer
source). These plugins ask for:

| Permission | Why |
|---|---|
| Network to your printer's address | Upload the G-code, start and control the print, read status. |
| Read `$TMPDIR/orcaslicer_<uid>/*` | Read the sliced plate OrcaSlicer saves there. |
| Threading | Status polling runs in the background. |

What the plugins do and don't do:

- **Contact only your printer.** The only address they talk to is the one in your preset. No
  cloud, no telemetry, no update checks.
- **Run nothing else.** No shell, no `subprocess`, no `eval` or `pickle`. Standard library only,
  no dependencies.
- **Create no files in background jobs.** OrcaSlicer denies that off the main thread anyway. The
  sliced plate is streamed straight out of OrcaSlicer's `.3mf` into the upload. The only file
  written is the KE's `ke-spool.json`, next to the plugin.
- **Handle input defensively.** File names are sanitised before they reach a URL, multipart
  header or G-code command, so no newlines, quotes, `;` or path separators get through.
  Temperatures are clamped to 0–300 °C (nozzle) and 0–110 °C (bed). Replies and WebSocket
  frames from the printer are capped at 4 MB. Malformed printer data or presets are logged and
  skipped, never crashing OrcaSlicer.
- **Don't use the preset's password or access code.** Neither printer has authentication.

> ⚠️ **Your printer has no login and no encryption.** Stock Creality firmware (KE ports 80, 8080
> and 9999; Hi Moonraker port 7125) lets anyone on the network upload and start prints, heat the
> nozzle and bed, or watch the camera, all over plain HTTP. Keep the printers on a trusted LAN and
> **never forward those ports to the internet**. For remote access, use a VPN such as Tailscale
> (see below). These plugins add no risk of their own, but they can't add security the printer
> doesn't have.

## Fully local, reachable from anywhere (Tailscale)

This is how we run our two printers:

```
  office / home LAN                                  anywhere
 ┌─────────────────────────────────────┐       ┌───────────────────────┐
 │  Creality Hi    ──┐                 │       │  laptop               │
 │  Ender-3 V3 KE  ──┼── subnet router ├═══════┤  OrcaSlicer           │
 │                   │   (Tailscale)   │ tail- │  + Tailscale          │
 │  router: printers ✗ internet        │  net  │    (accepts routes)   │
 └─────────────────────────────────────┘       └───────────────────────┘
```

**1. Block the printers from the internet.** In the router, give each printer a DHCP reservation
and an outbound firewall rule that drops its traffic to the internet. The printers still work
normally on the LAN; they just can't phone home, fetch firmware or reach Creality Cloud. Since
these plugins never use the cloud, nothing breaks. (If your router filters IPv6 by MAC, check
that the rule doesn't block IPv6 for the whole LAN.)

**2. Reach them remotely over Tailscale, not port forwarding.** Run Tailscale on any always-on
device on the printer LAN (a Raspberry Pi, a NAS, a small Linux VM) as a
[subnet router](https://tailscale.com/kb/1019/subnets), advertising only the printers:

```sh
sudo tailscale up --advertise-routes=192.168.x.17/32,192.168.x.22/32
```

Approve the routes in the Tailscale admin console, and on the laptop accept them
(`tailscale up --accept-routes`, or *Use Tailscale subnets* in the macOS app). OrcaSlicer, these
plugins and the printers' web pages then work from anywhere **with the same LAN IP in the
preset**. Nothing is exposed to the internet: only devices on your tailnet can reach the
printers, and Tailscale ACLs can narrow that to specific people.

**3. Tailscale on the printer LAN itself.** Advertise `/32` routes for the printers only, not the
whole LAN subnet. On macOS, if the laptop is *on* the printer LAN while it also accepts those
routes, traffic to the printers can go through the tunnel, and after you leave the tailnet a
leftover cloned route may send it to the router instead. If a printer is "unreachable" on the
office LAN, turn off *Use Tailscale subnets* there, or check `route -n get <printer-ip>`.

A Tailscale IP or MagicDNS name also works as the preset's host if you run Tailscale directly on
a device that can forward to the printer. The plugins treat any host name the same way.

## Good to know

- With printer agents on, OrcaSlicer 2.5 shows both a **Device** and a **Device (Web)** tab for
  every non-Bambu printer. That's OrcaSlicer's design, not these plugins. *Device (Web)* shows the
  printer's own web page (Fluidd on the Hi).
- Both plugins were built against OrcaSlicer's source (`MoonrakerPrinterAgent.cpp`,
  `CrealityPrint.cpp`, `SelectMachine.cpp`, v2.5.1). Each file's header explains the protocol
  in detail.
- Only tested on the two printers named above, with their factory firmware.

## Tests

Offline, against fake printers, with no hardware needed:

```sh
python3 creality_ke_stock/test_creality_ke.py
python3 creality_hi_cfs/test_creality_hi.py
```

Add `--live <printer-ip>` for read-only checks against a real printer. They read status only:
no upload, no print.

## License

[AGPL-3.0](LICENSE), the same as OrcaSlicer.

Not affiliated with Creality or the OrcaSlicer project. "Creality", "Ender" and "CFS" are
Creality's trademarks.
