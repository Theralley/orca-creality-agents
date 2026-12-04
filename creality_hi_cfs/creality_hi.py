"""Creality Hi (CFS) printer agent for OrcaSlicer 2.5.

Why this exists
---------------
OrcaSlicer 2.5.1's built-in "crealityprint" agent only treats the K2 family (F008, F012, F016,
F021, F022; CrealityPrint.cpp cfs_capable_models) as CFS printers. The Hi reports F018, so the
agent logs "unknown (F018) is not CFS-capable" and falls back to MoonrakerPrinterAgent. That one
still reads the CFS slots from Moonraker's `box` object, so the send dialog shows them and lets
you map a filament to a slot, but its start (print_uploaded_file) is a bare SDCARD_PRINT_FILE:
the mapping is dropped and the Hi loads its default, G-code T0 = box slot T1A.

This agent does what Creality Print does (seen in the Hi's klippy.log):

* status   Moonraker HTTP :7125, /printer/objects/query (print_stats, virtual_sdcard, extruder,
           heater_bed, toolhead, box), mirrored into the Bambu-style "push_status" JSON the
           device code reads, the way MoonrakerPrinterAgent does. The CFS slots go out in the
           same message as an "ams" block (filament sync mode "subscription").
* upload   POST /server/files/upload (multipart root=gcodes + file), streamed straight out of
           the sliced .gcode.3mf: no temp file (see the plugin audit note below).
* start    for each tool the dialog mapped onto a CFS slot: BOX_MODIFY_TN T1A=T1<slot>
           (tool n is box name T<n//4+1><ABCD[n%4]>), then BOX_ENABLE_CFS_PRINT ENABLE=1, then
           SDCARD_PRINT_FILE. A job mapped only to the external spool holder gets ENABLE=0.
           A job with no mapping at all is refused: that is exactly the silent slot-A print
           this agent exists to stop.

OrcaSlicer's plugin audit (docs/HLSD/plugin-permissions.md, v2.5.1): jobs run off the main
thread, where creating or deleting a file is always denied, so nothing here writes files.

Setup: activate the plugin in OrcaSlicer's Plugins dialog, then in the Hi printer preset set
Printer Agent to "Creality Hi (CFS)"
and set print_host to the Hi's address (host or host:7125). Source: https://github.com/Theralley/orca-creality-agents
"""

# /// script
# requires-python = ">=3.12"
# dependencies = []
#
# [tool.orcaslicer.plugin]
# name = "Creality Hi CFS agent"
# description = "Send and print to a Creality Hi over Moonraker, honouring the CFS slot chosen in the send dialog."
# author = "Theralley"
# version = "1.0.2"
# ///

import contextlib
import glob
import http.client
import json
import math
import os
import re
import sys
import tempfile
import threading
import time
import urllib.parse
import uuid
import zipfile
import zlib

import orca

pa = orca.printer_agent


def temp_target(value, limit):
    """Integer target temperature clamped to 0..limit, or None for a non-finite or bad value."""
    try:
        if isinstance(value, bool) or not math.isfinite(value):
            return None
        return max(0, min(int(value), limit))
    except (TypeError, ValueError, OverflowError):
        return None


def preset_hosts(agent_id):
    """Printer addresses to declare at load: the print_host of every OrcaSlicer user printer preset
    whose printer_agent is this agent. The plugin lives in <data dir>/orca_plugins/<name>/, and the
    data dir is a root the plugin may read without a prompt. Another address still works; OrcaSlicer
    asks once on first use."""
    here = os.path.dirname(os.path.abspath(globals().get("__file__") or "."))
    data_dir = os.path.dirname(os.path.dirname(here))
    hosts = set()
    for machine_dir in glob.glob(os.path.join(data_dir, "user", "*", "machine")):
        for path in glob.glob(os.path.join(machine_dir, "*.json")):
            try:
                with open(path, encoding="utf-8") as f:
                    preset = json.load(f)
                if not isinstance(preset, dict) or preset.get("printer_agent") != agent_id:
                    continue
                raw = str(preset.get("print_host") or "").strip()
                if not raw:
                    continue
                host = urllib.parse.urlsplit(raw if "://" in raw else "http://" + raw).hostname
            except (OSError, ValueError, RecursionError):
                continue
            if host:
                hosts.add(host)
    return tuple(sorted(hosts))

AGENT_ID = "creality_hi_cfs"
MAX_REPLY = 4 << 20      # largest Moonraker reply accepted (status JSON is a few kB)
MAX_SLICE_INFO = 16 << 20
NOZZLE_MAX_C, BED_MAX_C = 300, 110
AGENT_NAME = "Creality Hi (CFS)"
AGENT_VERSION = "1.0.2"
MOONRAKER_PORT = 7125
MODEL_ID = "Creality-Hi"          # OrcaSlicer's vendor model id for "Creality Hi"
DEV_NAME = "Creality Hi"
POLL_S = 2.0                      # HasRecentLanMessage() counts only the last 5 s
START_CONFIRM_S = 40.0            # SDCARD_PRINT_FILE alone takes ~5 s on the Hi
ORCA_TEMP_TREE = os.path.join(tempfile.gettempdir(), f"orcaslicer_{os.getuid()}", "*")
STATUS_OBJECTS = ("print_stats", "virtual_sdcard", "extruder", "heater_bed", "toolhead", "box")
SLOT_LETTERS = "ABCD"
EXT_SPOOL_IDS = (254, 255)        # VIRTUAL_TRAY_DEPUTY_ID / VIRTUAL_TRAY_MAIN_ID

# Creality material ids (CrealityCfs.cpp); box.same_material names the rest.
MATERIALS = {"000001": "PLA", "000002": "ABS", "000003": "PETG", "000004": "TPU", "000005": "ASA",
             "000006": "PA", "000007": "PC", "000008": "PLA-CF", "000009": "PETG-CF", "000010": "PA-CF"}

OK = 0
ERR_FAILED = -1
ERR_FILE_NOT_EXIST = -14
ERR_CANCELED = -18
ERR_UPLOAD_FAILED = -4020
ERR_START_FAILED = -4030
STAGE_CREATE, STAGE_UPLOAD, STAGE_SENDING, STAGE_FINISHED, STAGE_ERROR = 0, 1, 3, 6, 7
CONNECT_OK = 0
BUSY_STATES = ("printing", "paused")


def log(msg):
    try:
        sys.stderr.write(f"[{AGENT_ID}] {msg}\n")
        sys.stderr.flush()
    except Exception:
        pass


def _num(value, default=0.0):
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _int(value, default=0):
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


def split_host(host, port):
    """(host, port) for Moonraker from print_host ("<ip>:7125", "http://…") + port."""
    host = re.sub(r"^[a-z]+://", "", str(host or "").strip()).split("/", 1)[0]
    if ":" in host:
        host, _, p = host.rpartition(":")
        port = port or p
    p = _int(port, 0)
    if p in (0, 80, 4408, 9999):     # Fluidd / Creality ports: Moonraker is always :7125 on the Hi
        p = MOONRAKER_PORT
    return host, p


# --- Moonraker HTTP -----------------------------------------------------------------------

def mr_request(host, port, method, path, body=None, headers=None, timeout=10):
    """(status, parsed JSON or None)."""
    conn = http.client.HTTPConnection(host, port, timeout=timeout)
    try:
        conn.request(method, path, body=body, headers=headers or {})
        resp = conn.getresponse()
        data = resp.read(MAX_REPLY + 1)
        if len(data) > MAX_REPLY:
            raise OSError(f"reply from {host}:{port} larger than {MAX_REPLY} bytes")
        try:
            return resp.status, json.loads(data)
        except ValueError:
            return resp.status, None
    finally:
        conn.close()


def gcode_script(host, port, script, timeout=60):
    """Runs one G-code script; raises OSError unless Moonraker answers 200 "ok"."""
    path = "/printer/gcode/script?" + urllib.parse.urlencode({"script": script})
    status, data = mr_request(host, port, "POST", path, timeout=timeout)
    if status != 200:
        err = data.get("error") if isinstance(data, dict) else None
        msg = err.get("message") if isinstance(err, dict) else None
        raise OSError(f"{script!r}: HTTP {status} {msg or ''}".strip())
    return data


def query_status(host, port, timeout=8):
    path = "/printer/objects/query?" + "&".join(STATUS_OBJECTS)
    status, data = mr_request(host, port, "GET", path, timeout=timeout)
    if status != 200 or not isinstance(data, dict):
        raise OSError(f"status query: HTTP {status}")
    return ((data.get("result") or {}).get("status")) or {}


# --- G-code file handling (same as the KE agent) ------------------------------------------

def upload_name(name, source):
    if not name:
        name = os.path.basename(source)
    for ext in (".3mf", ".gcode"):
        if name.lower().endswith(ext):
            name = name[: -len(ext)]
    name = re.sub(r'[\x00-\x1f\x7f"#;*/\\ ]', "_", name).lstrip(". ")
    name = name.encode()[:240].decode(errors="ignore") or "print"
    return name + ".gcode"


def resolve_gcode(params):
    """(path, member) of the plate G-code: plain G-code ("" member) or the plate's entry inside
    a .gcode.3mf bundle. ("", "") when there is nothing safe to send."""
    candidates = [getattr(params, "dst_file", "") or "", getattr(params, "filename", "") or ""]
    path = next((p for p in candidates if p and os.path.isfile(p)), "")
    if not path:
        return "", ""
    if not path.lower().endswith(".3mf"):
        return path, ""
    plate = _int(getattr(params, "plate_index", 0), 0)
    with zipfile.ZipFile(path) as z:
        names = z.namelist()
    wanted = f"Metadata/plate_{plate}.gcode"
    if wanted not in names:
        plates = [n for n in names if re.fullmatch(r"Metadata/plate_\d+\.gcode", n)]
        if len(plates) != 1:
            log(f"no G-code for plate {plate} in {path} (found {plates})")
            return "", ""
        wanted = plates[0]
    return path, wanted


@contextlib.contextmanager
def open_gcode(path, member=""):
    if not member:
        with open(path, "rb") as f:
            yield f, os.fstat(f.fileno()).st_size
        return
    with zipfile.ZipFile(path) as z:
        info = z.getinfo(member)
        with z.open(info) as src:
            yield src, info.file_size


def http_upload(host, port, path, member, stored_name, progress=None, cancelled=None):
    """Moonraker /server/files/upload, streamed. None on success, else an error string."""
    boundary = uuid.uuid4().hex
    head = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"root\"\r\n\r\ngcodes\r\n"
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; "
            f"filename=\"{stored_name}\"\r\nContent-Type: application/octet-stream\r\n\r\n").encode()
    tail = f"\r\n--{boundary}--\r\n".encode()
    conn = http.client.HTTPConnection(host, port, timeout=120)
    try:
        with open_gcode(path, member) as (f, size):
            conn.putrequest("POST", "/server/files/upload")
            conn.putheader("Content-Type", f"multipart/form-data; boundary={boundary}")
            conn.putheader("Content-Length", str(len(head) + size + len(tail)))
            conn.endheaders()
            conn.send(head)
            sent, last_pct = 0, -1
            while True:
                block = f.read(1 << 16)
                if not block:
                    break
                if cancelled and cancelled():
                    return "cancelled"
                conn.send(block)
                sent += len(block)
                pct = int(sent * 100 / size) if size else 100
                if progress and pct != last_pct:
                    last_pct = pct
                    progress(pct)
            if sent != size:
                return f"read {sent} of {size} bytes of the G-code"
            conn.send(tail)
            resp = conn.getresponse()
            body = resp.read(4096)
            if resp.status not in (200, 201):
                return f"HTTP {resp.status}: {body[:200]!r}"
            return None
    except (OSError, KeyError, RuntimeError, NotImplementedError, zlib.error, zipfile.BadZipFile, http.client.HTTPException) as exc:
        return f"{type(exc).__name__}: {exc}"
    finally:
        conn.close()


# --- CFS ----------------------------------------------------------------------------------

def box_name(index):
    """0 -> T1A, 3 -> T1D, 4 -> T2A: the firmware's name for tool/slot index `index`."""
    return f"T{index // 4 + 1}{SLOT_LETTERS[index % 4]}"


def cfs_slots(box):
    """{slot_index: (type, "RRGGBB")} for loaded slots of connected boxes, and the number of
    connected boxes counted up to the last one (box ids stay positional: T2 is always 4-7)."""
    slots, boxes = {}, 0
    if not isinstance(box, dict):
        return slots, 0
    named = {}
    for entry in box.get("same_material") or []:
        if isinstance(entry, list) and len(entry) >= 4 and isinstance(entry[0], str) and isinstance(entry[3], str):
            named.setdefault(entry[0], entry[3])
    for t in range(1, 5):
        unit = box.get(f"T{t}")
        if not isinstance(unit, dict) or unit.get("state") != "connect":
            continue
        boxes = t
        types_ = unit.get("material_type") or []
        colors = unit.get("color_value") or []
        for i in range(4):
            mid = str(types_[i]) if i < len(types_) else ""
            mtype = MATERIALS.get(mid) or named.get(mid) or ""
            if not mtype:
                continue
            color = str(colors[i]) if i < len(colors) else ""
            if len(color) == 7 and color.startswith("0"):
                color = color[1:]
            if not re.fullmatch(r"[0-9A-Fa-f]{6}", color):
                color = "FFFFFF"
            slots[(t - 1) * 4 + i] = (mtype, color.upper())
    return slots, boxes


def ams_block(box):
    """The Bambu "ams" block DevFilaSystemParser::ParseV1_0 reads (MoonrakerPrinterAgent::
    build_ams_payload), or None without a connected CFS."""
    slots, boxes = cfs_slots(box)
    if not boxes:
        return None
    units, ams_bits, tray_bits = [], 0, 0
    for a in range(boxes):
        ams_bits |= 1 << a
        trays = []
        for s in range(4):
            idx = a * 4 + s
            tray = {"id": str(s), "tag_uid": "0000000000000000"}
            if idx in slots:
                mtype, color = slots[idx]
                tray_bits |= 1 << idx
                tray.update({"tray_info_idx": "", "tray_type": mtype, "tray_color": color + "FF",
                             "cols": [color + "FF"], "ctype": 1})
            else:
                tray.update({"tray_info_idx": "", "tray_type": "", "tray_color": "00000000",
                             "tray_slot_placeholder": "1"})
            trays.append(tray)
        units.append({"id": str(a), "info": "0002", "display_name": f"CFS {a + 1}", "tray": trays})
    return {"ams": units, "ams_exist_bits": format(ams_bits, "X"), "tray_exist_bits": format(tray_bits, "X")}


def parse_mapping(params):
    """[(tool, target)] from the send dialog: target is a CFS slot index (box*4+slot), "ext" for
    the external spool holder, or None for an unmapped tool. Prefers ams_mapping2
    ([{"ams_id":0,"slot_id":3}]), else ams_mapping ([3])."""
    out = []
    raw2 = getattr(params, "ams_mapping2", "") or ""
    try:
        m2 = json.loads(raw2) if raw2 else None
    except ValueError:
        m2 = None
    if isinstance(m2, list) and m2:
        for tool, e in enumerate(m2):
            if not isinstance(e, dict):
                out.append((tool, None))
                continue
            ams, slot = _int(e.get("ams_id"), -1), _int(e.get("slot_id"), -1)
            if ams in EXT_SPOOL_IDS:
                out.append((tool, "ext"))
            elif 0 <= ams < 4 and 0 <= slot < 4:
                out.append((tool, ams * 4 + slot))
            else:
                out.append((tool, None))
        return out
    raw = getattr(params, "ams_mapping", "") or ""
    try:
        m = json.loads(raw) if raw else None
    except ValueError:
        m = None
    if isinstance(m, list):
        for tool, v in enumerate(m):
            v = _int(v, -1)
            out.append((tool, v if 0 <= v < 16 else ("ext" if v in EXT_SPOOL_IDS else None)))
    return out


def used_tools(path, member):
    """0-based filament indexes the plate uses, from the bundle's slice_info.config, or None
    when that cannot be read (plain G-code). Unused filaments come back unmapped (-1)."""
    if not member:
        return None
    m = re.fullmatch(r"Metadata/plate_(\d+)\.gcode", member)
    if not m:
        return None
    try:
        import xml.etree.ElementTree as ET
        with zipfile.ZipFile(path) as z:
            info = z.getinfo("Metadata/slice_info.config")
            if info.file_size > MAX_SLICE_INFO:
                return None
            root = ET.fromstring(z.read(info))
    except (OSError, KeyError, RuntimeError, NotImplementedError, zlib.error, zipfile.BadZipFile, ValueError, SyntaxError):
        return None
    for plate in root.iter("plate"):
        index = next((md.get("value") for md in plate.iter("metadata") if md.get("key") == "index"), None)
        if index != m.group(1):
            continue
        tools = {_int(f.get("id"), 0) - 1 for f in plate.iter("filament") if _num(f.get("used_m"), 0) > 0}
        tools.discard(-1)
        return tools or None
    return None


def start_commands(mapping, used_tools=None):
    """(commands, error). The G-code scripts that make the Hi print `mapping`, or an error."""
    if used_tools is not None:
        mapping = [(t, v) for t, v in mapping if t in used_tools] or mapping
    if not mapping:
        return [], "No CFS slot was chosen for the filament. Pick a slot in the send dialog."
    if any(v is None for _, v in mapping):
        tools = ", ".join(str(t + 1) for t, v in mapping if v is None)
        return [], f"Filament {tools} is not mapped to a CFS slot. Pick a slot in the send dialog."
    targets = {v for _, v in mapping}
    if targets == {"ext"}:
        return ["BOX_ENABLE_CFS_PRINT ENABLE=0"], None
    if "ext" in targets:
        return [], "Mixing the external spool with CFS slots is not supported. Map every filament to the CFS."
    cmds = [f"BOX_MODIFY_TN {box_name(t)}={box_name(v)}" for t, v in mapping]
    cmds.append("BOX_ENABLE_CFS_PRINT ENABLE=1")
    return cmds, None


# --- status mapping -----------------------------------------------------------------------

def gcode_state(ps_state):
    s = str(ps_state or "").lower()
    return {"printing": ("RUNNING", 1), "paused": ("PAUSE", 2), "complete": ("FINISH", 3),
            "error": ("FAILED", 4), "cancelled": ("FAILED", 4)}.get(s, ("IDLE", 0))


def build_push_status(status, printer_type=""):
    """MoonrakerPrinterAgent::build_print_payload_locked() plus the CFS as "ams"."""
    ps = status.get("print_stats") or {}
    state, stage = gcode_state(ps.get("state"))
    home = 1 << 8
    homed = str((status.get("toolhead") or {}).get("homed_axes") or "").upper()
    for bit, axis in ((1, "X"), (2, "Y"), (4, "Z")):
        if axis in homed:
            home |= bit
    ext = status.get("extruder") or {}
    bed = status.get("heater_bed") or {}
    p = {
        "command": "push_status",
        "msg": 0,
        "support_mqtt_alive": True,
        "gcode_state": state,
        "mc_print_stage": stage,
        "mc_print_error_code": 0,
        "print_error": 0,
        "sdcard": True,
        "home_flag": home,
        "nozzle_temp_range": [0, 300],
        "bed_temp_range": [0, 110],
        "support_send_to_sd": True,
        "support_bed_leveling": 1,
        "nozzle_temper": _num(ext.get("temperature")),
        "nozzle_target_temper": _num(ext.get("target")),
        "bed_temper": _num(bed.get("temperature")),
        "bed_target_temper": _num(bed.get("target")),
    }
    if printer_type:
        p["printer_type"] = printer_type
    name = str(ps.get("filename") or "")
    if name:
        p["subtask_name"] = name
        p["gcode_file"] = name
    if state in ("RUNNING", "PAUSE", "FINISH"):
        prog = _num((status.get("virtual_sdcard") or {}).get("progress"), -1)
        if prog >= 0:
            p["mc_percent"] = max(0, min(100, int(prog * 100 + 0.5)))
    ams = ams_block(status.get("box"))
    if ams is not None:
        p["ams"] = ams
    return {"print": p, "t_utc": int(time.time() * 1000)}


# --- the agent ----------------------------------------------------------------------------

class CrealityHiAgent(pa.PrinterAgentBase):
    def __init__(self):
        super().__init__()
        self.callbacks = {}
        self.selected = ""
        self.dev_id = ""
        self.host = ""
        self.port = MOONRAKER_PORT
        self.access_code = ""
        self.status = {}
        self.status_lock = threading.Lock()
        self.status_seen = threading.Event()
        self.generation = 0

    def get_name(self):
        return AGENT_NAME

    def get_agent_info(self):
        return pa.AgentInfo(AGENT_ID, AGENT_NAME, AGENT_VERSION,
                            "Creality Hi over Moonraker; sends the CFS slot chosen in the send dialog")

    def _store(self, key, fn):
        self.callbacks[key] = fn
        return OK

    def _emit(self, key, *args):
        fn = self.callbacks.get(key)
        if fn is None:
            return
        try:
            fn(*args)
        except Exception as exc:
            log(f"callback {key} raised {type(exc).__name__}: {exc}")

    def set_on_ssdp_msg_fn(self, fn): return self._store("ssdp", fn)
    def set_on_local_connect_fn(self, fn): return self._store("local_connect", fn)
    def set_on_local_message_fn(self, fn): return self._store("local_message", fn)
    def set_on_message_fn(self, fn): return self._store("message", fn)
    def set_on_user_message_fn(self, fn): return self._store("user_message", fn)
    def set_on_printer_connected_fn(self, fn): return self._store("printer_connected", fn)
    def set_on_subscribe_failure_fn(self, fn): return self._store("subscribe_failure", fn)
    def set_server_callback(self, fn): return self._store("server_error", fn)
    def set_queue_on_main_fn(self, fn): return self._store("queue_on_main", fn)

    def _message(self, payload):
        if not self.dev_id:
            return
        text = json.dumps(payload, separators=(",", ":"))
        if self.callbacks.get("local_message") is not None:
            self._emit("local_message", self.dev_id, text)
        else:
            self._emit("message", self.dev_id, text)

    def _snapshot(self):
        with self.status_lock:
            return dict(self.status)

    def _push_status(self, with_type=False):
        snap = self._snapshot()
        if snap:
            self._message(build_push_status(snap, MODEL_ID if with_type else ""))

    def _announce(self):
        if self.dev_id and self.host:
            self._emit("ssdp", json.dumps({
                "dev_id": self.dev_id, "dev_name": DEV_NAME,
                "dev_ip": self.dev_id, "dev_type": MODEL_ID, "dev_signal": "0",
                "connect_type": "lan", "bind_state": "free",
                "sec_link": "secure", "ssdp_version": "v1",
            }))

    def start_discovery(self, start, sending):
        if start:
            self._announce()
        return True

    def get_user_selected_machine(self):
        return self.selected

    def set_user_selected_machine(self, dev_id):
        self.selected = dev_id or ""
        return OK

    def bind_detect(self, dev_ip, sec_link, detect):
        detect.dev_id = self.dev_id or dev_ip
        detect.dev_name = DEV_NAME
        detect.model_id = ""
        detect.version = "moonraker"
        detect.connect_type = "lan"
        detect.bind_state = "free"
        return OK

    def check_cert(self): return OK
    def ping_bind(self, ping_code): return OK
    def bind(self, dev_ip, dev_id, dev_model, sec_link, timezone, improved, update_fn): return OK
    def unbind(self, dev_id): return OK
    def request_bind_ticket(self): return (OK, "")

    def connect_printer(self, params):
        dev_id = getattr(params, "dev_id", "") or ""
        host = getattr(params, "host", "") or ""
        if not dev_id or not host:
            log("connect_printer without dev_id or host")
            return ERR_FAILED
        self.generation += 1
        gen = self.generation
        self.dev_id = dev_id
        self.host, self.port = split_host(host, getattr(params, "port", "") or "")
        self.access_code = getattr(params, "password", "") or ""
        with self.status_lock:
            self.status = {}
        self.status_seen.clear()
        if not self.selected:
            self.selected = dev_id
        threading.Thread(target=self._poll, args=(gen, dev_id, self.host, self.port),
                         name=f"{AGENT_ID}-status", daemon=True).start()
        return OK

    def disconnect_printer(self):
        self.generation += 1
        return OK

    def _poll(self, gen, dev_id, host, port):
        """Polls Moonraker and mirrors it into push_status. Failures are only logged: reporting
        them clears the host's current machine (MoonrakerPrinterAgent does the same)."""
        announced, failures = False, 0
        while gen == self.generation:
            started = time.monotonic()
            try:
                st = query_status(host, port)
                with self.status_lock:
                    self.status = st
                self.status_seen.set()
                failures = 0
                if not announced:
                    announced = True
                    self._announce()
                    self._emit("local_connect", CONNECT_OK, dev_id, "0")
                    self._emit("printer_connected", dev_id)
                    self._send_version()
                    self._push_status(with_type=True)
                    log(f"connected to {host}:{port} as {dev_id}")
                else:
                    self._push_status()
            except Exception as exc:   # bad printer data must not kill the status thread
                failures += 1
                if failures in (1, 10) or failures % 60 == 0:
                    log(f"status from {host}:{port} failed ({exc})")
            delay = POLL_S if failures == 0 else min(30.0, POLL_S * (2 ** min(failures, 4)))
            end = started + delay
            while time.monotonic() < end and gen == self.generation:
                time.sleep(0.2)

    def _send_version(self):
        self._message({"info": {"command": "get_version", "result": "success", "module": [
            {"name": "ota", "sw_ver": "moonraker", "product_name": DEV_NAME}]}})

    # messages from OrcaSlicer
    def send_message(self, dev_id, json_str, qos, flag):
        return self.send_message_to_printer(dev_id, json_str, qos, flag)

    def send_message_to_printer(self, dev_id, json_str, qos, flag):
        try:
            req = json.loads(json_str)
        except ValueError:
            return ERR_FAILED
        if not isinstance(req, dict):
            return ERR_FAILED
        try:
            if (req.get("info") or {}).get("command") == "get_version":
                self._send_version()
                return OK
            if (req.get("system") or {}).get("command") == "get_access_code":
                self._message({"system": {"command": "get_access_code", "access_code": self.access_code}})
                return OK
            if "pushing" in req:
                self._push_status()
                return OK
            body = req.get("print") or {}
            cmd = body.get("command")
            if not cmd or not self.host:
                return OK
            if cmd == "gcode_line":
                lines = [ln.strip() for ln in str(body.get("param") or "").splitlines() if ln.strip()]
                ok = True
                try:
                    if lines:
                        gcode_script(self.host, self.port, "\n".join(lines))
                except OSError as exc:
                    ok = False
                    log(f"gcode_line failed: {exc}")
                reply = {"print": {"command": "gcode_line", "param": body.get("param", ""),
                                   "result": "success" if ok else "failed"}}
                if "sequence_id" in body:
                    reply["print"]["sequence_id"] = body["sequence_id"]
                self._message(reply)
                return OK if ok else ERR_FAILED
            actions = {"pause": "/printer/print/pause", "resume": "/printer/print/resume",
                       "stop": "/printer/print/cancel"}
            if cmd in actions:
                status, _ = mr_request(self.host, self.port, "POST", actions[cmd])
                return OK if status == 200 else ERR_FAILED
            if cmd == "home":
                gcode_script(self.host, self.port, "G28")
                return OK
            if cmd == "set_bed_temp" and (t := temp_target(body.get("temp"), BED_MAX_C)) is not None:
                gcode_script(self.host, self.port, f"M140 S{t}")
                return OK
            if cmd == "set_nozzle_temp" and (t := temp_target(body.get("target_temp"), NOZZLE_MAX_C)) is not None:
                gcode_script(self.host, self.port, f"M104 S{t}")
                return OK
            return OK
        except (OSError, http.client.HTTPException) as exc:
            log(f"command {json_str[:120]!r} failed: {exc}")
            return ERR_FAILED

    # jobs
    def _progress(self, update_fn, stage, code, msg):
        if update_fn is None:
            return
        try:
            update_fn(stage, code, msg)
        except Exception:
            pass

    def _cancelled(self, cancel_fn):
        try:
            return bool(cancel_fn and cancel_fn())
        except Exception:
            return False

    def _upload(self, params, update_fn, cancel_fn):
        try:
            path, member = resolve_gcode(params)
        except (OSError, KeyError, RuntimeError, NotImplementedError, zlib.error, zipfile.BadZipFile) as exc:
            self._progress(update_fn, STAGE_ERROR, 0, f"Cannot read the sliced file: {exc}")
            return "", ERR_FILE_NOT_EXIST
        if not path:
            return "", ERR_FILE_NOT_EXIST
        name = upload_name(getattr(params, "project_name", "") or "", path)
        self._progress(update_fn, STAGE_UPLOAD, 0, "Uploading G-code...")
        error = http_upload(self.host, self.port, path, member, name,
                            progress=lambda pct: self._progress(update_fn, STAGE_UPLOAD, pct, "Uploading G-code..."),
                            cancelled=lambda: self._cancelled(cancel_fn))
        if error == "cancelled":
            return "", ERR_CANCELED
        if error:
            log(f"upload of {name} failed: {error}")
            self._progress(update_fn, STAGE_ERROR, 0, f"Upload failed: {error}")
            return "", ERR_UPLOAD_FAILED
        return name, OK

    def _wait_started(self, name, cancel_fn):
        end = time.monotonic() + START_CONFIRM_S
        while time.monotonic() < end:
            try:
                ps = query_status(self.host, self.port).get("print_stats") or {}
            except (OSError, http.client.HTTPException, ValueError):
                ps = {}
            if ps.get("filename") == name and ps.get("state") in ("printing", "paused"):
                return True
            if ps.get("filename") == name and ps.get("state") in ("error", "cancelled"):
                return False
            if self._cancelled(cancel_fn):
                return False
            time.sleep(1.0)
        return False

    def start_send_gcode_to_sdcard(self, params, update_fn, cancel_fn, wait_fn):
        if not self.host:
            return ERR_FAILED
        if getattr(params, "project_name", "") == "verify_job":
            return OK if self.status_seen.wait(6) else ERR_FAILED
        self._progress(update_fn, STAGE_CREATE, 0, "Preparing...")
        name, code = self._upload(params, update_fn, cancel_fn)
        if code != OK:
            return code
        self._progress(update_fn, STAGE_FINISHED, 100, "File uploaded")
        return OK

    def start_local_print(self, params, update_fn, cancel_fn):
        if not self.host:
            return ERR_FAILED
        self._progress(update_fn, STAGE_CREATE, 0, "Preparing...")
        mapping = parse_mapping(params)
        log(f"send: ams_mapping={getattr(params, 'ams_mapping', '')!r} "
            f"ams_mapping2={getattr(params, 'ams_mapping2', '')!r} use_ams={getattr(params, 'task_use_ams', None)!r}")
        if getattr(params, "task_use_ams", True) is False and not any(isinstance(v, int) for _, v in mapping):
            mapping = [(t, "ext") for t, _ in mapping] or [(0, "ext")]
        try:
            path, member = resolve_gcode(params)
            tools = used_tools(path, member) if path else None
        except (OSError, KeyError, RuntimeError, NotImplementedError, zlib.error, zipfile.BadZipFile):
            tools = None
        commands, error = start_commands(mapping, tools)
        if error:
            log(error)
            self._progress(update_fn, STAGE_ERROR, 0, error)
            return ERR_START_FAILED
        try:
            ps = query_status(self.host, self.port).get("print_stats") or {}
        except (OSError, http.client.HTTPException, ValueError) as exc:
            self._progress(update_fn, STAGE_ERROR, 0, f"Cannot reach the Hi: {exc}")
            return ERR_START_FAILED
        if ps.get("state") in BUSY_STATES:
            self._progress(update_fn, STAGE_ERROR, 0, "The Hi is busy")
            return ERR_START_FAILED
        name, code = self._upload(params, update_fn, cancel_fn)
        if code != OK:
            return code
        if self._cancelled(cancel_fn):
            return ERR_CANCELED
        self._progress(update_fn, STAGE_SENDING, 0, "Starting print...")
        try:
            for cmd in commands:
                log(cmd)
                gcode_script(self.host, self.port, cmd, timeout=30)
            log(f'SDCARD_PRINT_FILE FILENAME="{name}"')
            gcode_script(self.host, self.port, f'SDCARD_PRINT_FILE FILENAME="{name}"', timeout=90)
        except (OSError, http.client.HTTPException) as exc:
            log(f"start of {name} failed: {exc}")
            self._progress(update_fn, STAGE_ERROR, 0, f"Start failed: {exc}")
            return ERR_START_FAILED
        if not self._wait_started(name, cancel_fn):
            msg = (f"Sent {name} and the start, but the Hi did not report printing it within "
                   f"{START_CONFIRM_S:.0f} s. Check the printer's screen.")
            log(msg)
            self._progress(update_fn, STAGE_ERROR, 0, msg)
            return ERR_START_FAILED
        self._progress(update_fn, STAGE_FINISHED, 100, "Print started")
        return OK

    def start_local_print_with_record(self, params, update_fn, cancel_fn, wait_fn):
        return self.start_local_print(params, update_fn, cancel_fn)

    def start_print(self, params, update_fn, cancel_fn, wait_fn):
        return self.start_local_print(params, update_fn, cancel_fn)

    def get_filament_sync_mode(self):
        return pa.FilamentSyncMode.Subscription

    def fetch_filament_info(self, dev_id, sync_mode=None):
        self._push_status()
        return bool(self._snapshot())

    def get_camera_stream_mode(self):
        return pa.CameraStreamMode.None_


@orca.plugin
class CrealityHiPlugin(orca.base):
    def register_capabilities(self):
        try:
            KNOWN_HOSTS = preset_hosts(AGENT_ID)
            orca.request_permissions(
                network_http=[f"http://{h}:{MOONRAKER_PORT}" for h in KNOWN_HOSTS],
                network_socket=[str((h, MOONRAKER_PORT)) for h in KNOWN_HOSTS],
                fs_read=[ORCA_TEMP_TREE],
                threading=True,
            )
        except Exception as exc:
            log(f"request_permissions failed: {exc}")
        orca.register_capability(CrealityHiAgent)
