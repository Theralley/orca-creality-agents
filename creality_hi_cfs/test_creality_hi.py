"""Tests for creality_hi.py outside OrcaSlicer.

    python3 -I test_creality_hi.py            # offline: stub orca module + a fake Moonraker on localhost
    python3 -I test_creality_hi.py --live IP  # also read-only status against the real Hi (no upload, no start)
"""
import http.server
import importlib.util
import json
import os
import sys
import tempfile
import threading
import time
import types
import urllib.parse
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
FAILS = []


def check(cond, what):
    print(("PASS " if cond else "FAIL ") + what)
    if not cond:
        FAILS.append(what)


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
    spec = importlib.util.spec_from_file_location("creality_hi", os.path.join(HERE, "creality_hi.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# The Hi's box object as read on 2026-11-30 (A white PLA, B green PLA, C black PETG, D white PETG).
BOX = {
    "state": "connect", "enable": 1, "auto_refill": 1,
    "same_material": [["001001", "0FFFFFF", ["T1A"], "PLA"], ["000001", "0F4E076", ["T1B"], "PLA"],
                      ["000003", "0000000", ["T1C"], "PETG"], ["000003", "0FFFFFF", ["T1D"], "PETG"]],
    "T1": {"state": "connect", "color_value": ["0FFFFFF", "0F4E076", "0000000", "0FFFFFF"],
           "material_type": ["001001", "000001", "000003", "000003"]},
    "T2": {"state": "None", "color_value": ["-1"] * 4, "material_type": ["-1"] * 4},
    "T3": {"state": "None"}, "T4": {"state": "None"},
}


class FakeMoonraker:
    def __init__(self):
        self.print_stats = {"state": "standby", "filename": ""}
        self.uploads = {}
        self.scripts = []
        self.fail_script = None
        fake = self

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _json(self, code, obj):
                data = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                u = urllib.parse.urlparse(self.path)
                if u.path == "/printer/objects/query":
                    self._json(200, {"result": {"status": {
                        "print_stats": dict(fake.print_stats), "virtual_sdcard": {"progress": 0.0},
                        "extruder": {"temperature": 25.5, "target": 0}, "heater_bed": {"temperature": 24, "target": 0},
                        "toolhead": {"homed_axes": "xy"}, "box": BOX}}})
                else:
                    self._json(404, {"error": {"message": "nope"}})

            def do_POST(self):
                u = urllib.parse.urlparse(self.path)
                n = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(n) if n else b""
                if u.path == "/server/files/upload":
                    ctype = self.headers.get("Content-Type", "")
                    boundary = ctype.split("boundary=", 1)[1].encode()
                    parts = body.split(b"--" + boundary)
                    fields = {}
                    for part in parts:
                        if b"\r\n\r\n" not in part:
                            continue
                        head, data = part.split(b"\r\n\r\n", 1)
                        data = data[:-2] if data.endswith(b"\r\n") else data
                        name = head.split(b'name="', 1)[1].split(b'"', 1)[0].decode()
                        fn = head.split(b'filename="', 1)[1].split(b'"', 1)[0].decode() if b"filename=" in head else None
                        fields[name] = (fn, data)
                    fn, data = fields["file"]
                    fake.uploads[fn] = (fields.get("root", (None, b""))[1].decode(), data)
                    self._json(201, {"item": {"path": fn, "root": "gcodes"}, "action": "create_file"})
                elif u.path == "/printer/gcode/script":
                    script = urllib.parse.parse_qs(u.query)["script"][0]
                    fake.scripts.append(script)
                    if fake.fail_script and fake.fail_script in script:
                        self._json(400, {"error": {"message": "boom"}})
                        return
                    if script.startswith("SDCARD_PRINT_FILE"):
                        fake.print_stats = {"state": "printing", "filename": script.split('"')[1]}
                    self._json(200, {"result": "ok"})
                elif u.path.startswith("/printer/print/"):
                    fake.scripts.append(u.path)
                    self._json(200, {"result": "ok"})
                else:
                    self._json(404, {})

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()


GCODE = b"; generated by OrcaSlicer\nG28\nT0\nG1 X10 Y10\n" * 50


def make_bundle(d, filaments=(("1", "1.29"),)):
    path = os.path.join(d, ".1.0.3mf")
    fl = "".join(f'<filament id="{i}" type="PETG" used_m="{m}"/>' for i, m in filaments)
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("Metadata/plate_1.gcode", GCODE)
        z.writestr("Metadata/slice_info.config",
                   f'<config><plate><metadata key="index" value="1"/>{fl}</plate></config>')
    return path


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
    # pure helpers
    check(mod.box_name(0) == "T1A" and mod.box_name(3) == "T1D" and mod.box_name(5) == "T2B", "box_name")
    slots, boxes = mod.cfs_slots(BOX)
    check(boxes == 1 and slots[0] == ("PLA", "FFFFFF") and slots[3] == ("PETG", "FFFFFF")
          and slots[1] == ("PLA", "F4E076"), f"cfs_slots {slots}")
    ams = mod.ams_block(BOX)
    check(ams["ams_exist_bits"] == "1" and ams["tray_exist_bits"] == "F", "ams bits")
    check(ams["ams"][0]["tray"][2]["tray_type"] == "PETG" and ams["ams"][0]["tray"][2]["tray_color"] == "000000FF",
          "ams tray C black PETG")
    check(mod.ams_block({"T1": {"state": "None"}}) is None, "no ams without CFS")
    check(mod.split_host("192.168.1.60:7125", "") == ("192.168.1.60", 7125), "split host:port")
    check(mod.split_host("http://192.168.1.60:4408/", "") == ("192.168.1.60", 7125), "split fluidd url -> 7125")
    check(mod.split_host("192.168.1.60", "") == ("192.168.1.60", 7125), "split bare ip")

    P = types.SimpleNamespace
    check(mod.parse_mapping(P(ams_mapping="[3]", ams_mapping2='[{"ams_id":0,"slot_id":3}]')) == [(0, 3)], "mapping2 D")
    check(mod.parse_mapping(P(ams_mapping="[2]", ams_mapping2="")) == [(0, 2)], "mapping1 C")
    check(mod.parse_mapping(P(ams_mapping="[-1]", ams_mapping2='[{"ams_id":255,"slot_id":0}]')) == [(0, "ext")], "ext spool")
    check(mod.parse_mapping(P(ams_mapping="", ams_mapping2="")) == [], "no mapping")

    cmds, err = mod.start_commands([(0, 3)])
    check(err is None and cmds == ["BOX_MODIFY_TN T1A=T1D", "BOX_ENABLE_CFS_PRINT ENABLE=1"], f"cmds D {cmds}")
    cmds, err = mod.start_commands([(0, 0), (1, 2)])
    check(cmds == ["BOX_MODIFY_TN T1A=T1A", "BOX_MODIFY_TN T1B=T1C", "BOX_ENABLE_CFS_PRINT ENABLE=1"], "cmds two tools")
    check(mod.start_commands([])[1] is not None, "refuse empty mapping")
    check(mod.start_commands([(0, None)])[1] is not None, "refuse unmapped tool")
    check(mod.start_commands([(0, 3), (1, None)], {0})[0][0] == "BOX_MODIFY_TN T1A=T1D", "unused tool ignored")
    check(mod.start_commands([(0, "ext")])[0] == ["BOX_ENABLE_CFS_PRINT ENABLE=0"], "ext -> ENABLE=0")
    check(mod.start_commands([(0, "ext"), (1, 2)])[1] is not None, "refuse mixed ext+cfs")

    push = mod.build_push_status({"print_stats": {"state": "printing", "filename": "x.gcode"},
                                  "virtual_sdcard": {"progress": 0.42}, "box": BOX,
                                  "toolhead": {"homed_axes": "xyz"}}, "Creality-Hi")
    p = push["print"]
    check(p["gcode_state"] == "RUNNING" and p["mc_percent"] == 42 and p["home_flag"] == (1 << 8) | 7
          and p["printer_type"] == "Creality-Hi" and "ams" in p, "push_status")

    check(orca.registered == [] and len(orca.plugins) == 1, "plugin class registered via decorator")
    data_dir = tempfile.mkdtemp(prefix="orca-data-")
    machine = os.path.join(data_dir, "user", "default", "machine")
    os.makedirs(machine)
    for i, (agent_id, host) in enumerate((("creality_hi_cfs", "http://192.168.1.60:7125/"), ("someone_else", "192.168.1.99"))):
        with open(os.path.join(machine, f"p{i}.json"), "w") as f:
            json.dump({"printer_agent": agent_id, "print_host": host}, f)
    with open(os.path.join(machine, "broken.json"), "w") as f:
        f.write("{not json")
    real_file = mod.__file__
    mod.__file__ = os.path.join(data_dir, "orca_plugins", "creality_hi_cfs", os.path.basename(real_file))
    orca.plugins[0]().register_capabilities()
    mod.__file__ = real_file
    check(orca.registered == [mod.CrealityHiAgent], "capability registered")
    check("('192.168.1.60', 7125)" in orca.permissions.get("network_socket", []), "socket permission from the preset's print_host")

    # full flow against a fake Moonraker
    fake = FakeMoonraker()
    tmp = tempfile.mkdtemp()
    try:
        agent = mod.CrealityHiAgent()
        msgs, ssdp = [], []
        agent.set_on_local_message_fn(lambda dev, text: msgs.append(json.loads(text)))
        agent.set_on_ssdp_msg_fn(lambda text: ssdp.append(json.loads(text)))
        agent.set_on_local_connect_fn(lambda *a: None)
        agent.set_on_printer_connected_fn(lambda *a: None)
        check(agent.connect_printer(P(dev_id="127.0.0.1", host=f"127.0.0.1:{fake.port}", port="", password="")) == 0,
              "connect")
        end = time.time() + 5
        while time.time() < end and not any("ams" in (m.get("print") or {}) for m in msgs):
            time.sleep(0.1)
        check(any((m.get("print") or {}).get("printer_type") == "Creality-Hi" for m in msgs), "first push has printer_type")
        check(any("ams" in (m.get("print") or {}) for m in msgs), "push carries ams")
        check(ssdp and ssdp[0]["dev_type"] == "Creality-Hi", "ssdp dev_type")
        check(agent.get_filament_sync_mode() == "subscription", "subscription sync")

        bundle = make_bundle(tmp)
        stages = []
        params = P(dst_file="", filename=bundle, plate_index=1, project_name="v1 test part",
                   ams_mapping="[3]", ams_mapping2='[{"ams_id":0,"slot_id":3}]', task_use_ams=True)
        rc = agent.start_local_print(params, lambda s, c, m: stages.append((s, m)), lambda: False)
        check(rc == 0, f"start rc {rc} {stages[-1:]}")
        check("v1_test_part.gcode" in fake.uploads and fake.uploads["v1_test_part.gcode"] == ("gcodes", GCODE),
              "upload streamed intact to root gcodes")
        check(fake.scripts == ["BOX_MODIFY_TN T1A=T1D", "BOX_ENABLE_CFS_PRINT ENABLE=1",
                               'SDCARD_PRINT_FILE FILENAME="v1_test_part.gcode"'], f"script order {fake.scripts}")

        # busy printer refuses before uploading
        fake.uploads.clear()
        fake.scripts.clear()
        rc = agent.start_local_print(params, None, None)
        check(rc == mod.ERR_START_FAILED and not fake.uploads and not fake.scripts, "busy -> refused, nothing sent")

        # no mapping -> refused, nothing sent
        fake.print_stats = {"state": "standby", "filename": ""}
        rc = agent.start_local_print(P(dst_file="", filename=bundle, plate_index=1, project_name="x",
                                       ams_mapping="", ams_mapping2="", task_use_ams=True), None, None)
        check(rc == mod.ERR_START_FAILED and not fake.uploads and not fake.scripts, "no mapping -> refused")

        # unused second filament (-1) is fine
        bundle2 = make_bundle(tmp + "/", filaments=(("1", "0"), ("2", "2.5")))
        rc = agent.start_local_print(P(dst_file="", filename=bundle2, plate_index=1, project_name="two",
                                       ams_mapping="[-1,2]", ams_mapping2='[{"ams_id":255,"slot_id":255},{"ams_id":0,"slot_id":2}]',
                                       task_use_ams=True), None, None)
        check(rc == 0 and fake.scripts[0] == "BOX_MODIFY_TN T1B=T1C", f"only used filament mapped {fake.scripts}")

        # a failing BOX command stops before SDCARD_PRINT_FILE
        fake.print_stats = {"state": "standby", "filename": ""}
        fake.scripts.clear()
        fake.fail_script = "BOX_ENABLE"
        rc = agent.start_local_print(params, None, None)
        check(rc == mod.ERR_START_FAILED and not any(s.startswith("SDCARD") for s in fake.scripts),
              "failed CFS command -> no start")
        fake.fail_script = None

        # controls
        fake.scripts.clear()
        agent.send_message_to_printer("x", json.dumps({"print": {"command": "pause"}}), 0, 0)
        agent.send_message_to_printer("x", json.dumps({"print": {"command": "set_bed_temp", "temp": 60}}), 0, 0)
        check(fake.scripts == ["/printer/print/pause", "M140 S60"], f"controls {fake.scripts}")
        agent.disconnect_printer()
    finally:
        fake.close()


def live(mod, ip):
    st = mod.query_status(ip, 7125)
    push = mod.build_push_status(st, "Creality-Hi")["print"]
    slots, boxes = mod.cfs_slots(st.get("box"))
    print(f"live: state={push['gcode_state']} boxes={boxes} slots={ {mod.box_name(k): v for k, v in slots.items()} }")
    check(boxes >= 1 and "ams" in push, "live: CFS read and ams built")


if __name__ == "__main__":
    orca = install_stub_orca()
    mod = load_plugin()
    offline(mod, orca)
    if "--live" in sys.argv:
        live(mod, sys.argv[sys.argv.index("--live") + 1])
    print(f"\n{'FAILED: ' + str(len(FAILS)) if FAILS else 'all passed'}")
    sys.exit(1 if FAILS else 0)
