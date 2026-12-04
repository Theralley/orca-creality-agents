# OrcaSlicer printer agents for Creality printers

Two Python printer-agent plugins for **OrcaSlicer 2.5** (tested on 2.5.1 and 2.5.3, macOS), for
Creality printers on their **factory firmware**. No rooting, no Creality Cloud.

| Plugin | Printer | What it fixes |
|---|---|---|
| [`creality_ke_stock`](creality_ke_stock/creality_ke.py) | Ender-3 V3 KE (F005), stock firmware | With *Use printer agents* on, the stock KE has no working agent (no Moonraker), so the send dialog waits forever. This agent speaks the KE's own HTTP :80 + WebSocket :9999 protocol: status, upload, start, pause/resume/stop, camera. |
| [`creality_hi_cfs`](creality_hi_cfs/creality_hi.py) | Creality Hi (F018) with the CFS box | OrcaSlicer's built-in *crealityprint* agent treats only the K2 family as CFS printers, so on a Hi the slot you pick in the send dialog is ignored and the print always pulls from slot A. This agent sends `BOX_MODIFY_TN` + `BOX_ENABLE_CFS_PRINT` before the print, the way Creality Print does. |

Why the two belong together: *Preferences → Developer → Use printer agents instead of print
hosts* is one global switch. The Hi needs it on; once it is on, the stock KE needs an agent too.

## Install

1. Download `creality_ke.py` and/or `creality_hi.py` from the
   [latest release](https://github.com/Theralley/orca-creality-agents/releases/latest).
2. OrcaSlicer → **Plugins** → **Install plugin ▾ → Install local plugin**, pick the `.py`, turn the plugin on and accept
   its permissions (network access to your printer, read access to OrcaSlicer's own temp folder).
3. Enable *Preferences → Developer → Use printer agents instead of print hosts*.
4. In the printer preset (*Basic information → Advanced*): set **Printer Agent** to
   *Creality KE (stock firmware)* or *Creality Hi (CFS)*, and **print host** to the printer's
   address (`192.168.x.y` for the KE, `192.168.x.y` or `192.168.x.y:7125` for the Hi).
5. Restart OrcaSlicer once, so the plugin declares that address at load. Another address still
   works; OrcaSlicer then asks once.

Give the printer a fixed address (DHCP reservation): the preset stores the IP.

## Notes

- Both agents follow OrcaSlicer's plugin audit (`docs/HLSD/plugin-permissions.md`): their jobs
  never create files, because file creation off the main thread is always denied. The sliced
  plate is streamed straight out of OrcaSlicer's `.gcode.3mf` into the upload.
- KE: the stock firmware cannot report the loaded filament, so the external spool is reported as
  PETG unless you set it in OrcaSlicer (kept in `ke-spool.json` beside the plugin).
- Hi: a job with no slot mapping is refused rather than silently printing from slot A. A job
  mapped only to the external spool holder prints with the CFS disabled.
- OrcaSlicer 2.5 shows both a *Device* and a *Device (Web)* tab for non-Bambu printers when
  printer agents are on. That is OrcaSlicer's design, not these plugins.

## Tests

Offline, against fake printers (no hardware needed):

```sh
python3 creality_ke_stock/test_creality_ke.py
python3 creality_hi_cfs/test_creality_hi.py
```

`--live <ip>` adds read-only checks against a real printer (status only, nothing is printed).

## License

AGPL-3.0, like OrcaSlicer. Not affiliated with Creality or the OrcaSlicer project.
