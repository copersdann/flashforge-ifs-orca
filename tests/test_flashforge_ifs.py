#!/usr/bin/env python3
"""Автономный тест плагина FlashForge IFS без OrcaSlicer и без реального принтера.

Подменяет модуль `orca`, поднимает локальный HTTP-мок стокового FlashForge API
(порт 8898: /detail, /control, /uploadGcode, /printGcode) и Moonraker API,
затем проверяет парсинг слотов, палитру, привязку филаментов, загрузку/печать,
работу страницы Pages и диагностического Script-capability.

Запуск:
    python tools/test_flashforge_ifs.py
"""
from __future__ import annotations

import base64
import importlib.util
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import types
import urllib.parse
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
PLUGIN_PATH = ROOT / "plugin" / "flashforge_ifs.py"

PASSED = 0
FAILED = 0


def check(condition, message):
    global PASSED, FAILED
    if condition:
        PASSED += 1
    else:
        FAILED += 1
        print(f"  FAIL: {message}")


def wait_until(predicate, timeout=6.0, interval=0.05):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return bool(predicate())


# ---------------------------------------------------------------------------
# Мок-сервер: стоковый FlashForge LAN API + Moonraker
# ---------------------------------------------------------------------------

DETAIL_TEMPLATE = {
    "status": "ready",
    "printStatus": "ready",
    "printProgress": 0.42,
    "printDuration": 120,
    "estimatedTime": 300,
    "printFileName": "benchy.gcode",
    "printLayer": 12,
    "targetPrintLayer": 100,
    "rightTemp": 215.0,
    "rightTargetTemp": 220.0,
    "platTemp": 60.0,
    "platTargetTemp": 60.0,
    "chamberTemp": 32.5,
    "firmwareVersion": "1.2.3",
    "name": "AD5X",
    "model": "AD5X",
    "pid": 38,
    "ipAddr": "127.0.0.1",
    "macAddr": "AA:BB:CC:DD:EE:FF",
    "errorCode": "",
    "doorStatus": "close",
    "lightStatus": "open",
    "hasMatlStation": True,
    "matlStationInfo": {
        "slotCnt": 4,
        "currentSlot": 2,
        "currentLoadSlot": 0,
        "stateAction": 0,
        "stateStep": 0,
        "slotInfos": [
            {"slotId": 1, "hasFilament": True, "materialName": "PLA", "materialColor": "#F72224"},
            {"slotId": 2, "hasFilament": True, "materialName": "PETG", "materialColor": "#45A8F9"},
            {"slotId": 3, "hasFilament": False, "materialName": "", "materialColor": ""},
            {"slotId": 4, "hasFilament": True, "materialName": "ABS", "materialColor": "#FFFFFF"},
        ],
    },
}

MOONRAKER_STATUS = {
    "print_stats": {
        "state": "printing",
        "filename": "cube.gcode",
        "message": "",
        "info": {"current_layer": 5, "total_layer": 20},
    },
    "virtual_sdcard": {"progress": 0.25},
    "toolhead": {"extruder": "extruder", "homed_axes": "xyz"},
    "extruder": {"temperature": 210.0, "target": 215.0},
    "heater_bed": {"temperature": 60.0, "target": 60.0},
    "zmod_color": {
        "ifs": True,
        "color_limit": 4,
        "active_tool_id": 0,
        "valid_types": ["PLA", "PETG", "ABS"],
        "hidden_types": [],
        "palette": ["#FF0000", "#00FF00"],
        "slots": [
            {"ID": 1, "Material": "PLA", "HEX": "#FF0000", "hasFilament": True},
            {"ID": 2, "Material": "PETG", "HEX": "#00FF00", "hasFilament": True},
        ],
    },
    "AFC_stepper lane1": {
        "prep": True, "load": True, "material": "PLA", "color": "#FF0000", "spool_id": 7,
    },
    "AFC_stepper lane2": {
        "prep": True, "load": True, "material": "PETG", "color": "#00FF00",
    },
}


class MockState:
    def __init__(self):
        self.serial = "SN12345"
        self.check = "1234"
        self.detail = json.loads(json.dumps(DETAIL_TEMPLATE))
        self.detail_as_string = False
        self.requests = []
        self.controls = []
        self.uploads = []
        self.prints = []
        self.mr_scripts = []
        self.mr_prints = []
        self.mr_uploads = []


class MockHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _body(self):
        length = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(length) if length > 0 else b""

    def _json(self, obj, status=200):
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        srv = self.server.mock
        path = urllib.parse.urlsplit(self.path).path
        if path == "/printer/objects/list":
            objects = [
                "print_stats", "virtual_sdcard", "toolhead", "extruder", "heater_bed",
                "zmod_color", "AFC_stepper lane1", "AFC_stepper lane2", "unrelated_object",
            ]
            self._json({"result": {"objects": objects}})
            return
        self._json({"error": {"message": "unknown GET " + path}}, 404)

    def do_POST(self):
        srv = self.server.mock
        path = urllib.parse.urlsplit(self.path).path
        body = self._body()

        if path == "/detail":
            req = json.loads(body.decode("utf-8"))
            srv.requests.append(("detail", req))
            if req.get("serialNumber") != srv.serial:
                self._json({"code": 1, "message": "sn is different"})
                return
            if req.get("checkCode") != srv.check:
                self._json({"code": 1, "message": "access code is different"})
                return
            detail = srv.detail
            if srv.detail_as_string:
                detail = json.dumps(detail)
            self._json({"code": 0, "detail": detail})
            return

        if path == "/control":
            req = json.loads(body.decode("utf-8"))
            srv.requests.append(("control", req))
            if req.get("serialNumber") != srv.serial or req.get("checkCode") != srv.check:
                self._json({"code": 1, "message": "bad credentials"})
                return
            srv.controls.append(req.get("payload") or {})
            self._json({"code": 0, "message": ""})
            return

        if path == "/uploadGcode":
            headers = {
                key.lower(): self.headers.get(key)
                for key in (
                    "Content-Type", "serialNumber", "checkCode", "fileSize", "printNow",
                    "levelingBeforePrint", "flowCalibration", "firstLayerInspection",
                    "timeLapseVideo", "useMatlStation", "gcodeToolCnt", "materialMappings",
                )
            }
            srv.uploads.append({"headers": headers, "body": body})
            self._json({"code": 0})
            return

        if path == "/printGcode":
            req = json.loads(body.decode("utf-8"))
            srv.prints.append(req)
            self._json({"code": 0, "message": "print started"})
            return

        if path == "/printer/objects/query":
            query = json.loads(body.decode("utf-8"))
            srv.requests.append(("mr_query", query))
            status = {name: MOONRAKER_STATUS[name] for name in query if name in MOONRAKER_STATUS}
            self._json({"result": {"status": status}})
            return

        if path == "/printer/gcode/script":
            req = json.loads(body.decode("utf-8"))
            srv.mr_scripts.append(req.get("script", ""))
            self._json({"result": "ok"})
            return

        if path in (
            "/printer/print/pause", "/printer/print/resume", "/printer/print/cancel",
            "/printer/print/start",
        ):
            req = json.loads(body.decode("utf-8")) if body else {}
            srv.mr_prints.append((path, req))
            self._json({"result": "ok"})
            return

        if path == "/server/files/upload":
            srv.mr_uploads.append(body)
            self._json({"result": {"item": {"path": "gcodes/uploaded.gcode"}}})
            return

        self._json({"error": {"message": "unknown POST " + path}}, 404)


# ---------------------------------------------------------------------------
# Подмена модуля orca
# ---------------------------------------------------------------------------


class FakeCapability:
    def __init__(self):
        self._config_json = "{}"
        self.posted = []

    def get_config(self):
        return self._config_json

    def save_config(self, text):
        json.loads(text)
        self._config_json = text
        return True

    def post_message(self, data):
        self.posted.append(data)


def make_fake_orca(bundle_holder, storage_holder):
    mod = types.ModuleType("orca")
    mod.base = type("base", (), {})

    def plugin(cls):
        return cls

    mod.plugin = plugin
    registered = []
    permissions = []

    def register_capability(cls):
        registered.append(cls)

    def request_permissions(**kwargs):
        permissions.append(kwargs)

    mod.register_capability = register_capability
    mod.request_permissions = request_permissions
    mod._registered = registered
    mod._permissions = permissions

    pages = types.ModuleType("orca.pages")
    pages.PagesPluginCapabilityBase = type("PagesPluginCapabilityBase", (FakeCapability,), {})
    mod.pages = pages

    script = types.ModuleType("orca.script")
    script.ScriptPluginCapabilityBase = type("ScriptPluginCapabilityBase", (FakeCapability,), {})
    mod.script = script

    slicing = types.ModuleType("orca.slicing")
    slicing.SlicingPipelineCapabilityBase = type(
        "SlicingPipelineCapabilityBase", (FakeCapability,), {}
    )
    slicing.Step = SimpleNamespace(
        psGCodePostProcess="psGCodePostProcess",
        posSlice="posSlice",
    )
    mod.slicing = slicing

    class ExecutionResult:
        def __init__(self, status, message="", data=""):
            self.status = status
            self.message = message
            self.data = data

        @classmethod
        def success(cls, message="", data=""):
            return cls("success", message, data)

        @classmethod
        def failure(cls, status, message, data=""):
            return cls(status, message, data)

        @classmethod
        def skipped(cls, message=""):
            return cls("skipped", message, "")

    mod.ExecutionResult = ExecutionResult
    mod.PluginResult = SimpleNamespace(
        Success="success", Skipped="skipped",
        RecoverableError="recoverable_error", FatalError="fatal_error",
    )

    host = types.ModuleType("orca.host")
    plugin_ns = types.ModuleType("orca.host.plugin")
    plugin_ns.storage = lambda: storage_holder["dir"]
    host.plugin = plugin_ns
    host.preset_bundle = lambda: bundle_holder["bundle"]
    mod.host = host
    return mod


class FakePreset:
    def __init__(self, name, values):
        self.name = name
        self._values = values

    def config_value(self, key):
        return self._values.get(key)


class FakeBundle:
    def __init__(self, presets):
        self.presets = presets

    def current_filament_presets(self):
        return list(self.presets)

    def current_filament_preset_names(self):
        return [p.name for p in self.presets]

    def full_config_value(self, key):
        return None


def load_plugin(fake_orca):
    sys.modules["orca"] = fake_orca
    spec = importlib.util.spec_from_file_location("flashforge_ifs_testmod", PLUGIN_PATH)
    module = importlib.util.module_from_spec(spec)
    sys.modules["flashforge_ifs_testmod"] = module
    spec.loader.exec_module(module)
    return module


# ---------------------------------------------------------------------------
# Тесты
# ---------------------------------------------------------------------------


def main():
    global PASSED, FAILED

    tmp_root = Path(tempfile.mkdtemp(prefix="ffifs_test_"))
    storage_dir = tmp_root / "storage"
    storage_dir.mkdir()
    storage_holder = {"dir": str(storage_dir)}

    bundle_holder = {"bundle": FakeBundle([])}
    fake_orca = make_fake_orca(bundle_holder, storage_holder)

    server = ThreadingHTTPServer(("127.0.0.1", 0), MockHandler)
    server.mock = MockState()
    port = server.server_address[1]
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()

    try:
        mod = load_plugin(fake_orca)

        # --- регистрация и права -------------------------------------------
        pkg = mod.FlashForgeIFSPlugin()
        pkg.register_capabilities()
        check(
            fake_orca._registered == [mod.FlashForgeIFSPage, mod.FlashForgeDiag, mod.GCodeKeeper],
            "register_capabilities регистрирует 3 capability",
        )
        check(fake_orca._permissions and fake_orca._permissions[0].get("threading") is True,
              "request_permissions(threading=True)")
        urls = fake_orca._permissions[0].get("network_http") or []
        check("http://192.168.1.183:8898/detail" in urls and
              "http://192.168.1.183:8898/uploadGcode" in urls and
              "http://192.168.1.183:7125/printer/objects/query" in urls,
              "request_permissions содержит URL по умолчанию")
        check(all("?" not in url for url in urls), "в network_http нет URL с query-строкой")
        for cls in (mod.FlashForgeIFSPage, mod.FlashForgeDiag, mod.GCodeKeeper):
            name = cls().get_name()
            check(isinstance(name, str) and name.strip() and ";" not in name,
                  f"get_name() корректно у {cls.__name__}")

        cfg = dict(mod.DEFAULT_CONFIG)
        cfg.update({
            "printer_ip": "127.0.0.1",
            "flashforge_port": port,
            "serial_number": "SN12345",
            "check_code": "1234",
            "moonraker": f"http://127.0.0.1:{port}",
            "poll_seconds": 2,
        })

        # --- стоковый статус -----------------------------------------------
        status, protocol, base = mod._fetch_snapshot({}, cfg)
        check(status["online"] and protocol == "flashforge", "стоковый /detail: online")
        check(status["model"] == "AD5X" and status["firmware"] == "1.2.3", "модель и прошивка")
        check(status["slot_count"] == 4 and len(status["slots"]) == 4, "4 слота IFS")
        s1, s2, s3, s4 = status["slots"]
        check(s1["present"] and s1["ready"] and s1["material"] == "PLA" and s1["color"] == "F72224",
              "слот 1: PLA #FF0000")
        check(s1["color_name"] == "Red", f"имя цвета слота 1: {s1['color_name']!r}")
        check(s2["material"] == "PETG" and s2["active"] and not s2["loading"],
              "слот 2 активен, PETG")
        check(not s3["present"] and not s3["ready"] and not s3["loading"],
              "слот 3 пуст и неактивен")
        check(s4["present"] and s4["material"] == "ABS" and s4["color_name"] == "White",
              "слот 4: ABS White")
        check(status["progress"] == 42 and status["filename"] == "benchy.gcode",
              "прогресс 42% и имя файла")
        check(status["nozzle"] == {"actual": 215.0, "target": 220.0}, "температура сопла")
        check(status["bed"] == {"actual": 60.0, "target": 60.0}, "температура стола")
        check(status["chamber"] == {"actual": 32.5, "target": None}, "температура камеры")
        check(status["active_slot"] == 2 and status["lights_on"] is True, "активный слот и свет")
        check(status["state"] == "standby" and status["can_start"], "ready → standby/can_start")
        check(status["valid_types"] == mod.AD5X_MATERIALS, "14 материалов AD5X")
        check(len(status["palette"]) == 24 and all(len(c) == 6 for c in status["palette"]),
              "палитра 24 цветов")
        check(all(0x20 <= ord(ch) < 0x7F for ch in status["error_code"]), "error_code строка")

        # detail как JSON-строка
        server.mock.detail_as_string = True
        status_str, _, _ = mod._fetch_snapshot({}, cfg)
        check(status_str["online"] and status_str["slot_count"] == 4, "detail строкой парсится")
        server.mock.detail_as_string = False

        # ошибки авторизации и LAN-only
        bad_cfg = dict(cfg, check_code="0000")
        try:
            mod._fetch_snapshot({}, bad_cfg)
            check(False, "неверный Check Code должен давать ошибку")
        except mod.ApiError as exc:
            check("Check Code" in str(exc) and not exc.permission, "ошибка неверного Check Code")
        bad_cfg = dict(cfg, serial_number="OTHER")
        try:
            mod._fetch_snapshot({}, bad_cfg)
            check(False, "неверный serial должен давать ошибку")
        except mod.ApiError as exc:
            check("серийный номер" in str(exc).lower(), "ошибка неверного serial")
        # LAN-only: мок вернёт -2 через monkeypatch обработчика не будем — проверим текст напрямую
        err_snap = mod._offline_snapshot(cfg, "нет связи тест")
        check(not err_snap["online"] and err_snap["state"] == "offline" and err_snap["error"] == "нет связи тест",
              "_offline_snapshot")
        unreachable = dict(cfg, flashforge_port=1)
        off_status, _, _ = mod._fetch_snapshot({}, unreachable) if False else (None, None, None)
        try:
            mod._fetch_snapshot({}, unreachable)
            check(False, "недоступный порт должен давать ошибку")
        except mod.ApiError as exc:
            check(not exc.permission and str(exc).strip(), "недоступный порт → ApiError")

        # --- палитра и слоты -----------------------------------------------
        check(mod._snap_color("#f98d33")[0] == "#F98D33" and mod._snap_color("#f98d33")[1] == "Orange",
              "_snap_color точный Orange")
        snapped, snapped_name = mod._snap_color("#123456")
        check(snapped.startswith("#") and snapped == snapped.upper() and snapped_name,
              f"_snap_color ближайший: {snapped} {snapped_name}")
        server.mock.controls.clear()
        msg = mod._do_slot_config(cfg, status, 2, "PETG", "#f98d33")
        check("Слот 2" in msg and "Orange" in msg, "сообщение настройки слота")
        ctrl = server.mock.controls[-1]
        check(ctrl["cmd"] == "msConfig_cmd" and ctrl["args"] == {"slot": 2, "mt": "PETG", "rgb": "#F98D33"},
              f"msConfig_cmd args: {ctrl}")
        # материал из проекта (нижний регистр, алиас)
        mod._do_slot_config(cfg, status, 1, "hs pla", "#ffffff")
        ctrl = server.mock.controls[-1]
        check(ctrl["args"]["mt"] == "PLA" and ctrl["args"]["rgb"] == "#FFFFFF",
              "канонизация материала и цвета слота")
        try:
            mod._do_slot_config(cfg, status, 9, "PLA", "#FFFFFF")
            check(False, "слот 9 должен отклоняться")
        except mod.ApiError:
            pass
        try:
            mod._do_slot_config(cfg, status, 1, "", "#FFFFFF")
            check(False, "пустой материал должен отклоняться")
        except mod.ApiError:
            pass

        server.mock.controls.clear()
        for action, code in (("load", 0), ("unload", 1), ("cancel", 2)):
            text = mod._do_slot_action(cfg, status, 3, action)
            ctrl = server.mock.controls[-1]
            check(ctrl == {"cmd": "ms_cmd", "args": {"slot": 3, "action": code}},
                  f"ms_cmd {action} → action={code}: {ctrl}")
        check(len(server.mock.controls) == 3, "три команды ms_cmd отправлены")

        server.mock.controls.clear()
        for action in ("pause", "resume", "cancel"):
            mod._do_job_control(cfg, status, action)
        actions = [c["args"]["action"] for c in server.mock.controls]
        check(actions == ["pause", "continue", "cancel"], f"jobCtl_cmd pause/continue/cancel: {actions}")
        mod._do_job_control(cfg, status, "clear_plate")
        ctrl = server.mock.controls[-1]
        check(ctrl == {"cmd": "stateCtrl_cmd", "args": {"action": "setClearPlatform"}},
              "stateCtrl_cmd setClearPlatform")
        ok, _ = mod._ff_control(cfg, "lightControl_cmd", {"status": "open"})
        check(ok and server.mock.controls[-1]["cmd"] == "lightControl_cmd", "lightControl_cmd")

        # --- проект OrcaSlicer: филаменты и привязка ------------------------
        bundle_holder["bundle"] = FakeBundle([
            FakePreset("Generic PLA @AD5X", {"filament_type": "PLA;PLA", "filament_colour": "#F72224"}),
            FakePreset("Generic PETG @AD5X", {"filament_type": "PETG", "filament_colour": "#45A8F9"}),
        ])
        project = mod._project_filaments()
        check(not project["error"] and len(project["filaments"]) == 2, "2 филамента проекта")
        f0, f1 = project["filaments"]
        check(f0["tool"] == 0 and f0["material"] == "PLA" and f0["color"] == "F72224",
              f"T0: {f0}")
        check(f1["material"] == "PETG" and f1["color"] == "45A8F9", f"T1: {f1}")
        auto = mod._auto_mapping(project["filaments"], status["slots"], status["slot_count"])
        check(auto == [1, 2], f"авто-привязка PLA→1, PETG→2: {auto}")
        mapping, auto2, manual = mod._effective_mapping(cfg, project["filaments"], status["slots"], 4)
        check(mapping == [1, 2] and not manual, "effective mapping = авто при пустом конфиге")
        cfg_manual = dict(cfg, mapping=[2, None])
        mapping, _, manual = mod._effective_mapping(cfg_manual, project["filaments"], status["slots"], 4)
        check(mapping == [2, None] and manual, f"ручная привязка сохраняет None: {mapping}")

        # --- загрузка и печать (сток) --------------------------------------
        gcode_file = tmp_root / "benchy.gcode"
        gcode_content = b"; test gcode\nG28\nG1 X10 Y10\n"
        gcode_file.write_bytes(gcode_content)
        server.mock.uploads.clear()
        server.mock.prints.clear()
        result = mod._do_print(
            cfg, status, project,
            {"mode": "upload_print", "file_path": str(gcode_file), "mapping": [1, 2],
             "leveling": True, "flow_cali": False, "time_lapse_video": True,
             "first_layer_inspection": False},
            str(storage_dir),
        )
        check("печать запущена" in result.lower(), f"upload_print результат: {result}")
        check(len(server.mock.uploads) == 1 and not server.mock.prints,
              "upload_print: один /uploadGcode без /printGcode")
        upload = server.mock.uploads[0]
        headers = upload["headers"]
        check(headers["serialnumber"] == "SN12345" and headers["checkcode"] == "1234",
              "заголовки serialNumber/checkCode")
        check(headers["filesize"] == str(len(gcode_content)), "заголовок fileSize")
        check(headers["printnow"] == "true" and headers["levelingbeforeprint"] == "true" and
              headers["flowcalibration"] == "false" and headers["timelapsevideo"] == "true" and
              headers["firstlayerinspection"] == "false", f"флаги печати: {headers}")
        check(headers["usematlstation"] == "true" and headers["gcodetoolcnt"] == "2",
              "useMatlStation/gcodeToolCnt")
        decoded = json.loads(base64.b64decode(headers["materialmappings"]).decode("utf-8"))
        check(decoded == [
            {"toolId": 0, "slotId": 1, "materialName": "PLA",
             "toolMaterialColor": "#F72224", "slotMaterialColor": "#F72224"},
            {"toolId": 1, "slotId": 2, "materialName": "PETG",
             "toolMaterialColor": "#45A8F9", "slotMaterialColor": "#45A8F9"},
        ], f"materialMappings base64: {decoded}")
        check(headers["content-type"].startswith("multipart/form-data; boundary="),
              "Content-Type multipart")
        check(b'name="gcodeFile"; filename="benchy.gcode"' in upload["body"],
              "multipart поле gcodeFile")
        check(gcode_content in upload["body"], "тело multipart содержит G-code")
        check(mod.STATE["last_remote_file"] == "benchy.gcode", "STATE last_remote_file")

        # upload_only
        server.mock.uploads.clear()
        result = mod._do_print(
            cfg, status, project,
            {"mode": "upload_only", "file_path": str(gcode_file), "mapping": [1, 2]},
            str(storage_dir),
        )
        check("загружен" in result.lower() and server.mock.uploads[0]["headers"]["printnow"] == "false",
              "upload_only: printNow=false")

        # local_print из файла на принтере
        server.mock.prints.clear()
        result = mod._do_print(
            cfg, status, project,
            {"mode": "local_print", "remote_file": "benchy.gcode", "mapping": [1, 2],
             "leveling": False, "flow_cali": True},
            str(storage_dir),
        )
        check(len(server.mock.prints) == 1, "local_print: один /printGcode")
        body = server.mock.prints[0]
        check(body["serialNumber"] == "SN12345" and body["checkCode"] == "1234",
              "printGcode credentials")
        check(body["fileName"] == "benchy.gcode" and body["useMatlStation"] is True and
              body["gcodeToolCnt"] == 2, f"printGcode поля: {body}")
        check(body["levelingBeforePrint"] is False and body["flowCalibration"] is True and
              body["firstLayerInspection"] is False, "printGcode опции")
        check(body["materialMappings"] == decoded, "printGcode materialMappings")
        check("печать запущена" in result.lower(), "local_print результат")

        # ошибки валидации привязки
        for bad_mapping, needle in (([1, 4], "T1"), ([1, 4], "материал"), ([1, 3], "пуст")):
            try:
                mod._do_print(cfg, status, project,
                              {"mode": "upload_print", "file_path": str(gcode_file),
                               "mapping": bad_mapping}, str(storage_dir))
                check(False, f"привязка {bad_mapping} должна отклоняться")
            except mod.ApiError as exc:
                check(needle in str(exc), f"ошибка валидации содержит {needle!r}: {exc}")
        cfg_override = dict(cfg, allow_mismatch=True)
        server.mock.uploads.clear()
        mod._do_print(cfg_override, status, project,
                      {"mode": "upload_only", "file_path": str(gcode_file), "mapping": [4, 2]},
                      str(storage_dir))
        check(len(server.mock.uploads) == 1, "allow_mismatch разрешает чужой материал слота")
        five = {"filaments": [dict(f, tool=i) for i, f in enumerate([f0, f1, f0, f1, f0])]}
        try:
            mod._do_print(cfg, status, five,
                          {"mode": "upload_only", "file_path": str(gcode_file),
                           "mapping": [1, 2, 1, 2, 1]}, str(storage_dir))
            check(False, "5 инструментов должны отклоняться для стока")
        except mod.ApiError as exc:
            check("4" in str(exc), "ограничение 4 инструментов стока")

        # .3mf → извлечение G-code пластины во временный файл
        three_mf = tmp_root / "benchy.3mf"
        with zipfile.ZipFile(three_mf, "w") as archive:
            archive.writestr("Metadata/plate_1.gcode", "; from 3mf\nG28\n")
        extracted_path, temporary = mod._prepare_upload_file(str(three_mf), str(storage_dir), 1)
        check(temporary and extracted_path.endswith(".gcode") and Path(extracted_path).read_bytes() == b"; from 3mf\nG28\n",
              ".3mf → G-code пластины")
        check(Path(extracted_path).parent == storage_dir, "временный G-code в storage плагина")
        Path(extracted_path).unlink()
        try:
            mod._prepare_upload_file(str(tmp_root / "missing.gcode"), str(storage_dir))
            check(False, "отсутствующий файл должен отклоняться")
        except mod.ApiError:
            pass

        # --- Moonraker / Z-Mod ---------------------------------------------
        cfg_mr = dict(cfg, protocol="moonraker")
        status_mr, proto_mr, base_mr = mod._fetch_snapshot({}, cfg_mr)
        check(status_mr["online"] and proto_mr == "moonraker" and status_mr["zmod"],
              "Moonraker: online/zmod")
        check(status_mr["state"] == "printing" and status_mr["progress"] == 25 and
              status_mr["filename"] == "cube.gcode", "Moonraker: статус печати")
        check(status_mr["slot_count"] == 4 and len(status_mr["slots"]) == 4, "Moonraker: 4 слота")
        check(status_mr["slots"][0]["material"] == "PLA" and status_mr["slots"][0]["color"] == "FF0000" and
              status_mr["slots"][0]["ready"], "Moonraker: слот 1 из AFC_stepper")
        check(status_mr["slots"][0]["spool_id"] == 7 and status_mr["slots"][1]["spool_id"] is None,
              "Moonraker: spool_id")
        check(status_mr["active_slot"] == 1 and status_mr["nozzle"]["actual"] == 210.0,
              "Moonraker: активный слот и сопло")
        mr_query = [req for name, req in server.mock.requests if name == "mr_query"][-1]
        check("unrelated_object" not in mr_query and "AFC_stepper lane1" in mr_query,
              "Moonraker: query передаётся POST-телом без лишних объектов")
        check(status_mr["style"] in ("ad5x", "c5pro") and status_mr["has_station"],
              "Moonraker: стиль/станция")

        server.mock.mr_scripts.clear()
        msg = mod._do_slot_config(cfg_mr, status_mr, 2, "PETG", "#00FF00")
        check("CHANGE_ZCOLOR SLOT=2 TYPE=PETG HEX=00FF00" in server.mock.mr_scripts[-1],
              f"Moonraker CHANGE_ZCOLOR: {server.mock.mr_scripts[-1]!r}")
        mod._do_slot_action(cfg_mr, status_mr, 2, "load")
        check(server.mock.mr_scripts[-1] == "IN_ZCOLOR SLOT=2 NAPR=0", "Moonraker IN_ZCOLOR load")
        mod._do_slot_action(cfg_mr, status_mr, 2, "unload")
        check(server.mock.mr_scripts[-1] == "IN_ZCOLOR SLOT=2 NAPR=1", "Moonraker IN_ZCOLOR unload")
        server.mock.mr_prints.clear()
        mod._do_job_control(cfg_mr, status_mr, "pause")
        check(server.mock.mr_prints[-1][0] == "/printer/print/pause", "Moonraker pause")
        try:
            mod._do_slot_action(cfg_mr, status_mr, 2, "cancel")
            check(False, "Moonraker cancel слота должен отклоняться")
        except mod.ApiError:
            pass

        # --- страница Pages: полный цикл через сообщения --------------------
        cap = mod.FlashForgeIFSPage()
        check(cap.get_ui() == mod.PAGE and "<script>" in mod.PAGE, "get_ui возвращает HTML")
        cap.on_message({"type": "save_settings", "settings": {
            "protocol": "flashforge",
            "printer_ip": "127.0.0.1",
            "flashforge_port": port,
            "serial_number": "SN12345",
            "check_code": "1234",
            "moonraker": f"http://127.0.0.1:{port}",
            "poll_seconds": 2,
            "model_mode": "auto",
            "allow_mismatch": False,
        }})
        state_msgs = lambda: [m["data"] for m in cap.posted if m.get("type") == "state"]
        check(wait_until(lambda: any(s["status"].get("online") for s in state_msgs())),
              "Pages: опрос получил онлайн-статус")
        page_state = [s for s in state_msgs() if s["status"].get("online")][-1]
        check(page_state["config"]["serial_number"] == "SN12345" and
              page_state["config"]["flashforge_port"] == port, "Pages: конфиг в состоянии")
        check(len(page_state["palette"]) == 24 and len(page_state["materials"]) == 14,
              "Pages: палитра и материалы в состоянии")
        check(page_state["mapping"] == [1, 2] and page_state["status"]["slot_count"] == 4,
              "Pages: авто-привязка и слоты в состоянии")
        shared_file = storage_dir / "settings.json"
        check(shared_file.is_file(), "settings.json сохранён в хранилище плагина")
        saved = json.loads(shared_file.read_text(encoding="utf-8"))
        check(saved["printer_ip"] == "127.0.0.1" and saved["serial_number"] == "SN12345",
              "общие настройки в settings.json")

        # неверные настройки не сохраняются
        before = shared_file.read_text(encoding="utf-8")
        cap.on_message({"type": "save_settings", "settings": {"printer_ip": "bad host!"}})
        check(any(m.get("type") == "toast" and m.get("kind") == "err" for m in cap.posted),
              "Pages: ошибка валидации IP показана тостом")
        check(shared_file.read_text(encoding="utf-8") == before, "ошибочные настройки не записаны")

        # слот: загрузка/настройка
        server.mock.controls.clear()
        cap.on_message({"type": "slot_action", "slot": 1, "action": "load"})
        check(wait_until(lambda: any(c["cmd"] == "ms_cmd" for c in server.mock.controls)),
              "Pages: slot_action → ms_cmd")
        check(wait_until(lambda: any(m.get("type") == "toast" and m.get("kind") == "ok" for m in cap.posted)),
              "Pages: успешный тост после действия")
        cap.on_message({"type": "slot_config", "slot": 1, "material": "PLA", "color": "#FFFFFF"})
        check(wait_until(lambda: any(c["cmd"] == "msConfig_cmd" for c in server.mock.controls)),
              "Pages: slot_config → msConfig_cmd")

        # привязка вручную и авто
        cap.on_message({"type": "mapping", "mapping": [4, 2]})
        check(wait_until(lambda: state_msgs() and state_msgs()[-1]["mapping"] == [4, 2] and
                         state_msgs()[-1]["mapping_manual"]), "Pages: ручная привязка сохранена")
        cap.on_message({"type": "auto_mapping"})
        check(wait_until(lambda: state_msgs() and state_msgs()[-1]["mapping"] == [1, 2] and
                         state_msgs()[-1]["mapping_manual"]), "Pages: авто-подбор сохранён")

        # печать через страницу
        server.mock.uploads.clear()
        uploads_before = len(server.mock.uploads)
        cap.on_message({
            "type": "print", "mode": "upload_print", "file_path": str(gcode_file),
            "mapping": [1, 2], "leveling": True, "flow_cali": False,
            "time_lapse_video": False, "first_layer_inspection": False,
        })
        check(wait_until(lambda: len(server.mock.uploads) > uploads_before),
              "Pages: print → /uploadGcode")
        check(wait_until(lambda: any(m.get("type") == "toast" and "печать запущена" in str(m.get("text", "")).lower()
                                     for m in cap.posted)), "Pages: тост о запуске печати")
        saved = json.loads(shared_file.read_text(encoding="utf-8"))
        check(saved["mapping"] == [1, 2], "Pages: привязка из печати сохранена в конфиг")

        # свет
        server.mock.controls.clear()
        cap.on_message({"type": "light", "on": True})
        check(wait_until(lambda: any(c["cmd"] == "lightControl_cmd" for c in server.mock.controls)),
              "Pages: управление светом")

        cap.on_unload()

        # --- предпросмотр materialMappings --------------------------------
        check(isinstance(page_state.get("wire_preview"), list), "Pages: есть wire_preview")
        check(len(page_state["wire_preview"]) == 2 and
              page_state["wire_preview"][0]["toolId"] == 0 and
              page_state["wire_preview"][0]["slotId"] == 1 and
              page_state["wire_preview"][0]["materialName"] == "PLA",
              "Pages: предпросмотр materialMappings T0->слот 1")
        check(not page_state.get("wire_errors"), "Pages: ошибок проверки привязки нет")

        # --- профили принтеров --------------------------------------------
        cap.on_message({"type": "save_settings", "settings": {
            "active_profile": "AD5X тест",
            "profiles": saved.get("profiles", []),
            "protocol": "flashforge",
            "printer_ip": "127.0.0.1",
            "flashforge_port": port,
            "serial_number": "SN12345",
            "check_code": "1234",
            "moonraker": f"http://127.0.0.1:{port}",
            "poll_seconds": 2,
        }})
        check(wait_until(lambda: state_msgs() and state_msgs()[-1]["config"].get("active_profile") == "AD5X тест"),
              "Pages: сохранён активный профиль")
        saved_profiles = json.loads(shared_file.read_text(encoding="utf-8"))
        check(any(p["name"] == "AD5X тест" and p["printer_ip"] == "127.0.0.1"
                  for p in saved_profiles.get("profiles", [])),
              "профиль stored в settings.json с адресом")
        check(mod._apply_profile(dict(mod.DEFAULT_CONFIG, profiles=saved_profiles["profiles"],
                                      active_profile="AD5X тест"))["serial_number"] == "SN12345",
              "_apply_profile накладывает параметры профиля")

        # --- Script: диагностика -------------------------------------------
        diag = mod.FlashForgeDiag()
        diag_res = diag.execute()
        text = str(getattr(diag_res, "message", ""))
        check("AD5X" in text and "слот 1" in text and "PLA" in text and "PETG" in text,
              "диагностика: модель, слоты и материалы")
        check("Проверка привязки: OK" in text, "диагностика: проверка привязки OK")
        check("1234" not in text, "диагностика не печатает Check Code")
        check(getattr(diag_res, "status", "") == "success", "диагностика: успешный результат")

        # диагностика при неверных данных
        bad_shared = dict(saved, check_code="0000")
        shared_file.write_text(json.dumps(bad_shared, ensure_ascii=False), encoding="utf-8")
        diag_bad = mod.FlashForgeDiag()
        diag_bad_res = diag_bad.execute()
        bad_text = str(getattr(diag_bad_res, "message", ""))
        check("ОШИБКА" in bad_text and "Check Code" in bad_text, "диагностика: ошибка Check Code")
        check(getattr(diag_bad_res, "status", "") != "success", "диагностика: статус ошибки")
        shared_file.write_text(json.dumps(saved, ensure_ascii=False), encoding="utf-8")

        # --- Slicing pipeline: запоминание G-code ---------------------------
        keeper = mod.GCodeKeeper()
        ctx_wrong = SimpleNamespace(step="posSlice", gcode_path=str(gcode_file), output_name="x")
        res = keeper.execute(ctx_wrong)
        check(getattr(res, "status", "") == "success" and mod.STATE["last_gcode"] == "",
              "slicing: другие шаги игнорируются")
        ctx = SimpleNamespace(step="psGCodePostProcess", gcode_path=str(gcode_file), output_name="benchy")
        res = keeper.execute(ctx)
        check(mod.STATE["last_gcode"] == str(gcode_file) and "benchy.gcode" in str(getattr(res, "message", "")),
              "slicing: gcode_path запомнен")

        # страница видит last_gcode и подставляет в payload
        cap2 = mod.FlashForgeIFSPage()
        cap2.on_message({"type": "mapping", "mapping": [1, 2]})
        local_states = [m["data"] for m in cap2.posted if m.get("type") == "state"]
        check(local_states and local_states[-1]["last_gcode"] == str(gcode_file),
              "Pages: last_gcode из slicing в состоянии")
        cap2.on_unload()
    finally:
        try:
            server.shutdown()
            server.server_close()
        except Exception:
            pass
        shutil.rmtree(tmp_root, ignore_errors=True)

    print(f"\nПройдено проверок: {PASSED}, ошибок: {FAILED}")
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
