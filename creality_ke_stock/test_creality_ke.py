"""Tests for creality_ke.py outside OrcaSlicer.

    python3 -I test_creality_ke.py            # offline: stub orca module + a fake KE on localhost
    python3 -I test_creality_ke.py --live IP  # also read-only status against the real KE (no upload, no start)

The fake KE mirrors what the real one does: full status on connect, deltas after, "heart_beat"
text that wants "ok", HTTP multipart upload answering {"code": 200}, and a socket closed right
after an opGcodeFile start.
"""
import base64
import hashlib
import http.server
import importlib.util
import json
import os
import socket
import sys
import tempfile
import threading
import time
import types
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))


# --- stub orca module ---------------------------------------------------------------------

def install_stub_orca():
    orca = types.ModuleType("orca")
    pa = types.ModuleType("orca.printer_agent")

    class PrinterAgentBase:
        def __init__(self):
            pass

    class AgentInfo:
        def __init__(self, id="", name="", version="", description=""):
            self.id, self.name, self.version, self.description = id, name, version, description

    class FilamentSyncMode:
        None_, Subscription, Pull = "none", "subscription", "pull"

    class CameraStreamMode:
        None_, HTTP, HTTPS, HTTP_SNAPSHOT, RTSP = "none", "http", "https", "snapshot", "rtsp"

    pa.PrinterAgentBase, pa.AgentInfo = PrinterAgentBase, AgentInfo
    pa.FilamentSyncMode, pa.CameraStreamMode = FilamentSyncMode, CameraStreamMode
    orca.printer_agent = pa
    orca.base = type("base", (), {})
    orca.registered, orca.permissions, orca.plugins = [], {}, []
    orca.plugin = lambda cls: (orca.plugins.append(cls), cls)[1]
    orca.register_capability = orca.registered.append
    orca.request_permissions = lambda **kw: orca.permissions.update(kw)
    sys.modules["orca"] = orca
    sys.modules["orca.printer_agent"] = pa
    return orca


def load_plugin():
    spec = importlib.util.spec_from_file_location("creality_ke", os.path.join(HERE, "creality_ke.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# --- fake KE ------------------------------------------------------------------------------

FULL_STATUS = {"state": 4, "err": {"errcode": 0, "key": 0}, "nozzleTemp": "25.0", "targetNozzleTemp": 0,
               "bedTemp0": "24.9", "targetBedTemp0": 0, "printFileName": "", "printProgress": 0,
               "autohome": "X:0 Y:0 Z:0", "maxNozzleTemp": 300, "maxBedTemp": 100,
               "modelVersion": "printer hw ver:;printer sw ver:;DWIN hw ver:F005;DWIN sw ver:V1.1.0.15;"}


class FakeKE:
    def __init__(self):
        self.status = dict(FULL_STATUS)
        self.uploads = {}
        self.commands = []
        self.heartbeat_acks = 0
        self.clients = []
        self.lock = threading.Lock()
        self.ws_sock = socket.socket()
        self.ws_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.ws_sock.bind(("127.0.0.1", 0))
        self.ws_sock.listen(8)
        self.ws_port = self.ws_sock.getsockname()[1]
        fake = self

        class Upload(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                boundary = self.headers["Content-Type"].split("boundary=")[1].encode()
                part = body.split(b"--" + boundary)[1]
                head, data = part.split(b"\r\n\r\n", 1)
                data = data[:-2]   # trailing \r\n before the closing boundary
                fake.uploads[self.path] = (head.decode(), data)
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"code": 200}')

        self.http = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Upload)
        self.http_port = self.http.server_address[1]
        threading.Thread(target=self.http.serve_forever, daemon=True).start()
        threading.Thread(target=self._accept, daemon=True).start()

    @staticmethod
    def _send(conn, text):
        data = text.encode()
        n = len(data)
        head = bytes([0x81, n]) if n < 126 else bytes([0x81, 126]) + n.to_bytes(2, "big")
        conn.sendall(head + data)

    def broadcast(self, obj):
        with self.lock:
            for c in list(self.clients):
                try:
                    self._send(c, json.dumps(obj))
                except OSError:
                    self.clients.remove(c)

    def _accept(self):
        while True:
            conn, _ = self.ws_sock.accept()
            threading.Thread(target=self._client, args=(conn,), daemon=True).start()

    def _client(self, conn):
        req = b""
        while b"\r\n\r\n" not in req:
            req += conn.recv(4096)
        key = [l.split(b": ")[1] for l in req.split(b"\r\n") if l.lower().startswith(b"sec-websocket-key")][0]
        accept = base64.b64encode(hashlib.sha1(key + b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11").digest())
        conn.sendall(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                     b"Sec-WebSocket-Accept: " + accept + b"\r\n\r\n")
        with self.lock:
            self.clients.append(conn)
        self._send(conn, json.dumps(self.status))
        self._send(conn, "heart_beat")
        buf = b""
        try:
            while True:
                chunk = conn.recv(65536)
                if not chunk:
                    return
                buf += chunk
                while len(buf) >= 2:
                    ln, i = buf[1] & 0x7F, 2
                    if ln == 126:
                        ln, i = int.from_bytes(buf[2:4], "big"), 4
                    if len(buf) < i + 4 + ln:
                        break
                    mask, payload = buf[i:i + 4], buf[i + 4:i + 4 + ln]
                    buf = buf[i + 4 + ln:]
                    text = bytes(b ^ mask[k % 4] for k, b in enumerate(payload)).decode()
                    if text == "ok":
                        self.heartbeat_acks += 1
                        continue
                    msg = json.loads(text)
                    self.commands.append(msg)
                    params = msg.get("params", {})
                    if "opGcodeFile" in params:
                        path = params["opGcodeFile"].split(":", 1)[1]
                        self.status.update(state=1, printFileName=path, printProgress=0)
                        conn.close()      # K1-family firmware closes the socket after a start
                        with self.lock:
                            if conn in self.clients:
                                self.clients.remove(conn)
                        time.sleep(0.3)
                        self.broadcast({"state": 1, "printFileName": path})
                        return
        except OSError:
            return


# --- helpers ------------------------------------------------------------------------------

class Params(types.SimpleNamespace):
    pass


class Recorder:
    def __init__(self):
        self.events = []

    def fn(self, key):
        return lambda *a: self.events.append((time.monotonic(), key, a))

    def messages(self):
        return [(t, json.loads(a[1])) for t, k, a in self.events if k == "local_message"]


def attach(agent, rec):
    for key in ("ssdp", "local_connect", "local_message", "message", "user_message",
                "printer_connected", "subscribe_failure", "server_error", "queue_on_main"):
        setter = {"ssdp": "set_on_ssdp_msg_fn", "server_error": "set_server_callback",
                  "queue_on_main": "set_queue_on_main_fn"}.get(key, f"set_on_{key}_fn")
        assert getattr(agent, setter)(rec.fn(key)) == 0, setter


FAILS = []


def check(cond, what):
    print(("  ok   " if cond else "  FAIL ") + what)
    if not cond:
        FAILS.append(what)


# --- offline tests ------------------------------------------------------------------------

def offline(mod, orca):

    print("hardening")
    check(mod.temp_target(float("inf"), 300) is None and mod.temp_target(float("nan"), 300) is None,
          "non-finite temperature refused")
    check(mod.temp_target(999, 300) == 300 and mod.temp_target(-5, 110) == 0 and mod.temp_target(215.7, 300) == 215,
          "temperature clamped and truncated")
    check(mod.temp_target(True, 300) is None and mod.temp_target("200", 300) is None, "non-number temperature refused")
    bad_dir = tempfile.mkdtemp(prefix="orca-bad-")
    bad_machine = os.path.join(bad_dir, "user", "default", "machine")
    os.makedirs(bad_machine)
    with open(os.path.join(bad_machine, "a.json"), "w") as f:
        json.dump({"printer_agent": mod.AGENT_ID, "print_host": "http://[bad"}, f)
    with open(os.path.join(bad_machine, "b.json"), "w") as f:
        f.write("[" * 100000 + "]" * 100000)
    with open(os.path.join(bad_machine, "c.json"), "w") as f:
        json.dump({"printer_agent": mod.AGENT_ID, "print_host": "printer.example.ts.net"}, f)
    saved_file = mod.__file__
    mod.__file__ = os.path.join(bad_dir, "orca_plugins", "x", os.path.basename(saved_file))
    check(mod.preset_hosts(mod.AGENT_ID) == ("printer.example.ts.net",),
          "malformed presets skipped, hostname (e.g. Tailscale MagicDNS) accepted")
    mod.__file__ = saved_file
    check(mod.gcode_state({"state": 3, "err": "x"}) == ("PREPARE", 1), "non-dict err tolerated")
    ws = mod.WS.__new__(mod.WS)
    ws.buf = bytes([0x81, 127]) + (1 << 40).to_bytes(8, "big")
    try:
        ws.recv(0.1)
        check(False, "oversized WebSocket frame refused")
    except OSError:
        check(True, "oversized WebSocket frame refused")
    spool_default = mod.SPOOL_FILE
    mod.SPOOL_FILE = os.path.join(tempfile.mkdtemp(prefix="ke-spool-"), "spool.json")
    print("registration")
    data_dir = tempfile.mkdtemp(prefix="orca-data-")
    machine = os.path.join(data_dir, "user", "default", "machine")
    os.makedirs(machine)
    for i, (agent_id, host) in enumerate((("creality_ke_stock", "192.168.1.50"), ("someone_else", "192.168.1.99"))):
        with open(os.path.join(machine, f"p{i}.json"), "w") as f:
            json.dump({"printer_agent": agent_id, "print_host": host}, f)
    with open(os.path.join(machine, "broken.json"), "w") as f:
        f.write("{not json")
    real_file = mod.__file__
    mod.__file__ = os.path.join(data_dir, "orca_plugins", "creality_ke_stock", os.path.basename(real_file))
    pkg = orca.plugins[0]
    pkg().register_capabilities()
    check(orca.registered == [mod.CrealityKEAgent], "one capability registered: the agent")
    check(orca.permissions.get("threading") is True, "threading permission declared")
    tree = (orca.permissions.get("fs_read") or [""])[0]
    check(tree.endswith(f"/orcaslicer_{os.getuid()}/*") and tree.startswith(tempfile.gettempdir()),
          f"read grant on OrcaSlicer's temp-model tree declared ({tree})")
    check(not orca.permissions.get("fs_readwrite"), "no write grant requested")
    check(spool_default == os.path.join(HERE, "ke-spool.json"),
          "spool file lives beside the plugin (OrcaSlicer's data folder when installed)")
    mod.__file__ = real_file
    check("('192.168.1.50', 9999)" in orca.permissions.get("network_socket", []), "KE ws socket declared from the preset's print_host")
    check(not any("192.168.1.99" in t for t in orca.permissions.get("network_socket", [])), "other agents' presets ignored")
    agent = mod.CrealityKEAgent()
    info = agent.get_agent_info()
    check(info.id == "creality_ke_stock" and info.id not in
          ("orca", "bbl", "qidi", "snapmaker", "crealityprint", "moonraker"), "agent id set and not reserved")

    print("name and plate extraction")
    check(mod.upload_name("My test part #1.3mf", "/x") == "My_test_part__1.gcode", "upload name sanitised")
    check(mod.upload_name("", "/tmp/.plate.gcode") == "plate.gcode", "falls back to the file name")
    tmpdir = tempfile.mkdtemp(prefix="ke-test-")
    gcode = b"; printer_model = Creality Ender-3 V3 KE\nG28\nM104 S0\n" * 50
    bundle = os.path.join(tmpdir, "job.gcode.3mf")
    with zipfile.ZipFile(bundle, "w") as z:
        z.writestr("Metadata/plate_1.gcode", gcode)
        z.writestr("3D/3dmodel.model", "<model/>")
    def read_plate(path, member):
        with mod.open_gcode(path, member) as (f, size):
            data = f.read()
        return data if len(data) == size else None
    path, member = mod.resolve_gcode(Params(filename=bundle, dst_file="", plate_index=1))
    check(member == "Metadata/plate_1.gcode" and read_plate(path, member) == gcode,
          "plate_1.gcode streamed out of the bundle with its size")
    path, member = mod.resolve_gcode(Params(filename=bundle, dst_file="", plate_index=0))
    check(member == "Metadata/plate_1.gcode", "single plate found when plate_index is unset")
    plain = os.path.join(tmpdir, "plain.gcode")
    with open(plain, "wb") as fh:
        fh.write(gcode)
    check(mod.resolve_gcode(Params(filename="", dst_file=plain)) == (plain, "") and read_plate(plain, "") == gcode,
          "plain G-code is sent as it is")
    two = os.path.join(tmpdir, "two.gcode.3mf")
    with zipfile.ZipFile(two, "w") as z:
        z.writestr("Metadata/plate_1.gcode", b"a")
        z.writestr("Metadata/plate_2.gcode", b"b")
    check(mod.resolve_gcode(Params(filename=two, dst_file="", plate_index=3))[0] == "",
          "ambiguous plate refused, never the wrong part")

    print("connect, status stream, heartbeat")
    fake = FakeKE()
    mod.WS_PORT = fake.ws_port
    rec = Recorder()
    attach(agent, rec)
    rc = agent.connect_printer(Params(dev_id="127.0.0.1", host="127.0.0.1", port=str(fake.http_port),
                                      username="", password="88888888", use_ssl=False, ca_file=""))
    check(rc == 0, "connect_printer returns at once with 0")
    time.sleep(4.5)
    keys = [k for _, k, _ in rec.events]
    check(("local_connect" in keys) and rec.events[keys.index("local_connect")][2][0] == 0,
          "local_connect(0) reported")
    msgs = rec.messages()
    ver = [m for _, m in msgs if m.get("info", {}).get("command") == "get_version"]
    check(ver and ver[0]["info"]["module"][0]["sw_ver"] == "V1.1.0.15", "get_version pushed with the firmware version")
    pushes = [(t, m) for t, m in msgs if m.get("print", {}).get("command") == "push_status"]
    check(len(pushes) >= 2, f"push_status repeats ({len(pushes)} in 4.5 s)")
    gaps = [b[0] - a[0] for a, b in zip(pushes, pushes[1:])]
    check(gaps and max(gaps) < 4.0, f"pushes keep HasRecentLanMessage (<5 s) alive, max gap {max(gaps or [0]):.1f} s")
    p = pushes[-1][1]["print"]
    check(p["msg"] == 0 and p["gcode_state"] == "IDLE" and p["sdcard"] is True and p["home_flag"] & 0x300 == 0x100,
          "idle full status with storage in sdcard and home_flag")
    check(abs(p["bed_temper"] - 24.9) < 0.01 and p["nozzle_target_temper"] == 0, "temperatures mapped")
    check(fake.heartbeat_acks >= 1, "heart_beat answered with ok")
    ssdp = [json.loads(a[0]) for _, k, a in rec.events if k == "ssdp"]
    check(ssdp and ssdp[0]["dev_type"] == "Creality-Ender3-V3-KE" and ssdp[0]["dev_id"] == "127.0.0.1",
          "discovery announces dev_type = vendor model id (fixes 'incompatible printer')")
    typed = [m for _, m in pushes if "printer_type" in m["print"]]
    check(len(typed) == 1 and typed[0]["print"]["printer_type"] == "Creality-Ender3-V3-KE",
          "first push carries printer_type once")

    print("requests from OrcaSlicer")
    n = len(rec.messages())
    check(agent.send_message_to_printer("127.0.0.1", '{"system":{"command":"get_access_code"}}', 0, 0) == 0
          and rec.messages()[-1][1]["system"]["access_code"] == "88888888", "access code answered")
    check(agent.send_message_to_printer("127.0.0.1", '{"pushing":{"command":"pushall"}}', 0, 0) == 0
          and len(rec.messages()) > n, "pushall answered with a status")
    check(agent.start_send_gcode_to_sdcard(Params(project_name="verify_job", filename=""), None, None, None) == 0,
          "verify_job succeeds without uploading")
    check(not fake.uploads, "verify_job uploaded nothing")
    agent.send_message_to_printer("127.0.0.1", '{"print":{"command":"gcode_line","param":"M140 S60\\nM104 S200","sequence_id":"7"}}', 0, 0)
    time.sleep(0.5)
    gl = [c["params"].get("gcodeCmd") for c in fake.commands if "gcodeCmd" in c.get("params", {})]
    check(gl == ["M140 S60", "M104 S200"], "gcode_line sent line by line as gcodeCmd")
    reply = [m for _, m in rec.messages() if m.get("print", {}).get("command") == "gcode_line"]
    check(reply and reply[-1]["print"]["result"] == "success" and reply[-1]["print"]["sequence_id"] == "7",
          "gcode_line reply carries result and sequence_id")

    print("external spool (vt_tray)")
    def last_vt():
        ps = [m for _, m in rec.messages() if m.get("print", {}).get("command") == "push_status"]
        return ps[-1]["print"].get("vt_tray") if ps else None
    vt = last_vt()
    check(vt is not None and vt["tray_type"] == "PETG" and vt["id"] == "255",
          "push_status reports the external spool, PETG by default (no 'unknown filament' warning)")
    check(vt is not None and all(isinstance(v, str) for k, v in vt.items() if k != "cols"),
          "every vt_tray value is a string (parse_vt_tray reads them with get<std::string>)")
    sent = len(fake.commands)
    setting = {"print": {"command": "ams_filament_setting", "sequence_id": "9", "ams_id": 255, "slot_id": 0,
                         "tray_id": 254, "tray_info_idx": "OFL_PLA", "setting_id": "", "tray_color": "00FF00FF",
                         "nozzle_temp_min": 190, "nozzle_temp_max": 230, "tray_type": "PLA"}}
    check(agent.send_message_to_printer("127.0.0.1", json.dumps(setting), 0, 0) == 0, "ams_filament_setting accepted")
    vt = last_vt()
    check(vt["tray_type"] == "PLA" and vt["tray_info_idx"] == "OFL_PLA" and vt["tray_color"] == "00FF00FF"
          and vt["nozzle_temp_max"] == "230", "the new external spool is pushed at once")
    check(len(fake.commands) == sent, "nothing sent to the KE for a spool setting")
    check(json.load(open(mod.SPOOL_FILE))["tray_type"] == "PLA", "spool saved to SPOOL_FILE")
    colour_only = {"print": {"command": "ams_filament_setting", "ams_id": 255, "tray_id": 254, "tray_info_idx": "",
                             "setting_id": "", "tray_color": "FF0000FF", "nozzle_temp_min": 0,
                             "nozzle_temp_max": 0, "tray_type": ""}}
    agent.send_message_to_printer("127.0.0.1", json.dumps(colour_only), 0, 0)
    vt = last_vt()
    check(vt["tray_type"] == "PLA" and vt["tray_info_idx"] == "OFL_PLA" and vt["tray_color"] == "FF0000FF"
          and vt["nozzle_temp_min"] == "190", "a colour-only change keeps the type, id and temperatures")
    ams_slot = dict(setting["print"], ams_id=0, tray_type="ABS")
    agent.send_message_to_printer("127.0.0.1", json.dumps({"print": ams_slot}), 0, 0)
    check(last_vt()["tray_type"] == "PLA", "a setting for an AMS slot (ams_id 0) is ignored")
    check(mod.CrealityKEAgent().spool["tray_type"] == "PLA", "a new agent (next OrcaSlicer start) loads the saved spool")
    with open(mod.SPOOL_FILE, "w") as fh:
        fh.write("{not json")
    check(mod.load_spool()["tray_type"] == "PETG", "an unreadable spool file falls back to PETG")
    agent.send_message_to_printer("127.0.0.1", json.dumps(dict(setting, print=dict(setting["print"], tray_type="PETG",
                                                                                     tray_info_idx=""))), 0, 0)

    print("print job")
    seen = []
    watch = {"on": True}
    def hook(event, args):
        if not watch["on"]:
            return
        if event in ("tempfile.mkstemp", "tempfile.mkdtemp", "os.remove", "os.unlink", "os.rename", "os.mkdir"):
            seen.append((event, args))
        elif event == "open" and len(args) > 1 and isinstance(args[1], str) and set(args[1]) & set("wax+"):
            seen.append((event, args))
    sys.addaudithook(hook)
    progress = []
    params = Params(filename=bundle, dst_file="", plate_index=1, project_name="My test part #1.3mf",
                    dev_id="127.0.0.1", dev_ip="127.0.0.1")
    rc = agent.start_local_print(params, lambda s, c, m: progress.append((s, c, m)), lambda: False)
    check(rc == 0, f"start_local_print returns 0 (got {rc})")
    up = fake.uploads.get("/upload/My_test_part__1.gcode")
    check(up is not None and up[1] == gcode, "uploaded the plate G-code, byte for byte, under the sanitised name")
    check(up is not None and 'name="file"' in up[0] and 'filename="My_test_part__1.gcode"' in up[0],
          "multipart field 'file' with the stored file name")
    starts = [c for c in fake.commands if "opGcodeFile" in c.get("params", {})]
    check(len(starts) == 1 and starts[0]["params"]["opGcodeFile"] ==
          "printprt:/usr/data/printer_data/gcodes/My_test_part__1.gcode", "one start, at the KE's gcode path")
    stages = [s for s, _, _ in progress]
    check(stages[0] == 0 and 1 in stages and 3 in stages and stages[-1] == 6, f"progress stages {sorted(set(stages))}")
    watch["on"] = False
    check(not seen, f"the job created, wrote or deleted no file (OrcaSlicer's audit denies that off the main thread): {seen[:3]}")
    time.sleep(3.5)
    p = [m for _, m in rec.messages() if m.get("print", {}).get("command") == "push_status"][-1]["print"]
    check(p["gcode_state"] == "RUNNING" and p["subtask_name"] == "My_test_part__1.gcode",
          "status shows RUNNING after the start (stream survived the closed start socket)")

    print("refusals")
    rc = agent.start_local_print(params, None, None)
    check(rc != 0 and len([c for c in fake.commands if "opGcodeFile" in c.get("params", {})]) == 1,
          "a second print while busy is refused and sends nothing")
    fake.status.update(state=4, printFileName="")
    fake.broadcast({"state": 4, "printFileName": ""})
    time.sleep(0.5)
    rc = agent.start_local_print(Params(filename="/nonexistent.3mf", dst_file="", plate_index=1,
                                        project_name="x"), None, None)
    check(rc == -14, "missing file -> ERR_FILE_NOT_EXIST")
    rc = agent.start_local_print(params, None, lambda: True)
    check(rc == -18 and len([c for c in fake.commands if "opGcodeFile" in c.get("params", {})]) == 1,
          "cancelled upload -> ERR_CANCELED, no start sent")

    print("disconnect")
    check(agent.disconnect_printer() == 0, "disconnect_printer returns 0")
    before = len(rec.events)
    time.sleep(3.5)
    check(len(rec.events) == before, "no pushes after disconnect")


def live(mod, ip):
    print(f"live, read-only against {ip}")
    mod.WS_PORT = 9999
    agent = mod.CrealityKEAgent()
    rec = Recorder()
    attach(agent, rec)
    agent.connect_printer(Params(dev_id=ip, host=ip, port="", username="", password="88888888",
                                 use_ssl=False, ca_file=""))
    time.sleep(8)
    agent.disconnect_printer()
    keys = [k for _, k, _ in rec.events]
    check("local_connect" in keys, "local_connect(0) from the real KE")
    pushes = [(t, m) for t, m in rec.messages() if m.get("print", {}).get("command") == "push_status"]
    gaps = [b[0] - a[0] for a, b in zip(pushes, pushes[1:])]
    check(len(pushes) >= 2 and max(gaps) < 4.0, f"{len(pushes)} pushes in 8 s, max gap {max(gaps or [0]):.1f} s")
    if pushes:
        p = pushes[-1][1]["print"]
        print("  last push:", json.dumps({k: p[k] for k in ("gcode_state", "mc_print_stage", "nozzle_temper",
                                                           "bed_temper", "home_flag", "sdcard") if k in p}))
    ver = [m for _, m in rec.messages() if "info" in m]
    print("  version:", ver[0]["info"]["module"][0]["sw_ver"] if ver else None)


if __name__ == "__main__":
    orca = install_stub_orca()
    mod = load_plugin()
    offline(mod, orca)
    if "--live" in sys.argv:
        live(mod, sys.argv[sys.argv.index("--live") + 1])
    print(f"\n{'ALL PASSED' if not FAILS else f'{len(FAILS)} FAILED'}")
    sys.exit(1 if FAILS else 0)
