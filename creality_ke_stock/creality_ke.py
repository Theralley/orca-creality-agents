"""Creality KE (stock firmware) printer agent for OrcaSlicer 2.5.

Why this exists
---------------
OrcaSlicer's "Use printer agents instead of print hosts" switch (Preferences > Developer) is
global. The Creality Hi needs it on, because only the crealityprint agent drives its CFS box.
With it on, a printer whose preset names no agent falls to the built-in "orca" agent, which
never connects, so the Ender-3 V3 KE's print dialog waited forever. Every built-in agent that
could reach a Creality printer (moonraker, crealityprint) needs Moonraker, and the stock KE has
none: only HTTP on :80 and a JSON WebSocket on :9999.

This agent speaks the KE's own protocol, the one Creality Print and OrcaSlicer's legacy
CrealityPrint print host use (src/slic3r/Utils/CrealityPrint.cpp, v2.5.1):

* status    ws://<ip>:9999 pushes JSON (full status on connect, deltas after). Text
            "heart_beat" messages must be answered with "ok" or the printer drops the socket.
* upload    POST http://<ip>/upload/<name>, multipart field "file" -> {"code": 200}
* start     ws {"method":"set","params":{"opGcodeFile":"printprt:/usr/data/printer_data/gcodes/<name>"}}
            on its own connection; the firmware closes that socket after a start.
* control   ws set {"pause":1|0}, {"stop":1}, {"gcodeCmd":"<line>"}

It turns that status into the Bambu-style "push_status" JSON OrcaSlicer's device code reads,
the way MoonrakerPrinterAgent does: a full message (msg 0) every few seconds, storage reported
in both "sdcard" and home_flag bits 8-9 (or the send dialog blocks), and a get_version reply
(or the device never counts as ready).

External spool: the KE cannot tell what filament is loaded, so it reports none, and the send
dialog then warns "The type of external filament is unknown or does not match" on every job
(SelectMachine.cpp compares the virtual slot's type with the sliced filament). The agent reports
the external spool itself as "vt_tray": PETG by default (every KE preset is PETG), or whatever was
last set for the external spool in OrcaSlicer (an "ams_filament_setting" for ams_id 254/255),
kept in SPOOL_FILE.

OrcaSlicer's plugin audit (docs/HLSD/plugin-permissions.md, v2.5.1): the agent runs its jobs off
the main thread, where a file create or delete (tempfile.mkstemp, os.remove) is always denied
and cannot be granted. So the plate's G-code is streamed straight out of the .gcode.3mf bundle
into the upload, never through a temp file; the bundle's folder tree is a declared fs_read grant.

Setup: activate the plugin in OrcaSlicer's Plugins dialog, then in the KE printer preset set
Basic information > Advanced > Printer Agent to "Creality KE (stock firmware)" and keep
print_host = the KE's address. Source: https://github.com/Theralley/orca-creality-agents
"""

# /// script
# requires-python = ">=3.12"
# dependencies = []
#
# [tool.orcaslicer.plugin]
# name = "Creality KE stock-firmware agent"
# description = "Send and print to a stock-firmware Creality Ender-3 V3 KE (HTTP :80 + WebSocket :9999) with printer agents enabled."
# author = "Theralley"
# version = "1.0.5"
# ///

import base64
import contextlib
import glob
import http.client
import json
import math
import os
import re
import socket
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

AGENT_ID = "creality_ke_stock"
AGENT_NAME = "Creality KE (stock firmware)"
AGENT_VERSION = "1.0.5"
WS_PORT = 9999
# The vendor model id of OrcaSlicer's "Creality Ender-3 V3 KE" machine model. The print dialog blocks
# ("incompatible printer") unless the device's printer_type equals the preset's model id, and a
# print-host device is created with the preset's model *name*; MoonrakerPrinterAgent fixes that by
# announcing dev_type = model id over the discovery callback, and so does this agent.
MODEL_ID = "Creality-Ender3-V3-KE"
CAMERA_PORT = 8080
GCODE_DIR = "/usr/data/printer_data/gcodes"   # F005 keeps G-code under /usr/data, not /mnt/UDISK
PUSH_EVERY_S = 3.0        # MachineObject::HasRecentLanMessage() counts only the last 5 s
PUSH_MIN_GAP_S = 1.0      # the KE sends deltas often while printing; do not flood the UI thread
START_CONFIRM_S = 25.0
NOZZLE_MAX_C, BED_MAX_C = 300, 110
MAX_FRAME = 4 << 20      # largest WebSocket frame accepted from the printer (status JSON is a few kB)
# External spool reported to the send dialog (see the module docstring). Kept beside this file:
# OrcaSlicer's data folder is the one place a plugin may create and replace files without a
# prompt (the temp dir is not: fs_readwrite on a folder covers only the folder itself).
SPOOL_FILE = os.path.join(os.path.dirname(os.path.abspath(globals().get("__file__") or ".")), "ke-spool.json")
# Where OrcaSlicer puts the sliced plate it hands to the agent: <TMPDIR>/orcaslicer_<uid>/
# orcaslicer_model/<day>/<time#pid#id>/Metadata/.<pid>.<n>.3mf (Model::get_backup_path, v2.5.1).
# The path changes with every session, so the plugin asks for the whole tree once, at load.
ORCA_TEMP_TREE = os.path.join(tempfile.gettempdir(), f"orcaslicer_{os.getuid()}", "*")
DEFAULT_SPOOL = {"tray_type": "PETG", "tray_info_idx": "", "tray_color": "FFFFFFFF",
                 "nozzle_temp_min": 230, "nozzle_temp_max": 260}
EXT_SPOOL_IDS = (254, 255)  # VIRTUAL_TRAY_DEPUTY_ID / VIRTUAL_TRAY_MAIN_ID

# Return codes and stages (src/slic3r/Utils/bambu_networking.hpp)
OK = 0
ERR_FAILED = -1
ERR_FILE_NOT_EXIST = -14
ERR_CANCELED = -18
ERR_UPLOAD_FAILED = -4020
ERR_START_FAILED = -4030
ERR_NOT_SUPPORTED = -7010
STAGE_CREATE, STAGE_UPLOAD, STAGE_SENDING, STAGE_FINISHED, STAGE_ERROR = 0, 1, 3, 6, 7
CONNECT_OK = 0

# KE "state": 0 stopped, 1 printing, 2 complete, 3 failed (also shown while pre-heating before a
# job really starts), 4 aborted, 5 paused.
BUSY_STATES = {1, 5}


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


# --- WebSocket client (stdlib only) -------------------------------------------------------

class WS:
    """Minimal client for the KE's :9999 socket: text frames out (masked), frames in."""

    def __init__(self, host, port=None, timeout=5.0):
        port = port or WS_PORT
        self.sock = socket.create_connection((host, port), timeout=timeout)
        key = base64.b64encode(os.urandom(16)).decode()
        self.sock.sendall((f"GET / HTTP/1.1\r\nHost: {host}:{port}\r\nUpgrade: websocket\r\n"
                           f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\n"
                           "Sec-WebSocket-Version: 13\r\n\r\n").encode())
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise OSError("WebSocket handshake closed")
            buf += chunk
            if len(buf) > 65536:
                raise OSError("WebSocket handshake too long")
        if b" 101 " not in buf.split(b"\r\n", 1)[0]:
            raise OSError("no WebSocket upgrade from the printer")
        self.buf = buf.split(b"\r\n\r\n", 1)[1]
        self.lock = threading.Lock()

    def _frame(self, opcode, data):
        mask = os.urandom(4)
        n = len(data)
        if n < 126:
            head = bytes([0x80 | opcode, 0x80 | n])
        elif n < 65536:
            head = bytes([0x80 | opcode, 0x80 | 126]) + n.to_bytes(2, "big")
        else:
            head = bytes([0x80 | opcode, 0x80 | 127]) + n.to_bytes(8, "big")
        with self.lock:
            self.sock.sendall(head + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(data)))

    def send_text(self, text):
        self._frame(0x1, text.encode())

    def send_json(self, obj):
        self.send_text(json.dumps(obj, separators=(",", ":")))

    def recv(self, timeout):
        """Next (opcode, payload) or None on timeout. Raises OSError when the socket closes."""
        end = time.monotonic() + timeout
        while True:
            if len(self.buf) >= 2:
                ln, i = self.buf[1] & 0x7F, 2
                if ln == 126 and len(self.buf) >= 4:
                    ln, i = int.from_bytes(self.buf[2:4], "big"), 4
                elif ln == 127 and len(self.buf) >= 10:
                    ln, i = int.from_bytes(self.buf[2:10], "big"), 10
                elif ln >= 126:
                    ln = None
                if ln is not None and ln > MAX_FRAME:
                    raise OSError(f"WebSocket frame too large ({ln} bytes)")
                if ln is not None and len(self.buf) >= i + ln:
                    op, payload = self.buf[0] & 0x0F, self.buf[i:i + ln]
                    self.buf = self.buf[i + ln:]
                    if op == 0x8:
                        raise OSError("printer closed the WebSocket")
                    if op == 0x9:          # ping -> pong
                        self._frame(0xA, payload)
                        continue
                    return op, payload
            left = end - time.monotonic()
            if left <= 0:
                return None
            self.sock.settimeout(min(left, 0.5))
            try:
                chunk = self.sock.recv(1 << 16)
            except socket.timeout:
                continue
            if not chunk:
                raise OSError("printer closed the WebSocket")
            self.buf += chunk

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass


def ws_command(host, params, settle=1.0):
    """One `set` command on its own connection, the way Creality Print sends a start."""
    ws = WS(host)
    try:
        ws.send_json({"method": "set", "params": params})
        end = time.monotonic() + settle
        while time.monotonic() < end:
            try:
                msg = ws.recv(end - time.monotonic())
            except OSError:
                break                    # the KE closes after a start; that is not a failure
            if msg and msg[0] == 0x1 and b"heart_beat" in msg[1]:
                ws.send_text("ok")
    finally:
        ws.close()


# --- G-code file handling -----------------------------------------------------------------

def upload_name(name, source):
    """A stored name the KE can start: like OrcaSlicer's UploadFile::upload_name, plus the
    CrealityPrint host's spaces-to-underscores."""
    if not name:
        name = os.path.basename(source)
    for ext in (".3mf", ".gcode"):
        if name.lower().endswith(ext):
            name = name[: -len(ext)]
    name = re.sub(r'[\x00-\x1f\x7f"#;*/\\ ]', "_", name).lstrip(". ")
    name = name.encode()[:240].decode(errors="ignore") or "print"
    return name + ".gcode"


def resolve_gcode(params):
    """(path, member) of the plate G-code to send: the file OrcaSlicer passed and, for a
    .gcode.3mf bundle (`filename`; sometimes plain G-code in `dst_file`), the plate's entry
    inside it ("" for plain G-code). ("", "") when there is nothing safe to send. Reads only:
    the KE prints plain G-code, and open_gcode() streams it out of the bundle."""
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
        if len(plates) != 1:          # another plate's G-code would print the wrong part
            log(f"no G-code for plate {plate} in {path} (found {plates})")
            return "", ""
        wanted = plates[0]
    return path, wanted


@contextlib.contextmanager
def open_gcode(path, member=""):
    """Yields (readable stream, size in bytes) of the G-code, straight out of the bundle."""
    if not member:
        with open(path, "rb") as f:
            yield f, os.fstat(f.fileno()).st_size
        return
    with zipfile.ZipFile(path) as z:
        info = z.getinfo(member)
        with z.open(info) as src:
            yield src, info.file_size


def http_upload(host, port, path, member, stored_name, progress=None, cancelled=None):
    """POST http://<host>/upload/<name> as multipart field "file" (Creality Print does
    the same), streaming the G-code from open_gcode(path, member). Returns None on success or an
    error string."""
    boundary = uuid.uuid4().hex
    head = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; "
            f"filename=\"{stored_name}\"\r\nContent-Type: application/octet-stream\r\n\r\n").encode()
    tail = f"\r\n--{boundary}--\r\n".encode()
    conn = http.client.HTTPConnection(host, _int(port, 80) or 80, timeout=60)
    try:
        with open_gcode(path, member) as (f, size):
            conn.putrequest("POST", "/upload/" + urllib.parse.quote(stored_name))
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
            if resp.status != 200:
                return f"HTTP {resp.status}: {body[:200]!r}"
            try:
                code = json.loads(body).get("code")
            except (ValueError, AttributeError):
                code = None
            if code != 200:
                return f"printer answered {body[:200]!r}"
            return None
    except (OSError, KeyError, RuntimeError, NotImplementedError, zlib.error, zipfile.BadZipFile, http.client.HTTPException) as exc:
        return f"{type(exc).__name__}: {exc}"
    finally:
        conn.close()


# --- status mapping -----------------------------------------------------------------------

def gcode_state(status):
    state = _int(status.get("state"), 0)
    err = status.get("err")
    failed = bool(err.get("key")) if isinstance(err, dict) else False
    if state == 1:
        return "RUNNING", 1
    if state == 5:
        return "PAUSE", 2
    if state == 2:
        return "FINISH", 3
    if state == 3:
        # also shown while the KE pre-heats before a job really starts
        return ("FAILED", 4) if failed else ("PREPARE", 1)
    return ("FAILED", 4) if failed else ("IDLE", 0)


def load_spool(path=None):
    """The external spool last set in OrcaSlicer, else DEFAULT_SPOOL."""
    spool = dict(DEFAULT_SPOOL)
    try:
        with open(path or SPOOL_FILE, encoding="utf-8") as fh:
            saved = json.load(fh)
        if isinstance(saved, dict):
            for key in spool:
                if isinstance(saved.get(key), type(spool[key])):
                    spool[key] = saved[key]
    except (OSError, ValueError):
        pass
    return spool


def save_spool(spool, path=None):
    path = path or SPOOL_FILE
    try:
        tmp = f"{path}.{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(spool, fh)
        os.replace(tmp, path)
    except OSError as exc:
        log(f"could not save the external spool to {path}: {exc}")


def merge_spool_setting(spool, body):
    """Applies an ams_filament_setting to the spool. Empty or zero fields keep the old value:
    OrcaSlicer also sends this command for a colour-only change, with tray_type ""."""
    new = dict(spool)
    for key in ("tray_type", "tray_info_idx", "tray_color"):
        value = body.get(key)
        if isinstance(value, str) and value.strip():
            new[key] = value.strip()
    if isinstance(body.get("tray_type"), str) and body["tray_type"].strip():
        new["tray_info_idx"] = str(body.get("tray_info_idx") or "").strip()  # never pair a new type with an old id
    for key in ("nozzle_temp_min", "nozzle_temp_max"):
        value = _int(body.get(key), 0)
        if value > 0:
            new[key] = value
    return new


def vt_tray(spool):
    """The external spool in the Bambu "vt_tray" shape MachineObject::parse_vt_tray reads.
    Every value is a string there; a number would throw inside OrcaSlicer's parser."""
    color = str(spool.get("tray_color") or "FFFFFFFF")
    return {
        "id": "255",
        "tag_uid": "0",
        "tray_info_idx": str(spool.get("tray_info_idx") or ""),
        "tray_type": str(spool.get("tray_type") or ""),
        "tray_color": color,
        "cols": [color],
        "nozzle_temp_min": str(_int(spool.get("nozzle_temp_min"), 0)),
        "nozzle_temp_max": str(_int(spool.get("nozzle_temp_max"), 0)),
    }


def build_push_status(status, printer_type="", spool=None):
    """MoonrakerPrinterAgent::build_print_payload_locked(), fed from the KE's own keys."""
    state, stage = gcode_state(status)
    home = 1 << 8                                   # storage: HAS_SDCARD_NORMAL in bits 8-9
    homed = str(status.get("autohome") or "")
    for bit, axis in ((1, "X"), (2, "Y"), (4, "Z")):
        if f"{axis}:1" in homed:
            home |= bit
    p = {
        "command": "push_status",
        "msg": 0,
        "support_mqtt_alive": True,
        "gcode_state": state,
        "mc_print_stage": stage,
        "mc_print_error_code": 0,                   # a non-zero value raises a generic HMS dialog
        "print_error": 0,
        "sdcard": True,
        "home_flag": home,
        "nozzle_temp_range": [0, _int(status.get("maxNozzleTemp"), 300)],
        "bed_temp_range": [0, _int(status.get("maxBedTemp"), 100)],
        "support_send_to_sd": True,
        "support_bed_leveling": 0,
        "nozzle_temper": _num(status.get("nozzleTemp")),
        "nozzle_target_temper": _num(status.get("targetNozzleTemp")),
        "bed_temper": _num(status.get("bedTemp0")),
        "bed_target_temper": _num(status.get("targetBedTemp0")),
    }
    if printer_type:
        p["printer_type"] = printer_type
    if spool is not None:
        p["vt_tray"] = vt_tray(spool)
    name = str(status.get("printFileName") or "").rsplit("/", 1)[-1]
    if name:
        p["subtask_name"] = name
        p["gcode_file"] = name
    if state in ("RUNNING", "PAUSE", "FINISH"):
        p["mc_percent"] = max(0, min(100, _int(status.get("printProgress"), 0)))
        p["mc_remaining_time"] = max(0, _int(status.get("printLeftTime"), 0) // 60)
        p["layer_num"] = _int(status.get("layer"), 0)
        p["total_layer_num"] = _int(status.get("TotalLayer"), 0)
    return {"print": p, "t_utc": int(time.time() * 1000)}


def firmware_version(status):
    m = re.search(r"DWIN sw ver:([^;]*)", str(status.get("modelVersion") or ""))
    return (m.group(1) if m else "") or "stock"


# --- the agent ----------------------------------------------------------------------------

class CrealityKEAgent(pa.PrinterAgentBase):
    def __init__(self):
        super().__init__()
        self.callbacks = {}
        self.selected = ""
        self.dev_id = ""
        self.host = ""
        self.port = ""
        self.access_code = ""
        self.status = {}
        self.status_lock = threading.Lock()
        self.status_seen = threading.Event()
        self.generation = 0
        self.stream_ws = None
        self.spool = load_spool()
        log(f"external spool {self.spool['tray_type']} ({SPOOL_FILE})")

    # identity
    def get_name(self):
        return AGENT_NAME

    def get_agent_info(self):
        return pa.AgentInfo(AGENT_ID, AGENT_NAME, AGENT_VERSION,
                            "Stock-firmware Creality Ender-3 V3 KE over HTTP :80 and WebSocket :9999")

    # host callbacks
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
        """Status and replies go to the LAN message callback, as MoonrakerPrinterAgent does."""
        if not self.dev_id:
            return
        text = json.dumps(payload, separators=(",", ":"))
        if self.callbacks.get("local_message") is not None:
            self._emit("local_message", self.dev_id, text)
        else:
            self._emit("message", self.dev_id, text)

    def _push_status(self, with_type=False):
        with self.status_lock:
            snapshot = dict(self.status)
        if snapshot:
            self._message(build_push_status(snapshot, MODEL_ID if with_type else "", self.spool))

    def _snapshot(self):
        with self.status_lock:
            return dict(self.status)

    # discovery and selection
    def _announce(self):
        """Discovery message for the connected KE; its dev_type sets the device's printer_type."""
        if self.dev_id and self.host:
            self._emit("ssdp", json.dumps({
                "dev_id": self.dev_id, "dev_name": "Ender-3 V3 KE",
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
        detect.dev_name = "Ender-3 V3 KE"
        detect.model_id = ""
        detect.version = firmware_version(self._snapshot())
        detect.connect_type = "lan"
        detect.bind_state = "free"
        return OK

    def check_cert(self): return OK
    def ping_bind(self, ping_code): return OK
    def bind(self, dev_ip, dev_id, dev_model, sec_link, timezone, improved, update_fn): return OK
    def unbind(self, dev_id): return OK
    def request_bind_ticket(self): return (OK, "")

    # connection
    def connect_printer(self, params):
        dev_id = getattr(params, "dev_id", "") or ""
        host = getattr(params, "host", "") or ""
        if not dev_id or not host:
            log("connect_printer without dev_id or host")
            return ERR_FAILED
        self.generation += 1
        gen = self.generation
        self._close_stream()
        self.dev_id, self.host = dev_id, host
        self.port = getattr(params, "port", "") or ""
        self.access_code = getattr(params, "password", "") or ""
        with self.status_lock:
            self.status = {}
        self.status_seen.clear()
        if not self.selected:
            self.selected = dev_id
        threading.Thread(target=self._stream, args=(gen, dev_id, host),
                         name=f"{AGENT_ID}-status", daemon=True).start()
        return OK

    def disconnect_printer(self):
        self.generation += 1
        self._close_stream()
        return OK

    def _close_stream(self):
        ws, self.stream_ws = self.stream_ws, None
        if ws is not None:
            ws.close()

    def _stream(self, gen, dev_id, host):
        """Keeps one status socket open, mirrors the KE into push_status, reconnects with backoff.
        A failure is never reported to the host: that clears its current machine (the Moonraker
        agent does the same)."""
        attempt, announced = 0, False
        while gen == self.generation:
            try:
                ws = WS(host)
            except OSError as exc:
                delay = min(30.0, 1.0 * (2 ** min(attempt, 5)))
                log(f"cannot reach {host}:{WS_PORT} ({exc}); retrying in {delay:.0f} s")
                attempt += 1
                end = time.monotonic() + delay
                while time.monotonic() < end and gen == self.generation:
                    time.sleep(0.2)
                continue
            if gen != self.generation:
                ws.close()
                return
            self.stream_ws = ws
            attempt = 0
            last_push = 0.0
            pending = False
            try:
                while gen == self.generation:
                    msg = ws.recv(0.5)
                    changed = False
                    if msg and msg[0] == 0x1:
                        text = msg[1]
                        if b"heart_beat" in text:
                            ws.send_text("ok")
                        else:
                            try:
                                data = json.loads(text)
                            except ValueError:
                                data = None
                            if isinstance(data, dict):
                                with self.status_lock:
                                    self.status.update(data)
                                changed = True
                                self.status_seen.set()
                    if self.status_seen.is_set() and not announced:
                        announced = True
                        self._announce()
                        self._emit("local_connect", CONNECT_OK, dev_id, "0")
                        self._emit("printer_connected", dev_id)
                        self._send_version()
                        self._push_status(with_type=True)
                        log(f"connected to {host} as {dev_id}")
                    now = time.monotonic()
                    pending = pending or changed
                    due = now - last_push >= (PUSH_MIN_GAP_S if pending else PUSH_EVERY_S)
                    if self.status_seen.is_set() and due:
                        self._push_status()
                        last_push, pending = now, False
            except Exception as exc:   # bad printer data must not kill the status thread
                if gen == self.generation:
                    log(f"status socket to {host} dropped ({exc!r}); reconnecting")
            finally:
                ws.close()
                if self.stream_ws is ws:
                    self.stream_ws = None

    def _send_version(self):
        self._message({"info": {"command": "get_version", "result": "success", "module": [
            {"name": "ota", "sw_ver": firmware_version(self._snapshot()),
             "product_name": "Ender-3 V3 KE"}]}})

    # messages from OrcaSlicer (Bambu-style JSON)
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
                self._message({"system": {"command": "get_access_code",
                                          "access_code": self.access_code}})
                return OK
            if "pushing" in req:
                self._push_status()
                return OK
            cmd = (req.get("print") or {}).get("command")
            body = req.get("print") or {}
            if cmd == "ams_filament_setting":
                # Only the external spool exists on a KE; it lives here, not on the printer.
                if _int(body.get("ams_id"), -1) not in EXT_SPOOL_IDS:
                    return OK
                self.spool = merge_spool_setting(self.spool, body)
                save_spool(self.spool)
                self._push_status()
                return OK
            if not cmd or not self.host:
                return OK
            if cmd == "gcode_line":
                lines = [ln.strip() for ln in str(body.get("param") or "").splitlines() if ln.strip()]
                ok = True
                for line in lines:
                    try:
                        ws_command(self.host, {"gcodeCmd": line}, settle=0.3)
                    except OSError as exc:
                        ok = False
                        log(f"gcode_line {line!r} failed: {exc}")
                reply = {"print": {"command": "gcode_line", "param": body.get("param", ""),
                                   "result": "success" if ok else "failed"}}
                if "sequence_id" in body:
                    reply["print"]["sequence_id"] = body["sequence_id"]
                self._message(reply)
                return OK if ok else ERR_FAILED
            simple = {
                "pause": {"pause": 1},
                "resume": {"pause": 0},
                "stop": {"stop": 1},
                "home": {"gcodeCmd": "G28"},
            }
            if cmd in simple:
                ws_command(self.host, simple[cmd])
                return OK
            if cmd == "set_bed_temp" and (t := temp_target(body.get("temp"), BED_MAX_C)) is not None:
                ws_command(self.host, {"gcodeCmd": f"M140 S{t}"})
                return OK
            if cmd == "set_nozzle_temp" and (t := temp_target(body.get("target_temp"), NOZZLE_MAX_C)) is not None:
                ws_command(self.host, {"gcodeCmd": f"M104 S{t}"})
                return OK
            return OK
        except OSError as exc:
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

    def _wait_started(self, name, cancel_fn):
        """True once the status stream shows the KE working on `name`."""
        end = time.monotonic() + START_CONFIRM_S
        while time.monotonic() < end:
            s = self._snapshot()
            err = s.get("err") or {}
            running_file = str(s.get("printFileName") or "")
            state = _int(s.get("state"), -1)
            if running_file.endswith("/" + name) and state in (1, 3, 5) and not err.get("key"):
                return True
            if running_file.endswith("/" + name) and err.get("key"):
                return False
            if cancel_fn is not None:
                try:
                    if cancel_fn():
                        return False
                except Exception:
                    pass
            time.sleep(0.5)
        return False

    def _upload(self, params, update_fn, cancel_fn):
        """(stored_name, error_code). Uploads the plate G-code; never starts it."""
        try:
            path, member = resolve_gcode(params)
        except (OSError, KeyError, RuntimeError, NotImplementedError, zlib.error, zipfile.BadZipFile) as exc:
            log(f"cannot read the sliced file: {exc}")
            self._progress(update_fn, STAGE_ERROR, 0, f"Cannot read the sliced file: {exc}")
            return "", ERR_FILE_NOT_EXIST
        if not path:
            return "", ERR_FILE_NOT_EXIST
        name = upload_name(getattr(params, "project_name", "") or "", path)
        self._progress(update_fn, STAGE_UPLOAD, 0, "Uploading G-code...")

        def cancelled():
            try:
                return bool(cancel_fn and cancel_fn())
            except Exception:
                return False

        error = http_upload(self.host, self.port if self.port not in ("", "9999") else 80,
                            path, member, name,
                            progress=lambda pct: self._progress(update_fn, STAGE_UPLOAD, pct,
                                                                "Uploading G-code..."),
                            cancelled=cancelled)
        if error == "cancelled":
            return "", ERR_CANCELED
        if error:
            log(f"upload of {name} to {self.host} failed: {error}")
            self._progress(update_fn, STAGE_ERROR, 0, f"Upload failed: {error}")
            return "", ERR_UPLOAD_FAILED
        return name, OK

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
        s = self._snapshot()
        if _int(s.get("state"), -1) in BUSY_STATES:
            self._progress(update_fn, STAGE_ERROR, 0, "The KE is busy")
            return ERR_START_FAILED
        name, code = self._upload(params, update_fn, cancel_fn)
        if code != OK:
            return code
        try:
            if cancel_fn and cancel_fn():
                return ERR_CANCELED
        except Exception:
            pass
        self._progress(update_fn, STAGE_SENDING, 0, "Starting print...")
        try:
            ws_command(self.host, {"opGcodeFile": f"printprt:{GCODE_DIR}/{name}"})
        except OSError as exc:
            log(f"start of {name} failed: {exc}")
            self._progress(update_fn, STAGE_ERROR, 0, f"Start failed: {exc}")
            return ERR_START_FAILED
        if not self._wait_started(name, cancel_fn):
            msg = (f"Sent {name} and the start command, but the KE did not report printing it "
                   f"within {START_CONFIRM_S:.0f} s. Check the printer's screen.")
            log(msg)
            self._progress(update_fn, STAGE_ERROR, 0, msg)
            return ERR_START_FAILED
        self._progress(update_fn, STAGE_FINISHED, 100, "Print started")
        return OK

    def start_local_print_with_record(self, params, update_fn, cancel_fn, wait_fn):
        return self.start_local_print(params, update_fn, cancel_fn)

    def start_print(self, params, update_fn, cancel_fn, wait_fn):
        return self.start_local_print(params, update_fn, cancel_fn)

    def start_sdcard_print(self, params, update_fn, cancel_fn):
        """Print a file already stored on the KE."""
        if not self.host:
            return ERR_FAILED
        name = os.path.basename(getattr(params, "dst_file", "") or getattr(params, "filename", "") or "")
        if not name or not re.fullmatch(r"[^\x00-\x1f\x7f/\\]+\.gcode", name) or name.startswith("."):
            return ERR_FILE_NOT_EXIST
        if _int(self._snapshot().get("state"), -1) in BUSY_STATES:
            return ERR_START_FAILED
        try:
            ws_command(self.host, {"opGcodeFile": f"printprt:{GCODE_DIR}/{name}"})
        except OSError as exc:
            log(f"start of stored {name} failed: {exc}")
            return ERR_START_FAILED
        return OK if self._wait_started(name, cancel_fn) else ERR_START_FAILED

    # optional features
    def get_filament_sync_mode(self):
        return pa.FilamentSyncMode.None_

    def get_camera_stream_mode(self):
        return pa.CameraStreamMode.HTTP

    def get_camera_url(self):
        return f"http://{self.host}:{CAMERA_PORT}/?action=stream" if self.host else ""


@orca.plugin
class CrealityKEPlugin(orca.base):
    def register_capabilities(self):
        try:
            KNOWN_HOSTS = preset_hosts(AGENT_ID)
            orca.request_permissions(
                network_http=[f"http://{h}" for h in KNOWN_HOSTS],
                network_socket=[str((h, p)) for h in KNOWN_HOSTS for p in (WS_PORT, 80)],
                fs_read=[ORCA_TEMP_TREE],
                threading=True,
            )
        except Exception as exc:
            log(f"request_permissions failed: {exc}")
        orca.register_capability(CrealityKEAgent)
