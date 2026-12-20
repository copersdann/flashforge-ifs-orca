# /// script
# requires-python = ">=3.12"
# dependencies = []
#
# [tool.orcaslicer.plugin]
# name = "FlashForge IFS Studio"
# description = "Аналог IFS-части Flash Studio Desktop для OrcaSlicer: слоты IFS (AD5X), материалы и цвета, загрузка/выгрузка, привязка филаментов проекта и печать. Работает со стоковой прошивкой FlashForge (LAN API, порт 8898) и с Moonraker/Z-Mod."
# author = "OrcaPlugins"
# version = "0.3.0"
# ///
"""FlashForge IFS Studio — аналог IFS-части Flash Studio Desktop для OrcaSlicer.

Что умеет:
  * стоковая прошивка FlashForge AD5X (LAN API HTTP, порт 8898):
      /detail, /control (ms_cmd, msConfig_cmd, jobCtl_cmd, stateCtrl_cmd),
      /uploadGcode, /printGcode; нужны Serial Number и Check Code принтера,
      на принтере должен быть включён LAN Only Mode;
  * альтернативный транспорт Moonraker + Z-Mod (http://host:7125):
      zmod_color, AFC_lane/AFC_stepper, print_stats; макросы CHANGE_ZCOLOR,
      IN_ZCOLOR / _T_IN_ZCOLOR / _T_OUT;
  * показывает слоты IFS (AD5X — 4 слота): наличие филамента, готовность,
    материал, цвет, активный слот, операция загрузки/выгрузки;
  * меняет материал и цвет слота (сток: msConfig_cmd с палитрой 24 цветов;
    Moonraker: CHANGE_ZCOLOR);
  * загружает/выгружает филамент слота (сток: ms_cmd 0/1/2; Moonraker: IN_ZCOLOR);
  * берёт филаменты текущего проекта OrcaSlicer, сопоставляет их со слотами IFS
    (вручную или автоматически) и проверяет готовность до печати;
  * запоминает путь последнего экспортированного G-code при слайсинге;
  * загружает G-code на принтер и запускает печать с materialMappings
    (сток) либо с параметром tools (Moonraker), а также ставит паузу,
    возобновляет и отменяет печать;
  * отдельный script-пункт «FlashForge IFS: диагностика» в диалоге плагинов.

Сетевые действия выполняются в фоновых потоках, чтобы не блокировать интерфейс.
"""
from __future__ import annotations

import base64
import html
import json
import os
import re
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zipfile

import orca

DEFAULT_PRINTER_IP = "192.168.1.183"
DEFAULT_FLASHFORGE_PORT = 8898
DEFAULT_MOONRAKER = "http://192.168.1.183:7125"
MAX_SLOTS = 8
MAX_UPLOAD_BYTES = 512 * 1024 * 1024
FF_REQUEST_TIMEOUT = 8.0
# Резервное значение таймаута загрузки. Теперь пользователь может переопределить
# его в настройках (upload_timeout): большие G-code файлы и медленная сеть AD5X
# иногда требуют больше 15 минут (см. улучшение 9).
FF_UPLOAD_TIMEOUT = 900.0

# ===========================================================================
# УЛУЧШЕНИЕ 4: настраиваемый таймаут для «долгих» команд станции IFS.
# Почему это важно: команда Load/Unload филамента — это не мгновенный HTTP-запрос,
# а реальное движение моторов и подача пластика, которое занимает десятки секунд.
# Раньше все команды использовали короткий FF_REQUEST_TIMEOUT (8 сек), поэтому
# плагин показывал ошибку ещё до того, как принтер закончил операцию.
# Выносим значение в конфиг, чтобы пользователь мог увеличить его под своё железо.
# ===========================================================================

DEFAULT_CONFIG = {
    "protocol": "flashforge",      # flashforge | moonraker | auto
    "printer_ip": DEFAULT_PRINTER_IP,
    "flashforge_port": DEFAULT_FLASHFORGE_PORT,
    "serial_number": "",
    "check_code": "",
    "moonraker": DEFAULT_MOONRAKER,
    "poll_seconds": 5,
    # УЛУЧШЕНИЕ 4: сколько секунд ждать ответа на ms_cmd / msConfig_cmd / jobCtl_cmd.
    # 30 сек — компромисс: дольше обычной загрузки филамента, но не «вечно».
    "control_timeout": 30,
    # УЛУЧШЕНИЕ 9: сколько секунд ждать загрузку G-code на принтер.
    # 900 сек (15 мин) — запас для больших файлов по медленной сети.
    "upload_timeout": 900,
    "model_mode": "auto",          # auto | ad5x | c5pro
    "allow_mismatch": False,       # разрешить печать при несовпадении материала
    "mapping": [],                 # индекс инструмента T -> номер слота IFS (1..N) или None
    "leveling": True,
    "flow_cali": False,
    "time_lapse_video": False,
    "first_layer_inspection": False,
    "last_file": "",
}

DEFAULT_MATERIALS = [
    "PLA", "PETG", "ABS", "ASA", "TPU", "PLA-CF", "PETG-CF", "SILK", "PA", "PC",
]

#: 24-цветная палитра прошивки AD5X (hex с '#', как отправляется в msConfig_cmd).
AD5X_PALETTE = [
    ("White", "#FFFFFF"),
    ("Yellow", "#FEF043"),
    ("Light Green", "#DCF478"),
    ("Green", "#0ACC38"),
    ("Dark Green", "#067749"),
    ("Teal", "#0C6283"),
    ("Cyan", "#0DE2A0"),
    ("Light Blue", "#75D9F3"),
    ("Blue", "#45A8F9"),
    ("Dark Blue", "#2750E0"),
    ("Purple", "#46328E"),
    ("Violet", "#A03CF7"),
    ("Magenta", "#F330F9"),
    ("Pink", "#D4B0DC"),
    ("Coral", "#F95D73"),
    ("Red", "#F72224"),
    ("Brown", "#7C4B00"),
    ("Orange", "#F98D33"),
    ("Cream", "#FDEBD5"),
    ("Tan", "#D3C4A3"),
    ("Dark Brown", "#AF7836"),
    ("Gray", "#898989"),
    ("Light Gray", "#BCBCBC"),
    ("Black", "#161616"),
]

#: 14 материалов, которые прошивка AD5X показывает в UI материальной станции.
AD5X_MATERIALS = [
    "PLA", "PLA-CF", "PETG", "PETG-CF", "ABS", "TPU", "SILK", "PA", "PA-CF",
    "PAHT-CF", "PC", "PC-ABS", "PET-CF", "PPS-CF",
]

_FF_ENDPOINTS = ("/detail", "/product", "/control", "/uploadGcode", "/printGcode", "/gcodeList")
_MR_ENDPOINTS = (
    "/printer/info",
    "/printer/objects/list",
    "/printer/objects/query",
    "/printer/gcode/script",
    "/printer/print/start",
    "/printer/print/pause",
    "/printer/print/resume",
    "/printer/print/cancel",
    "/server/files/upload",
)
# Статический список URL для IP по умолчанию. Оставляем его как резервный
# (и для обратной совместимости автотестов), но реально используем функцию
# _permission_urls() ниже, которая строит URL под текущий адрес принтера.
PERMISSION_URLS = (
    [f"http://{DEFAULT_PRINTER_IP}:{DEFAULT_FLASHFORGE_PORT}{path}" for path in _FF_ENDPOINTS]
    + [DEFAULT_MOONRAKER + path for path in _MR_ENDPOINTS]
)


# ===========================================================================
# УЛУЧШЕНИЕ 5: права доступа к сети для ПРОИЗВОЛЬНОГО IP принтера.
#
# Ограничение фреймворка: orca.request_permissions(...) вызывается внутри
# register_capabilities(), т.е. ДО того, как загружен конфиг плагина. Мы не можем
# узнать сохранённый IP в этот момент. Поэтому:
#   1) строим список по IP из переданного cfg (или по умолчанию);
#   2) если пользователь позже сменит IP, OrcaSlicer всё равно покажет диалог
#      разрешения при первом обращении к новому адресу — это нормально, и мы
#      честно пишем об этом в UI (см. подсказку рядом с полем IP).
# ===========================================================================
def _permission_urls(cfg=None):
    cfg = cfg or DEFAULT_CONFIG
    # _norm_host определена ниже; здесь используем простой разбор, чтобы не
    # создавать циклическую зависимость (функция будет доступна в момент вызова).
    raw_ip = str(cfg.get("printer_ip") or DEFAULT_PRINTER_IP).strip()
    if "://" in raw_ip:
        raw_ip = urllib.parse.urlsplit(raw_ip).hostname or DEFAULT_PRINTER_IP
    host = raw_ip or DEFAULT_PRINTER_IP
    port = _clamp(cfg.get("flashforge_port"), 1, 65535, DEFAULT_FLASHFORGE_PORT)
    moon = str(cfg.get("moonraker") or DEFAULT_MOONRAKER).strip() or DEFAULT_MOONRAKER
    if "://" not in moon:
        moon = "http://" + moon
    moon = moon.rstrip("/")
    return (
        [f"http://{host}:{port}{path}" for path in _FF_ENDPOINTS]
        + [moon + path for path in _MR_ENDPOINTS]
    )


# ===========================================================================
# УЛУЧШЕНИЕ 3: маскировка секретов в любых текстовых сообщениях.
# Check Code — короткий код доступа, который принтер показывает на экране.
# OrcaSlicer НЕ предоставляет защищённого хранилища (keyring/vault), поэтому
# мы честно храним его в settings.json плагина с правами пользователя и
# хотя бы не «светим» значение в логах, тостах и диагностике.
# Мы НЕ шифруем «для вида»: ключ шифрования всё равно лежал бы рядом,
# и это создало бы ложное чувство безопасности.
# ===========================================================================
def _mask_secret(value):
    text = str(value or "").strip()
    if not text:
        return ""
    if len(text) <= 4:
        # Короткий код: показывать нечего, маскируем полностью.
        return "*" * len(text)
    # Оставляем по 2 символа с каждого края — достаточно, чтобы пользователь
    # понял «какой именно код задан», не раскрывая его целиком.
    return f"{text[:2]}{'*' * (len(text) - 4)}{text[-2:]}"


# ===========================================================================
# УЛУЧШЕНИЕ 6: превью неожиданного ответа сервера.
# Если на порту 8898 отвечает не принтер (другой сервис, веб-морда, прокси),
# мы получаем HTML или мусор вместо JSON. Раньше пользователь видел только
# «ошибка парсинга». Теперь добавляем первые 200 символов ответа — этого
# обычно хватает, чтобы понять, кто именно отвечает.Перед вставкой в сообщение
# маскируем возможный checkCode, чтобы не утечка секрета через превью.
# ===========================================================================
def _response_preview(raw, cfg=None):
    if raw is None:
        return ""
    if isinstance(raw, bytes):
        text = raw.decode("utf-8", errors="replace")
    else:
        text = str(raw)
    text = " ".join(text.split())[:200]
    check = str((cfg or {}).get("check_code") or "").strip()
    if check and check in text:
        # Заменяем реальный код на маску, затем ещё раз маскируем «на всякий».
        text = text.replace(check, _mask_secret(check))
        text = text.replace(_mask_secret(check), "****")
    return text


# ===========================================================================
# УЛУЧШЕНИЕ 7: человекочитаемые стадии работы материальной станции.
# Точная семантика числовых кодов stateAction / stateStep в публичной
# документации FlashForge отсутствует — это ЭВРИСТИКА, собранная по поведению
# прошивки AD5X. Поэтому рядом с текстом мы всегда оставляем и сырые числа:
# если догадка окажется неверной, информация не потеряется.
# ===========================================================================
FF_STATE_ACTIONS = {
    0: "нет операции",
    1: "загрузка филамента",
    2: "выгрузка филамента",
    3: "смена материала",
    4: "калибровка/продвижение",
}
FF_STATE_STEPS = {
    0: "ожидание",
    1: "подготовка",
    2: "подача",
    3: "завершение",
}


def _station_stage_text(action, step, loading_slot=None):
    """Описание текущей операции станции IFS + сырые коды в скобках."""
    action = _to_int(action, 0)
    step = _to_int(step, 0)
    label = FF_STATE_ACTIONS.get(action, f"неизвестная операция ({action})")
    if action and step:
        step_label = FF_STATE_STEPS.get(step, f"шаг {step}")
        label += f", {step_label}"
    if loading_slot is not None:
        label += f", слот {loading_slot}"
    return f"{label} [stateAction={action}, stateStep={step}]"


# Общее состояние между capability одного плагина (модуль один на плагин).
STATE_LOCK = threading.Lock()
STATE = {
    "last_gcode": "",
    "last_output_name": "",
    "last_remote_file": "",
}

# ---------------------------------------------------------------------------
# Общие вспомогательные функции
# ---------------------------------------------------------------------------


def _clamp(value, low, high, default):
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return max(low, min(high, number))


def _to_int(value, default=0):
    try:
        if isinstance(value, bool):
            return default
        return int(value)
    except (TypeError, ValueError):
        return default


def _as_text(value):
    """Привести значение конфигурации OrcaSlicer к строке."""
    if value is None:
        return ""
    if isinstance(value, (list, tuple)):
        return str(value[0]) if value else ""
    text = str(value).strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
        text = text[1:-1]
    return text


def _first_part(value):
    """Из вектора OrcaSlicer ('PLA;PETG' / list) взять элемент."""
    text = _as_text(value)
    if ";" in text:
        return text.split(";", 1)[0].strip()
    return text


def _norm_color(value, fallback=""):
    text = str(value or "").strip().lstrip("#").strip()
    if re.fullmatch(r"[0-9A-Fa-f]{8}", text):
        text = text[:6]
    if re.fullmatch(r"[0-9A-Fa-f]{6}", text):
        return text.upper()
    return fallback


def _canon_material(value):
    text = _as_text(value).upper().replace("_", " ").strip()
    if not text or text == "?":
        return ""
    text = re.sub(r"\s+", " ", text)
    aliases = {
        "PLA SILK": "SILK",
        "PLA-SILK": "SILK",
        "SILK PLA": "SILK",
        "HS PLA": "PLA",
        "HS-PLA": "PLA",
        "HS PETG": "PETG",
        "HS-PETG": "PETG",
        "ABS+": "ABS",
    }
    return aliases.get(text, text)


def _material_family(material):
    """Семейство материала для мягкого сравнения (PLA-CF ~ PLA и т.п.)."""
    mat = _canon_material(material)
    if mat in ("SILK",):
        return "PLA"
    if mat.startswith("PLA"):
        return "PLA"
    if mat.startswith("PETG"):
        return "PETG"
    if mat.startswith("ABS"):
        return "ABS"
    if mat.startswith("PA"):
        return "PA"
    if mat.startswith("PC"):
        return "PC"
    return mat


def _rgb_tuple(hex6):
    text = str(hex6 or "").strip().lstrip("#")
    if not re.fullmatch(r"[0-9A-Fa-f]{6}", text):
        return None
    return tuple(int(text[i:i + 2], 16) for i in (0, 2, 4))


def _rgb_distance(a, b):
    return sum((x - y) ** 2 for x, y in zip(a, b))


def _palette_name(color6):
    for name, value in AD5X_PALETTE:
        if value.lstrip("#").upper() == color6.upper():
            return name
    return ""


def _snap_color(color, palette_hexes=None):
    """Ближайший цвет палитры. Возвращает (hex с '#', имя цвета)."""
    value = _norm_color(color) or "FFFFFF"
    if not palette_hexes:
        palette_hexes = [item[1] for item in AD5X_PALETTE]
    normalized = []
    for item in palette_hexes:
        hex6 = _norm_color(item)
        if hex6:
            normalized.append(hex6)
    if not normalized:
        return "#" + value, ""
    if value in normalized:
        return "#" + value, _palette_name(value)
    target = _rgb_tuple(value)
    best = min(normalized, key=lambda item: _rgb_distance(target, _rgb_tuple(item)))
    return "#" + best, _palette_name(best)


def _norm_host(value):
    raw = str(value or "").strip()
    if "://" in raw:
        raw = urllib.parse.urlsplit(raw).hostname or ""
    raw = raw.strip()
    if raw.startswith("[") and raw.endswith("]"):
        raw = raw[1:-1]
    if not raw or any(ch.isspace() for ch in raw) or "/" in raw or "@" in raw:
        raise ValueError("Укажите IP-адрес или имя принтера, например 192.168.1.183")
    return raw


def _host_for_url(host):
    if ":" in host and not host.startswith("["):
        return f"[{host}]"
    return host


def _base_url_from_config(cfg):
    raw = str(cfg.get("moonraker") or DEFAULT_MOONRAKER).strip()
    if not raw:
        raw = DEFAULT_MOONRAKER
    if "://" not in raw:
        raw = "http://" + raw
    parsed = urllib.parse.urlsplit(raw)
    if parsed.scheme not in ("http", "https"):
        raise ValueError("Адрес Moonraker должен начинаться с http:// или https://")
    if not parsed.hostname:
        raise ValueError("В адресе Moonraker не указан хост")
    if parsed.username or parsed.password:
        raise ValueError("Учётные данные в адресе Moonraker не поддерживаются")
    if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        raise ValueError("Укажите только схему, хост и порт, например http://192.168.1.183:7125")
    port = parsed.port or (443 if parsed.scheme == "https" else 7125)
    if not 1 <= port <= 65535:
        raise ValueError("Некорректный порт Moonraker")
    host = _host_for_url(parsed.hostname)
    return f"{parsed.scheme}://{host}:{port}"


def _ff_base(cfg):
    host = _norm_host(cfg.get("printer_ip") or DEFAULT_PRINTER_IP)
    port = _clamp(cfg.get("flashforge_port"), 1, 65535, DEFAULT_FLASHFORGE_PORT)
    return f"http://{_host_for_url(host)}:{port}"


def _clean_mapping(value):
    if not isinstance(value, (list, tuple)):
        return []
    result = []
    for item in value[:MAX_SLOTS]:
        if isinstance(item, bool) or item is None:
            result.append(None)
        elif isinstance(item, int) and 1 <= item <= MAX_SLOTS:
            result.append(item)
        elif isinstance(item, str) and item.strip().isdigit() and 1 <= int(item.strip()) <= MAX_SLOTS:
            result.append(int(item.strip()))
        else:
            result.append(None)
    return result


SETTINGS_FILE = "settings.json"


def _storage_dir(capability):
    """Папка данных плагина (вызывать только из callback, не из фонового потока)."""
    try:
        return str(orca.host.plugin.storage() or "")
    except Exception as exc:
        print(f"[flashforge_ifs] storage(): {exc}")
        return ""


def _read_shared_settings(storage_dir):
    if not storage_dir:
        return {}
    path = os.path.join(storage_dir, SETTINGS_FILE)
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_shared_settings(storage_dir, payload):
    if not storage_dir:
        return False
    path = os.path.join(storage_dir, SETTINGS_FILE)
    try:
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
        return True
    except OSError as exc:
        print(f"[flashforge_ifs] запись {path}: {exc}")
        return False


def _load_cfg(capability, storage_dir=None):
    cfg = dict(DEFAULT_CONFIG)
    cfg["mapping"] = []
    try:
        stored = json.loads(capability.get_config() or "{}")
    except Exception:
        stored = {}
    if isinstance(stored, dict):
        cfg.update(stored)
    shared = _read_shared_settings(storage_dir)
    if shared:
        cfg.update(shared)
    if cfg.get("protocol") not in ("flashforge", "moonraker", "auto"):
        cfg["protocol"] = "flashforge"
    try:
        cfg["printer_ip"] = _norm_host(cfg.get("printer_ip") or DEFAULT_PRINTER_IP)
    except ValueError:
        cfg["printer_ip"] = DEFAULT_PRINTER_IP
    cfg["flashforge_port"] = _clamp(cfg.get("flashforge_port"), 1, 65535, DEFAULT_FLASHFORGE_PORT)
    cfg["serial_number"] = str(cfg.get("serial_number") or "").strip()
    cfg["check_code"] = str(cfg.get("check_code") or "").strip()
    cfg["moonraker"] = str(cfg.get("moonraker") or DEFAULT_MOONRAKER).strip() or DEFAULT_MOONRAKER
    cfg["poll_seconds"] = _clamp(cfg.get("poll_seconds"), 2, 120, 5)
    # УЛУЧШЕНИЯ 4 и 9: подтягиваем новые таймауты к безопасным границам.
    # Если в конфиге мусор — тихо подставляем значение по умолчанию.
    cfg["control_timeout"] = _clamp(cfg.get("control_timeout"), 5, 300, DEFAULT_CONFIG["control_timeout"])
    cfg["upload_timeout"] = _clamp(cfg.get("upload_timeout"), 30, 3600, DEFAULT_CONFIG["upload_timeout"])
    if cfg.get("model_mode") not in ("auto", "ad5x", "c5pro"):
        cfg["model_mode"] = "auto"
    for key in ("allow_mismatch", "leveling", "flow_cali", "time_lapse_video", "first_layer_inspection"):
        cfg[key] = bool(cfg.get(key, DEFAULT_CONFIG[key]))
    cfg["last_file"] = str(cfg.get("last_file") or "")
    cfg["mapping"] = _clean_mapping(cfg.get("mapping"))
    return cfg


def _save_cfg(capability, cfg, storage_dir=None):
    payload = dict(DEFAULT_CONFIG)
    payload.update(cfg)
    payload["mapping"] = _clean_mapping(payload.get("mapping"))
    ok = False
    try:
        ok = bool(capability.save_config(json.dumps(payload, ensure_ascii=False)))
    except Exception as exc:
        print(f"[flashforge_ifs] save_config: {exc}")
    if storage_dir:
        ok = _write_shared_settings(storage_dir, payload) or ok
    return ok


# ---------------------------------------------------------------------------
# HTTP-транспорт (stdlib, без системного прокси для LAN)
# ---------------------------------------------------------------------------

_NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class ApiError(RuntimeError):
    def __init__(self, message, permission=False, code=None):
        super().__init__(str(message))
        self.permission = bool(permission)
        self.code = code


def _http_json(url, method="GET", payload=None, body=None, headers=None, timeout=10.0):
    request_headers = {"Accept": "application/json"}
    if headers:
        request_headers.update(headers)
    if payload is not None:
        body = json.dumps(payload).encode("utf-8")
        request_headers.setdefault("Content-Type", "application/json")
    request = urllib.request.Request(url, data=body, headers=request_headers, method=method)
    try:
        with _NO_PROXY_OPENER.open(request, timeout=timeout) as response:
            raw = response.read()
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode("utf-8", "replace")[:300]
        except Exception:
            pass
        # УЛУЧШЕНИЕ 6/3: превью ответа может содержать присланный нами
        # checkCode — маскируем его, даже если сервер «отозвался» текстом.
        check = ""
        if headers:
            check = str(headers.get("checkCode") or "")
        if check and check in detail:
            detail = detail.replace(check, _mask_secret(check))
        raise ApiError(f"HTTP {exc.code} {url}: {detail}".strip(), code=exc.code) from exc
    except urllib.error.URLError as exc:
        reason = exc.reason
        if isinstance(reason, PermissionError) or "Permission" in str(reason):
            raise ApiError(
                "OrcaSlicer запросил разрешение на сеть — подтвердите диалог и нажмите «Обновить»",
                permission=True,
            ) from exc
        raise ApiError(f"Нет связи с {url}: {reason}") from exc
    except PermissionError as exc:
        raise ApiError(
            "OrcaSlicer запросил разрешение на сеть — подтвердите диалог и нажмите «Обновить»",
            permission=True,
        ) from exc
    except TimeoutError as exc:
        raise ApiError(f"Таймаут запроса к {url}") from exc
    except OSError as exc:
        raise ApiError(f"Сетевая ошибка ({url}): {exc}") from exc
    if not raw:
        return None
    text = raw.decode("utf-8", "replace")
    try:
        return json.loads(text)
    except ValueError:
        return text[:500]


def _multipart_body(field_name, filename, content_bytes, content_type="application/octet-stream"):
    boundary = "----OrcaIFS" + uuid.uuid4().hex
    safe_name = re.sub(r'[^A-Za-z0-9._+-]', "_", os.path.basename(filename)) or "file.bin"
    head = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="{field_name}"; filename="{safe_name}"\r\n'
        f"Content-Type: {content_type}\r\n\r\n"
    ).encode("utf-8")
    tail = f"\r\n--{boundary}--\r\n".encode("utf-8")
    return head + content_bytes + tail, f"multipart/form-data; boundary={boundary}", safe_name


# ---------------------------------------------------------------------------
# Стоковый FlashForge LAN API (порт 8898)
# ---------------------------------------------------------------------------


def _ff_post(cfg, path, payload=None, timeout=FF_REQUEST_TIMEOUT):
    base = _ff_base(cfg)
    body = {
        "serialNumber": str(cfg.get("serial_number") or ""),
        "checkCode": str(cfg.get("check_code") or ""),
    }
    if payload:
        body.update(payload)
    return _http_json(base + path, method="POST", payload=body, timeout=timeout)


def _ff_detail(cfg):
    data = _ff_post(cfg, "/detail", None, timeout=6.0)
    # УЛУЧШЕНИЕ 6: если на 8898 отвечает не принтер, _http_json вернёт строку
    # вместо словаря. Показываем превью ответа, чтобы было понятно, кто именно
    # отвечает (HTML, JSON другой службы и т.п.). Секрет в превью маскируется.
    if not isinstance(data, dict):
        preview = _response_preview(data, cfg)
        raise ApiError(
            "Неожиданный ответ /detail — похоже, на порту 8898 отвечает не принтер "
            f"(нужен LAN Only Mode): {preview or '(пустой ответ)'}"
        )
    code = data.get("code")
    if code not in (0, None):
        msg = str(data.get("message") or "").strip()
        if code == -2:
            raise ApiError(
                "Принтер не в режиме LAN Only. Включите LAN Only Mode в меню принтера "
                "(сеть/настройки) и перезагрузите его — без этого HTTP API AD5X не запускается.",
                code=code,
            )
        if code == 1:
            low = msg.lower()
            if "sn is different" in low:
                raise ApiError("Неверный серийный номер принтера (serialNumber). Проверьте настройки.", code=code)
            if "access code is different" in low:
                raise ApiError("Неверный Check Code принтера. Проверьте настройки.", code=code)
            raise ApiError(f"Принтер отклонил серийный номер или Check Code (код {code}): {msg}", code=code)
        raise ApiError(f"Принтер отклонил /detail (код {code}): {msg}", code=code)
    detail = data.get("detail")
    if isinstance(detail, str):
        try:
            detail = json.loads(detail)
        except ValueError:
            detail = None
    if not isinstance(detail, dict):
        preview = _response_preview(detail, cfg)
        raise ApiError(f"В ответе /detail нет объекта detail: {preview or '(пустой)'}")
    return detail


def _ff_control(cfg, cmd, args, timeout=None):
    """Отправить команду управления (/control).

    УЛУЧШЕНИЕ 4: timeout больше НЕ фиксирован. Если пользователь не задал его
    в настройках, берём control_timeout из конфига. Команды Load/Unload — долгие:
    принтер может отвечать 20–40 секунд, и старый 12-секундный таймаут
    приводил к ложным ошибкам. Мы ждём столько, сколько нужно механике.
    """
    wait = timeout if timeout is not None else _clamp(
        cfg.get("control_timeout"), 5, 300, DEFAULT_CONFIG["control_timeout"]
    )
    data = _ff_post(cfg, "/control", {"payload": {"cmd": cmd, "args": args}}, timeout=wait)
    if isinstance(data, dict) and data.get("code") == 0:
        return True, str(data.get("message") or "")
    if isinstance(data, dict):
        return False, f"код {data.get('code')}: {data.get('message') or ''}".strip()
    # УЛУЧШЕНИЕ 6: превью вместо «неожиданный ответ»
    return False, "неожиданный ответ: " + (_response_preview(data, cfg) or "(пустой)")


def _ff_model_name(detail):
    pid = _to_int(detail.get("pid"), 0)
    names = {
        35: "Adventurer 5M",
        36: "Adventurer 5M Pro",
        38: "AD5X",
        40: "Creator 5",
        41: "Creator 5 Pro",
    }
    if pid in names:
        return names[pid]
    return str(detail.get("model") or detail.get("name") or "FlashForge")


FF_STATUS_MAP = {
    "ready": ("standby", "Ожидание"),
    "standby": ("standby", "Ожидание"),
    "printing": ("printing", "Печать"),
    "heating": ("heating", "Нагрев"),
    "pause": ("paused", "Пауза"),
    "paused": ("paused", "Пауза"),
    "pausing": ("paused", "Пауза"),
    "completed": ("complete", "Завершено"),
    "complete": ("complete", "Завершено"),
    "cancel": ("cancelled", "Отменено"),
    "canceled": ("cancelled", "Отменено"),
    "cancelled": ("cancelled", "Отменено"),
    "canceling": ("busy", "Отмена…"),
    "error": ("error", "Ошибка"),
    "busy": ("busy", "Занят"),
    "calibrate_doing": ("busy", "Калибровка"),
    "downloading": ("busy", "Передача файла"),
    "loading": ("busy", "Загрузка филамента"),
    "unloading": ("busy", "Выгрузка филамента"),
}


def _ff_normalize_status(detail, cfg):
    ms = detail.get("matlStationInfo")
    if not isinstance(ms, dict):
        ms = {}
    raw_slots = ms.get("slotInfos")
    if not isinstance(raw_slots, list):
        raw_slots = []
    by_id = {}
    fallback_id = 0
    for item in raw_slots:
        if not isinstance(item, dict):
            continue
        fallback_id += 1
        sid = _to_int(item.get("slotId"), 0)
        if sid <= 0:
            sid = fallback_id
        by_id[sid] = item
    slot_count = _to_int(ms.get("slotCnt"), 0) or len(by_id)
    pid = _to_int(detail.get("pid"), 0)
    has_station = detail.get("hasMatlStation") is True or slot_count > 0 or bool(by_id)
    if not has_station and pid == 38:
        # AD5X всегда имеет материальную станцию, даже если прошивка не прислала флаг.
        has_station = True
        slot_count = 4
    if has_station and slot_count <= 0:
        slot_count = 4
    slot_count = max(0, min(MAX_SLOTS, slot_count))

    active_slot = _to_int(ms.get("currentSlot"), 0) or None
    loading_slot = _to_int(ms.get("currentLoadSlot"), 0) or None
    state_action = _to_int(ms.get("stateAction"), 0)
    state_step = _to_int(ms.get("stateStep"), 0)
    station_busy = bool(state_action) or bool(loading_slot)

    slots = []
    for number in range(1, slot_count + 1):
        item = by_id.get(number) or {}
        present = item.get("hasFilament") is True
        material_raw = str(item.get("materialName") or "")
        material = _canon_material(material_raw)
        color = _norm_color(item.get("materialColor"), "")
        busy_slot = station_busy and (loading_slot == number or active_slot == number)
        ready = present and material not in ("", "?") and not busy_slot
        slots.append({
            "slot": number,
            "present": bool(present),
            "ready": bool(ready),
            "material": material,
            "material_raw": material_raw,
            "color": color,
            "color_name": _palette_name(color) if color else "",
            "spool_id": None,
            "active": active_slot == number,
            "loading": bool(busy_slot),
        })

    raw_status = str(detail.get("status") or detail.get("printStatus") or "ready").strip().lower()
    state, state_label = FF_STATUS_MAP.get(raw_status, ("busy", raw_status or "—"))

    def temp(current, target):
        cur = detail.get(current)
        tgt = detail.get(target)
        try:
            cur = round(float(cur), 1) if cur is not None else None
        except (TypeError, ValueError):
            cur = None
        try:
            tgt = round(float(tgt), 1) if tgt is not None else None
        except (TypeError, ValueError):
            tgt = None
        return {"actual": cur, "target": tgt}

    progress_raw = detail.get("printProgress")
    try:
        progress = max(0, min(100, round(float(progress_raw) * 100)))
    except (TypeError, ValueError):
        progress = 0

    can_start = state in ("standby", "complete", "cancelled", "error") and not station_busy
    busy = state in ("printing", "paused", "heating", "busy") or station_busy

    return {
        "online": True,
        "protocol": "flashforge",
        "base_url": _ff_base(cfg),
        "firmware": str(detail.get("firmwareVersion") or ""),
        "model": _ff_model_name(detail),
        "name": str(detail.get("name") or detail.get("model") or ""),
        "ip": str(detail.get("ipAddr") or ""),
        "mac": str(detail.get("macAddr") or ""),
        "has_station": bool(has_station),
        "ifs_enabled": bool(has_station),
        "zmod": False,
        "style": "ad5x",
        "state": state,
        "state_label": state_label,
        "message": "",
        "error_code": str(detail.get("errorCode") or ""),
        "filename": str(detail.get("printFileName") or ""),
        "progress": progress,
        "layer": detail.get("printLayer"),
        "total_layers": detail.get("targetPrintLayer"),
        "nozzle": temp("rightTemp", "rightTargetTemp"),
        "bed": temp("platTemp", "platTargetTemp"),
        "chamber": temp("chamberTemp", "chamberTargetTemp"),
        "active_slot": active_slot,
        "state_action": state_action,
        "state_step": state_step,
        "loading_slot": loading_slot,
        "station_busy": station_busy,
        # УЛУЧШЕНИЕ 7: человекочитаемая стадия рядом с сырыми кодами.
        "station_stage": _station_stage_text(state_action, state_step, loading_slot),
        "homed": "",
        "can_start": bool(can_start),
        "busy": bool(busy),
        "lights_on": str(detail.get("lightStatus") or "").lower() == "open",
        "valid_types": list(AD5X_MATERIALS),
        "hidden_types": [],
        "palette": [value.lstrip("#") for _, value in AD5X_PALETTE],
        "slots": slots,
        "slot_count": slot_count,
    }


def _offline_snapshot(cfg, error, permission=False, protocol=None):
    proto = protocol or cfg.get("protocol") or "flashforge"
    try:
        base = _ff_base(cfg) if proto == "flashforge" else _base_url_from_config(cfg)
    except Exception:
        base = str(cfg.get("moonraker") or DEFAULT_MOONRAKER)
    return {
        "online": False,
        "protocol": proto,
        "base_url": base,
        "firmware": "",
        "model": "",
        "name": "",
        "has_station": False,
        "ifs_enabled": None,
        "zmod": False,
        "style": _detect_style(cfg, [], None),
        "state": "offline",
        "state_label": "Нет связи",
        "message": "",
        "error_code": "",
        "filename": "",
        "progress": 0,
        "layer": None,
        "total_layers": None,
        "nozzle": {"actual": None, "target": None},
        "bed": {"actual": None, "target": None},
        "chamber": {"actual": None, "target": None},
        "active_slot": None,
        "state_action": 0,
        "state_step": 0,
        "loading_slot": None,
        "station_busy": False,
        "station_stage": _station_stage_text(0, 0),
        "homed": "",
        "can_start": False,
        "busy": False,
        "lights_on": None,
        "valid_types": list(AD5X_MATERIALS),
        "hidden_types": [],
        "palette": [value.lstrip("#") for _, value in AD5X_PALETTE],
        "slots": [],
        "slot_count": 0,
        "error": str(error),
        "permission": bool(permission),
    }


# ---------------------------------------------------------------------------
# Moonraker / Z-Mod
# ---------------------------------------------------------------------------


def _mr_call(cfg, method, path, payload=None, timeout=10.0, base=None):
    base = base or _base_url_from_config(cfg)
    url = base.rstrip("/") + path
    data = _http_json(url, method=method, payload=payload, timeout=timeout)
    if isinstance(data, dict) and "error" in data:
        error = data["error"]
        message = error.get("message") if isinstance(error, dict) else str(error)
        raise ApiError(f"Moonraker: {message}")
    if isinstance(data, dict) and "result" in data:
        return data["result"]
    return data


def _mr_list_objects(cfg, cache, base):
    names = cache.get(base) if isinstance(cache, dict) else None
    if not names:
        result = _mr_call(cfg, "GET", "/printer/objects/list", timeout=6.0, base=base)
        names = list((result or {}).get("objects") or [])
        if not names:
            raise ApiError("Moonraker вернул пустой список объектов")
        if isinstance(cache, dict):
            cache[base] = names
    return names


FIXED_STATUS_OBJECTS = {
    "print_stats",
    "virtual_sdcard",
    "toolhead",
    "extruder",
    "heater_bed",
    "zmod_color",
    "AFC",
    "gcode_move",
    "display_status",
    "idle_timeout",
    "fan",
    "fan_generic fanM106",
    "led chamber_led",
    "heater_generic chamber_heater",
    "gcode_macro _T_HEATER",
    "gcode_macro SAVE_VARIABLE",
}
LANE_RE = re.compile(r"^AFC_(?:stepper|lane) lane[1-9][0-9]*$")
EXTRUDER_RE = re.compile(r"^extruder[1-9]$")


def _wanted_objects(names):
    wanted = []
    for name in sorted(set(names)):
        if name in FIXED_STATUS_OBJECTS or LANE_RE.match(name) or EXTRUDER_RE.match(name):
            wanted.append(name)
    return wanted


def _fetch_moonraker(cache, cfg):
    """Получить статус Moonraker, нормализованный в общий формат UI."""
    base = _base_url_from_config(cfg)
    names = _mr_list_objects(cfg, cache, base)
    wanted = _wanted_objects(names)
    if "print_stats" not in wanted:
        raise ApiError("Moonraker не сообщает объект print_stats")
    # POST без query-строки: аудит сети сверяет URL целиком, а набор объектов
    # (AFC-линии и т.п.) у разных принтеров разный.
    try:
        result = _mr_call(
            cfg, "POST", "/printer/objects/query", {name: None for name in wanted},
            timeout=6.0, base=base,
        )
    except ApiError:
        # Набор объектов мог измениться после перезагрузки Klipper — перечитаем список.
        if isinstance(cache, dict):
            cache.pop(base, None)
        names = _mr_list_objects(cfg, cache, base)
        wanted = _wanted_objects(names)
        result = _mr_call(
            cfg, "POST", "/printer/objects/query", {name: None for name in wanted},
            timeout=6.0, base=base,
        )
    status = (result or {}).get("status") if isinstance(result, dict) else None
    if not isinstance(status, dict) or "print_stats" not in status:
        raise ApiError("Moonraker вернул неполный статус принтера")
    return _normalize_status(status, names, cfg, base), base


STATE_LABELS = {
    "standby": "Ожидание",
    "printing": "Печать",
    "paused": "Пауза",
    "complete": "Завершено",
    "cancelled": "Отменено",
    "error": "Ошибка",
}


def _detect_style(cfg, names, zmod):
    mode = cfg.get("model_mode", "auto")
    if mode in ("ad5x", "c5pro"):
        return mode
    name_set = set(names or [])
    if "gcode_macro _T_IN_ZCOLOR" in name_set or (
        "gcode_macro _T_OUT" in name_set and "gcode_macro IN_ZCOLOR" not in name_set
    ):
        return "c5pro"
    if "gcode_macro IN_ZCOLOR" in name_set:
        return "ad5x"
    if isinstance(zmod, dict) and "ifs" in zmod:
        return "ad5x"
    return "ad5x"


def _normalize_status(status, names, cfg, base):
    stats = status.get("print_stats") or {}
    info = stats.get("info") if isinstance(stats.get("info"), dict) else {}
    sdcard = status.get("virtual_sdcard") or {}
    toolhead = status.get("toolhead") or {}
    extruder_name = toolhead.get("extruder") if isinstance(toolhead.get("extruder"), str) else "extruder"
    extruder = status.get(extruder_name) or status.get("extruder") or {}
    bed = status.get("heater_bed") or {}
    chamber = status.get("heater_generic chamber_heater") or {}
    zmod = status.get("zmod_color")
    zmod = zmod if isinstance(zmod, dict) else {}
    zmod_present = isinstance(status.get("zmod_color"), dict)

    state = str(stats.get("state") or "standby").lower()
    state_map = {
        "standby": "standby",
        "printing": "printing",
        "paused": "paused",
        "complete": "complete",
        "completed": "complete",
        "cancelled": "cancelled",
        "canceled": "cancelled",
        "error": "error",
    }
    norm_state = state_map.get(state, state)
    if norm_state not in STATE_LABELS:
        STATE_LABELS[norm_state] = state or "—"

    filename = str(stats.get("filename") or "")
    progress = sdcard.get("progress")
    try:
        progress_pct = max(0, min(100, round(float(progress) * 100)))
    except (TypeError, ValueError):
        progress_pct = 0

    def heater(obj):
        try:
            actual = round(float(obj.get("temperature")), 1)
        except (TypeError, ValueError):
            actual = None
        try:
            target = round(float(obj.get("target")), 1)
        except (TypeError, ValueError):
            target = None
        return {"actual": actual, "target": target}

    valid_types = []
    for item in zmod.get("valid_types") or []:
        text = _canon_material(item)
        if text and text not in valid_types:
            valid_types.append(text)
    hidden_types = {str(item).upper() for item in (zmod.get("hidden_types") or [])}
    palette = []
    for item in zmod.get("palette") or []:
        color = _norm_color(item)
        if color and color not in palette:
            palette.append(color)

    raw_items = {}
    for item in zmod.get("slots") or []:
        if not isinstance(item, dict):
            continue
        slot_id = _to_int(item.get("ID"), 0)
        if slot_id > 0:
            raw_items[slot_id] = item
    slot_count = _to_int(zmod.get("color_limit"), 0)
    if slot_count <= 0:
        slot_count = len(raw_items)
    slot_count = max(0, min(MAX_SLOTS, slot_count))

    active_slot = None
    active_raw = zmod.get("active_tool_id")
    if isinstance(active_raw, int) and not isinstance(active_raw, bool) and active_raw >= 0:
        candidate = active_raw + 1
        if candidate <= max(slot_count, MAX_SLOTS):
            active_slot = candidate

    slots = []
    for number in range(1, slot_count + 1):
        item = raw_items.get(number) or {}
        lane = status.get(f"AFC_stepper lane{number}") or status.get(f"AFC_lane lane{number}") or {}
        if not isinstance(lane, dict):
            lane = {}
        material_raw = lane.get("material") or item.get("Material") or ""
        material = _canon_material(material_raw)
        color = _norm_color(lane.get("color") or item.get("HEX"), "")
        if "hasFilament" in item:
            present = item.get("hasFilament") is True
        else:
            present = material not in ("", "?") or bool(_norm_color(item.get("HEX")))
        ready = present and material not in ("", "?")
        if lane and (lane.get("prep") is not True or lane.get("load") is not True):
            ready = False
        spool_raw = lane.get("spool_id")
        spool_id = None
        if isinstance(spool_raw, int) and not isinstance(spool_raw, bool) and spool_raw > 0:
            spool_id = spool_raw
        elif isinstance(spool_raw, str) and spool_raw.strip().isdigit() and int(spool_raw.strip()) > 0:
            spool_id = int(spool_raw.strip())
        slots.append({
            "slot": number,
            "present": bool(present),
            "ready": bool(ready),
            "material": material,
            "material_raw": str(material_raw or ""),
            "color": color,
            "color_name": _palette_name(color) if color else "",
            "spool_id": spool_id,
            "active": active_slot == number,
            "loading": False,
        })

    busy = norm_state in ("printing", "paused")
    can_start = norm_state in ("standby", "complete", "cancelled", "error")
    idle_state = str((status.get("idle_timeout") or {}).get("state") or "")
    if can_start and idle_state == "Printing":
        can_start = False

    style = _detect_style(cfg, names, zmod)
    ifs_flag = zmod.get("ifs")
    ifs_enabled = ifs_flag if isinstance(ifs_flag, bool) else None

    return {
        "online": True,
        "protocol": "moonraker",
        "base_url": base,
        "firmware": "",
        "model": "Z-Mod",
        "name": "",
        "has_station": bool(slot_count),
        "zmod": zmod_present,
        "style": style,
        "ifs_enabled": ifs_enabled,
        "state": norm_state,
        "state_label": STATE_LABELS.get(norm_state, norm_state or "—"),
        "message": str(stats.get("message") or "").strip(),
        "error_code": str(stats.get("message") or "").strip(),
        "filename": filename,
        "progress": progress_pct,
        "layer": info.get("current_layer"),
        "total_layers": info.get("total_layer"),
        "nozzle": heater(extruder),
        "bed": heater(bed),
        "chamber": heater(chamber) if chamber else {"actual": None, "target": None},
        "active_slot": active_slot,
        "state_action": 0,
        "state_step": 0,
        "loading_slot": None,
        "station_busy": False,
        "station_stage": _station_stage_text(0, 0),
        "homed": str(toolhead.get("homed_axes") or ""),
        "can_start": bool(can_start),
        "busy": bool(busy),
        "lights_on": None,
        "valid_types": valid_types or list(DEFAULT_MATERIALS),
        "hidden_types": sorted(hidden_types),
        "palette": palette,
        "slots": slots,
        "slot_count": slot_count,
    }


# ---------------------------------------------------------------------------
# Общий выбор протокола и операции
# ---------------------------------------------------------------------------


def _fetch_snapshot(cache, cfg):
    """Возвращает (нормализованный статус, протокол, base_url)."""
    protocol = cfg.get("protocol") or "flashforge"
    if protocol == "flashforge":
        detail = _ff_detail(cfg)
        return _ff_normalize_status(detail, cfg), "flashforge", _ff_base(cfg)
    if protocol == "moonraker":
        status, base = _fetch_moonraker(cache, cfg)
        return status, "moonraker", base
    # auto
    has_creds = bool(cfg.get("serial_number") or cfg.get("check_code"))
    order = ["moonraker", "flashforge"] if not has_creds else ["flashforge", "moonraker"]
    errors = []
    for kind in order:
        try:
            if kind == "flashforge":
                detail = _ff_detail(cfg)
                return _ff_normalize_status(detail, cfg), "flashforge", _ff_base(cfg)
            status, base = _fetch_moonraker(cache, cfg)
            return status, "moonraker", base
        except Exception as exc:
            errors.append(f"{kind}: {exc}")
    raise ApiError("Нет связи ни с FlashForge API, ни с Moonraker. " + " | ".join(errors))


def _fresh_status(cache, cfg):
    status, protocol, _base = _fetch_snapshot(cache, cfg)
    if not status.get("online"):
        raise ApiError(status.get("error") or "Принтер недоступен")
    return status, protocol


# ---------------------------------------------------------------------------
# Проект OrcaSlicer: филаменты и автопривязка
# ---------------------------------------------------------------------------


def _preset_config(preset, *keys):
    for key in keys:
        try:
            value = preset.config_value(key)
        except Exception:
            value = None
        if value is not None:
            return value
    return None


# ===========================================================================
# УЛУЧШЕНИЕ 2: кэш пресетов проекта с TTL (time-to-live).
#
# Почему это нужно: _project_filaments() вызывается прямо из on_message(),
# а on_message работает в UI-потоке OrcaSlicer. Обращение к orca.host.preset_bundle()
# при большой библиотеке пресетов занимает заметное время — интерфейс «залипает».
# Мы запоминаем результат на 15 секунд и возвращаем КОПИЮ: пусть вызывающий
# код мутирует словарь сколько угодно — кэш не испортится.
# Инвалидация (принудительный сброс) вызывается при смене настроек и на
# lifecycle-событиях PresetsChanged / ProjectChanged.
# ===========================================================================
_FILAMENTS_CACHE = {"expires": 0.0, "doc": None}
FILAMENTS_CACHE_TTL = 15.0


def _invalidate_filaments_cache():
    """Сбросить кэш пресетов — вызвать после изменений проекта/пресетов."""
    _FILAMENTS_CACHE["expires"] = 0.0
    _FILAMENTS_CACHE["doc"] = None


def _project_filaments():
    """Филаменты текущего проекта (T0..Tn) из пресетов OrcaSlicer.

    Читает orca.host только при необходимости (раз в TTL), остальные вызовы
    отдают копию кэша. Это сохраняет отзывчивость вкладки IFS.
    """
    now = time.monotonic()
    cached = _FILAMENTS_CACHE.get("doc")
    if cached is not None and now < _FILAMENTS_CACHE.get("expires", 0.0):
        # copy/deepcopy не нужны: данные плоские (список словарей со строками/int),
        # поэтому достаточно скопировать список и каждый словарь.
        return {
            "filaments": [dict(item) for item in cached.get("filaments", [])],
            "error": cached.get("error", ""),
        }
    try:
        bundle = orca.host.preset_bundle()
    except Exception as exc:
        return {"filaments": [], "error": f"Нет доступа к пресетам проекта: {exc}"}
    presets = []
    try:
        presets = list(bundle.current_filament_presets())
    except Exception:
        presets = []
    if not presets:
        try:
            names = list(bundle.current_filament_preset_names())
        except Exception as exc:
            return {"filaments": [], "error": f"Не удалось получить филаменты проекта: {exc}"}
        for name in names:
            try:
                presets.append(bundle.filaments.find_preset(name))
            except Exception:
                presets.append(None)
    try:
        bundle.full_config_value("filament_type")
    except Exception:
        pass

    filaments = []
    for index, preset in enumerate(presets[:MAX_SLOTS]):
        name = ""
        material_raw = ""
        color_raw = ""
        if preset is not None:
            try:
                name = str(preset.name)
            except Exception:
                name = ""
            material_raw = _preset_config(preset, "filament_type", "filament_settings_id") or ""
            color_raw = _preset_config(preset, "filament_colour", "filament_color", "extruder_colour") or ""
        material = _canon_material(_first_part(material_raw))
        if not material:
            upper = name.upper()
            for candidate in sorted(set(AD5X_MATERIALS + DEFAULT_MATERIALS), key=len, reverse=True):
                if candidate in upper:
                    material = candidate
                    break
        if not material:
            # Последняя попытка: общий конфиг проекта.
            try:
                material = _canon_material(_first_part(bundle.full_config_value("filament_type")))
            except Exception:
                material = ""
        color = _norm_color(_first_part(color_raw))
        filaments.append({
            "tool": index,
            "name": name or f"Филамент {index + 1}",
            "material": material,
            "material_raw": str(material_raw),
            "color": color,
        })
    doc = {"filaments": filaments, "error": ""}
    # Сохраняем в кэш «эталонную» копию; вызывающим отдаём только копии.
    _FILAMENTS_CACHE["doc"] = {
        "filaments": [dict(item) for item in filaments],
        "error": "",
    }
    _FILAMENTS_CACHE["expires"] = time.monotonic() + FILAMENTS_CACHE_TTL
    return doc


def _auto_mapping(filaments, slot_list, slot_count):
    """Предложить привязку T -> слот по совпадению материала и близости цвета.

    УЛУЧШЕНИЕ 8: кандидатами сначала считаются только слоты с реально
    загруженным филаментом (present=True). Предлагать пустой слот бессмысленно —
    печать всё равно остановится с ошибкой. Но если принтер врёт про presence
    или все слоты пусты, мы откатываемся ко всем слотам: лучше предложить
    что-то и получить понятную ошибку, чем «нет доступных слотов» без объяснений.
    """
    by_id = {item.get("slot"): item for item in (slot_list or []) if isinstance(item, dict)}
    # Шаг 1: сначала пробуем только «живые» слоты.
    usable = {sid: slot for sid, slot in by_id.items() if slot.get("present")}
    if not usable:
        # Откат: если ни один слот не помечен как загруженный,.sourceforge
        # работаем со всеми известными слотами (совместимость с прошивками,
        # которые не передают hasFilament).
        usable = dict(by_id)
    result = []
    used = set()
    for fil in filaments or []:
        mat = _canon_material(fil.get("material"))
        col = _norm_color(fil.get("color"))
        best = None
        for sid in range(1, max(1, slot_count or 0) + 1):
            slot = usable.get(sid)
            if not slot or sid in used:
                continue
            smat = _canon_material(slot.get("material"))
            scol = _norm_color(slot.get("color"))
            score = 0
            if mat and smat and mat == smat:
                score += 100
            elif mat and smat and _material_family(mat) == _material_family(smat):
                score += 40
            elif smat and mat and mat != smat:
                score -= 30
            if col and scol and _rgb_tuple(col) and _rgb_tuple(scol):
                score -= _rgb_distance(_rgb_tuple(col), _rgb_tuple(scol)) ** 0.5
            if slot.get("ready"):
                score += 10
            if best is None or score > best[0]:
                best = (score, sid)
        if best is not None:
            result.append(best[1])
            used.add(best[1])
        else:
            result.append(None)
    return result


def _mapping_to_wire(cfg, filaments, slot_list, slot_count, mapping):
    """Проверить привязку и собрать materialMappings для протокола FlashForge."""
    by_id = {item.get("slot"): item for item in (slot_list or []) if isinstance(item, dict)}
    mapping = _clean_mapping(mapping)
    total_tools = max(len(filaments or []), len(mapping))
    if total_tools <= 0:
        total_tools = 1
    wire = []
    errors = []
    mapped_tools = set()
    for tool in range(min(total_tools, MAX_SLOTS)):
        slot_id = mapping[tool] if tool < len(mapping) else None
        if slot_id is None:
            continue
        fil = filaments[tool] if tool < len(filaments or []) else {}
        slot = by_id.get(slot_id)
        if not slot:
            errors.append(f"T{tool}: слот IFS {slot_id} не найден (станция сообщает {slot_count or 0} слотов)")
            continue
        if not slot.get("present"):
            errors.append(f"T{tool}: слот {slot_id} пуст — загрузите филамент в слот")
            continue
        slot_mat = _canon_material(slot.get("material"))
        fil_mat = _canon_material(fil.get("material"))
        if (
            not cfg.get("allow_mismatch")
            and slot_mat
            and fil_mat
            and _material_family(slot_mat) != _material_family(fil_mat)
        ):
            errors.append(f"T{tool}: в слоте {slot_id} материал {slot_mat}, а в проекте {fil_mat}")
            continue
        tool_color = _norm_color(fil.get("color")) or _norm_color(slot.get("color")) or "FFFFFF"
        slot_color = _norm_color(slot.get("color")) or tool_color
        material_name = slot_mat or fil_mat or "PLA"
        wire.append({
            "toolId": tool,
            "slotId": int(slot_id),
            "materialName": material_name,
            "toolMaterialColor": "#" + tool_color,
            "slotMaterialColor": "#" + slot_color,
        })
        mapped_tools.add(tool)
    if len(filaments or []) > 1:
        missing = [t for t in range(len(filaments)) if t not in mapped_tools]
        if missing:
            errors.append(
                "Не назначены слоты IFS для материалов проекта: "
                + ", ".join(f"T{t}" for t in missing)
            )
    return wire, errors


def _wire_tools(wire):
    if not wire:
        return ""
    count = max(item["toolId"] for item in wire) + 1
    tools = [""] * count
    for item in wire:
        tools[item["toolId"]] = str(item["slotId"])
    return ",".join(tools)


# ---------------------------------------------------------------------------
# Операции: слоты, задание, загрузка и печать
# ---------------------------------------------------------------------------


def _do_slot_config(cfg, status, slot, material, color):
    slot_count = int(status.get("slot_count") or 0)
    slot = _to_int(slot, 0)
    if slot < 1 or (slot_count and slot > slot_count) or slot > MAX_SLOTS:
        raise ApiError(f"Некорректный номер слота: {slot} (доступно 1..{slot_count or MAX_SLOTS})")
    material = _canon_material(material)
    if not material or not re.fullmatch(r"[A-Z0-9][A-Z0-9 +._-]{0,23}", material):
        raise ApiError("Укажите материал слота, например PLA, PETG, ABS, SILK")
    color6 = _norm_color(color, "")
    if not color6:
        raise ApiError("Некорректный цвет слота — нужен формат #RRGGBB")
    protocol = status.get("protocol")
    if protocol == "flashforge":
        snapped_hex, name = _snap_color(color6, None)
        ok, message = _ff_control(
            cfg,
            "msConfig_cmd",
            {"slot": slot, "mt": material, "rgb": snapped_hex},
        )
        if not ok:
            raise ApiError(f"Принтер отклонил настройку слота {slot}: {message}")
        suffix = f" ({name})" if name else ""
        return f"Слот {slot}: {material}, цвет {snapped_hex}{suffix} сохранён"
    # Moonraker / Z-Mod
    valid = [m for m in (status.get("valid_types") or []) if m]
    if valid and material not in valid:
        raise ApiError(f"Материал {material} не поддерживается Z-Mod. Доступно: {', '.join(valid)}")
    palette = status.get("palette") or None
    snapped_hex, name = _snap_color(color6, palette)
    style = status.get("style") or _detect_style(cfg, [], None)
    script = (
        f"CHANGE_ZCOLOR SLOT={slot} TYPE={material} HEX={snapped_hex.lstrip('#')}\n"
        "RESPOND TYPE=command MSG=action:prompt_end"
    )
    result = _mr_call(cfg, "POST", "/printer/gcode/script", {"script": script}, timeout=30.0)
    if result != "ok":
        raise ApiError(f"Z-Mod не подтвердил смену материала слота {slot}: {result}")
    suffix = f" ({name})" if name else ""
    mode = "AD5X" if style == "ad5x" else "Creator 5"
    return f"Слот {slot} ({mode}): {material}, цвет {snapped_hex}{suffix} применён"


def _do_slot_action(cfg, status, slot, action):
    slot_count = int(status.get("slot_count") or 0)
    slot = _to_int(slot, 0)
    if slot < 1 or (slot_count and slot > slot_count) or slot > MAX_SLOTS:
        raise ApiError(f"Некорректный номер слота: {slot}")
    action = str(action or "").strip().lower()
    code_map = {"load": 0, "unload": 1, "cancel": 2}
    labels = {"load": "Загрузка", "unload": "Выгрузка", "cancel": "Отмена"}
    if action not in code_map:
        raise ApiError(f"Неизвестное действие слота: {action}")
    if status.get("protocol") == "flashforge":
        ok, message = _ff_control(cfg, "ms_cmd", {"slot": slot, "action": code_map[action]})
        if not ok:
            raise ApiError(f"Принтер отклонил «{labels[action]}» слота {slot}: {message}")
        return f"Слот {slot}: {labels[action].lower()} запущена"
    # Moonraker
    if action == "cancel":
        raise ApiError("Отмена операции IFS поддерживается только стоковым API FlashForge")
    style = status.get("style") or "ad5x"
    if style == "c5pro":
        script = f"_T_IN_ZCOLOR SLOT={slot} NAPR=1 HIDE=1" if action == "load" else "_T_OUT"
    else:
        napr = 1 if action == "unload" else 0
        script = f"IN_ZCOLOR SLOT={slot} NAPR={napr}"
    result = _mr_call(cfg, "POST", "/printer/gcode/script", {"script": script}, timeout=180.0)
    if result != "ok":
        raise ApiError(f"Z-Mod не подтвердил «{labels[action]}» слота {slot}: {result}")
    return f"Слот {slot}: {labels[action].lower()} запущена"


def _do_job_control(cfg, status, action):
    action = str(action or "").strip().lower()
    if status.get("protocol") == "flashforge":
        if action in ("pause", "resume", "cancel"):
            api_action = {"pause": "pause", "resume": "continue", "cancel": "cancel"}[action]
            ok, message = _ff_control(cfg, "jobCtl_cmd", {"jobID": "", "action": api_action})
            if not ok:
                raise ApiError(f"Принтер отклонил действие «{action}»: {message}")
            return {"pause": "Печать поставлена на паузу", "resume": "Печать возобновлена", "cancel": "Печать отменена"}[action]
        if action == "clear_plate":
            ok, message = _ff_control(cfg, "stateCtrl_cmd", {"action": "setClearPlatform"})
            if not ok:
                raise ApiError(f"Принтер отклонил «Пластина очищена»: {message}")
            return "Принтер принял: пластина очищена"
        raise ApiError(f"Неизвестное действие: {action}")
    # Moonraker
    if action == "clear_plate":
        raise ApiError("Команда «Пластина очищена» есть только в стоковом API FlashForge")
    endpoint = {"pause": "pause", "resume": "resume", "cancel": "cancel"}.get(action)
    if not endpoint:
        raise ApiError(f"Неизвестное действие: {action}")
    result = _mr_call(cfg, "POST", f"/printer/print/{endpoint}", None, timeout=30.0)
    if isinstance(result, dict) and result.get("error"):
        raise ApiError(str(result.get("error")))
    return {"pause": "Печать поставлена на паузу", "resume": "Печать возобновлена", "cancel": "Печать отменена"}[action]


def _prepare_upload_file(file_path, storage_dir, plate=1):
    """Для .3mf извлечь G-code пластины во временный файл в папке плагина."""
    path = str(file_path or "").strip()
    if not path or not os.path.isfile(path):
        raise ApiError(f"Файл G-code не найден: {path or '(не указан)'}. Нарежьте модель заново.")
    if path.lower().endswith(".3mf"):
        try:
            with zipfile.ZipFile(path) as archive:
                names = archive.namelist()
                wanted = f"Metadata/plate_{plate}.gcode"
                if wanted not in names:
                    candidates = sorted(n for n in names if re.match(r"^Metadata/plate_\d+\.gcode$", n, re.I))
                    if not candidates:
                        raise ApiError("В 3MF-файле нет G-code пластины (файл не нарезан?)")
                    wanted = candidates[0]
                data = archive.read(wanted)
        except zipfile.BadZipFile as exc:
            raise ApiError(f"3MF-файл повреждён: {exc}") from exc
        directory = storage_dir or tempfile.gettempdir()
        temp_path = os.path.join(directory, f"ifs_upload_{uuid.uuid4().hex[:8]}.gcode")
        with open(temp_path, "wb") as handle:
            handle.write(data)
        return temp_path, True
    return path, False


def _ff_upload(cfg, upload_path, wire, print_now, opts):
    size = os.path.getsize(upload_path)
    if size <= 0:
        raise ApiError("Файл G-code пуст")
    if size > MAX_UPLOAD_BYTES:
        raise ApiError(f"Файл слишком большой для загрузки: {size // (1024 * 1024)} МБ")
    with open(upload_path, "rb") as handle:
        content = handle.read()
    mappings_b64 = base64.b64encode(
        json.dumps(wire, separators=(",", ":")).encode("utf-8")
    ).decode("ascii")
    headers = {
        "serialNumber": str(cfg.get("serial_number") or ""),
        "checkCode": str(cfg.get("check_code") or ""),
        "fileSize": str(size),
        "printNow": str(bool(print_now)).lower(),
        "levelingBeforePrint": str(bool(opts.get("leveling"))).lower(),
        "flowCalibration": str(bool(opts.get("flow_cali"))).lower(),
        "firstLayerInspection": str(bool(opts.get("first_layer_inspection"))).lower(),
        "timeLapseVideo": str(bool(opts.get("time_lapse_video"))).lower(),
        "useMatlStation": str(bool(wire)).lower(),
        "gcodeToolCnt": str(len(wire)),
        "materialMappings": mappings_b64,
    }
    body, content_type, safe_name = _multipart_body(
        "gcodeFile", os.path.basename(upload_path), content, "application/octet-stream"
    )
    headers["Content-Type"] = content_type
    data = _http_json(
        _ff_base(cfg) + "/uploadGcode",
        method="POST",
        body=body,
        headers=headers,
        # УЛУЧШЕНИЕ 9: используем таймаут из настроек, а не жёсткую константу.
        # Большой .gcode по Wi-Fi AD5X может передаваться 10+ минут —
        # пользователь сам решает, сколько ждать (30..3600 сек).
        timeout=_clamp(cfg.get("upload_timeout"), 30, 3600, FF_UPLOAD_TIMEOUT),
    )
    if isinstance(data, dict) and data.get("code") == 0:
        return safe_name
    if isinstance(data, dict):
        raise ApiError(f"Принтер отклонил загрузку (код {data.get('code')}): {data.get('message') or ''}")
    raise ApiError(f"Принтер вернул неожиданный ответ на загрузку: {str(data)[:200]}")


def _ff_print_local(cfg, remote_name, wire, opts):
    payload = {
        "fileName": remote_name,
        "levelingBeforePrint": bool(opts.get("leveling")),
        "firstLayerInspection": bool(opts.get("first_layer_inspection")),
        "flowCalibration": bool(opts.get("flow_cali")),
        "timeLapseVideo": bool(opts.get("time_lapse_video")),
        "useMatlStation": bool(wire),
        "gcodeToolCnt": len(wire),
        "materialMappings": wire,
    }
    data = _ff_post(cfg, "/printGcode", payload, timeout=15.0)
    if isinstance(data, dict) and data.get("code") == 0:
        return str(data.get("message") or "")
    if isinstance(data, dict):
        raise ApiError(f"Принтер отклонил запуск печати (код {data.get('code')}): {data.get('message') or ''}")
    raise ApiError(f"Принтер вернул неожиданный ответ на запуск печати: {str(data)[:200]}")


def _mr_upload(cfg, upload_path):
    size = os.path.getsize(upload_path)
    if size <= 0:
        raise ApiError("Файл G-code пуст")
    if size > MAX_UPLOAD_BYTES:
        raise ApiError(f"Файл слишком большой для загрузки: {size // (1024 * 1024)} МБ")
    with open(upload_path, "rb") as handle:
        content = handle.read()
    boundary = "----OrcaIFS" + uuid.uuid4().hex
    safe_name = os.path.basename(upload_path)
    parts = [
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"root\"\r\n\r\ngcodes\r\n".encode("utf-8"),
        (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="file"; filename="{safe_name}"\r\n'
            "Content-Type: application/octet-stream\r\n\r\n"
        ).encode("utf-8"),
        content,
        f"\r\n--{boundary}--\r\n".encode("utf-8"),
    ]
    body = b"".join(parts)
    base = _base_url_from_config(cfg)
    data = _http_json(
        base.rstrip("/") + "/server/files/upload",
        method="POST",
        body=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        # УЛУЧШЕНИЕ 9: тот же настраиваемый таймаут для Moonraker.
        timeout=_clamp(cfg.get("upload_timeout"), 30, 3600, FF_UPLOAD_TIMEOUT),
    )
    if isinstance(data, dict) and "error" in data:
        error = data["error"]
        raise ApiError("Moonraker отклонил загрузку: " + str(error.get("message") if isinstance(error, dict) else error))
    result = data.get("result") if isinstance(data, dict) and "result" in data else data
    item = result.get("item") if isinstance(result, dict) else None
    path = item.get("path") if isinstance(item, dict) else ""
    return str(path or safe_name)


def _do_print(cfg, status, project, message, storage_dir):
    protocol = status.get("protocol")
    mode = str(message.get("mode") or "upload_print").strip().lower()
    mapping = _clean_mapping(message.get("mapping") if "mapping" in message else cfg.get("mapping"))
    cfg["mapping"] = mapping
    opts = {
        "leveling": bool(message.get("leveling", cfg.get("leveling", True))),
        "flow_cali": bool(message.get("flow_cali", cfg.get("flow_cali", False))),
        "time_lapse_video": bool(message.get("time_lapse_video", cfg.get("time_lapse_video", False))),
        "first_layer_inspection": bool(
            message.get("first_layer_inspection", cfg.get("first_layer_inspection", False))
        ),
    }
    filaments = (project or {}).get("filaments") or []
    slot_count = int(status.get("slot_count") or 0)
    has_mapping = any(item is not None for item in mapping)
    if has_mapping and (not status.get("has_station") or slot_count <= 0):
        raise ApiError("Принтер не сообщает материальную станцию IFS — привязка к слотам недоступна")
    if protocol == "flashforge" and len(filaments) > 4:
        raise ApiError(
            "Стоковый FlashForge API поддерживает не более 4 инструментов (T0–T3), "
            f"а в проекте {len(filaments)}. Уменьшите число филаментов проекта."
        )
    wire, errors = _mapping_to_wire(cfg, filaments, status.get("slots") or [], slot_count, mapping)
    if protocol == "flashforge":
        for item in wire:
            if item["toolId"] > 3 or item["slotId"] > 4:
                errors.append(
                    f"T{item['toolId']}: слот {item['slotId']} вне диапазона стокового API (T0–T3, слоты 1–4)"
                )
    if errors:
        raise ApiError("; ".join(errors))
    if not has_mapping and len(filaments) > 1:
        raise ApiError("Для мультифиламентной печати назначьте слоты IFS для всех материалов проекта")

    if mode == "local_print":
        remote = str(message.get("remote_file") or STATE.get("last_remote_file") or "").strip()
        if not remote:
            raise ApiError("Укажите имя файла на принтере или сначала загрузите G-code")
        if protocol == "flashforge":
            _ff_print_local(cfg, remote, wire, opts)
            return f"Печать запущена из файла на принтере: {remote}"
        body = {"filename": remote}
        tools = _wire_tools(wire)
        if tools:
            body["tools"] = tools
        try:
            _mr_call(cfg, "POST", "/printer/gcode/script", {
                "script": f"SAVE_VARIABLE VARIABLE=print_leveling VALUE={int(opts['leveling'])}"
            }, timeout=20.0)
        except Exception:
            pass
        _mr_call(cfg, "POST", "/printer/print/start", body, timeout=180.0)
        return f"Печать запущена: {remote}"

    if mode not in ("upload_print", "upload_only"):
        raise ApiError(f"Неизвестный режим печати: {mode}")
    file_path = str(message.get("file_path") or STATE.get("last_gcode") or cfg.get("last_file") or "").strip()
    if not file_path:
        raise ApiError("Сначала нарежьте модель в OrcaSlicer (экспорт G-code), затем повторите")
    plate = _to_int(message.get("plate"), 1) or 1
    # УЛУЧШЕНИЕ 1: _prepare_upload_file при конвертации .3mf создаёт ВРЕМЕННЫЙ
    # G-code в папке плагина и возвращает temporary=True. Такой файл нужно
    # обязательно удалить после загрузки — иначе каждый запуск печати из .3mf
    # оставлял бы копию в storage и со временем забивал диск.
    upload_path, temporary = _prepare_upload_file(file_path, storage_dir, plate)
    print_now = mode == "upload_print"
    try:
        if protocol == "flashforge":
            remote = _ff_upload(cfg, upload_path, wire, print_now, opts)
            with STATE_LOCK:
                STATE["last_remote_file"] = remote
            if print_now:
                return f"G-code загружен, печать запущена: {remote}"
            return f"G-code загружен на принтер: {remote}"
        remote = _mr_upload(cfg, upload_path)
        with STATE_LOCK:
            STATE["last_remote_file"] = remote
        if not print_now:
            return f"G-code загружен в Moonraker: {remote}"
        try:
            _mr_call(cfg, "POST", "/printer/gcode/script", {
                "script": f"SAVE_VARIABLE VARIABLE=print_leveling VALUE={int(opts['leveling'])}"
            }, timeout=20.0)
        except Exception:
            pass
        body = {"filename": remote}
        tools = _wire_tools(wire)
        if tools:
            body["tools"] = tools
        _mr_call(cfg, "POST", "/printer/print/start", body, timeout=180.0)
        return f"Печать запущена: {remote}"
    finally:
        # Почему finally, а не просто строка после try?
        # finally выполняется ВСЕГДА: при успешной загрузке, при ApiError,
        # при таймауте и даже если пользователь прервал операцию. Если бы мы
        # поставили os.remove после try, при исключении строчка не выполнилась
        # бы и файл остался бы «висеть» на диске. Если исходный файл был
        # обычным .gcode (temporary=False), мы его НЕ трогаем — это файл
        # пользователя, а не наш мусор.
        if temporary:
            try:
                os.remove(upload_path)
            except OSError:
                # Файл мог уже исчезнуть — это не ошибка, удаление идемпотентно.
                pass


# ---------------------------------------------------------------------------
# Данные для вкладки IFS
# ---------------------------------------------------------------------------


def _effective_mapping(cfg, filaments, slots, slot_count):
    """(действующая привязка, авто-привязка, ручная ли).

    Ручная привязка хранится в конфиге как список слот|None; для позиций,
    которых в ручном списке нет, используется авто-подбор.
    """
    auto = _auto_mapping(filaments, slots, slot_count)
    manual = _clean_mapping(cfg.get("mapping"))
    total = max(len(filaments or []), len(manual), 1)
    effective = []
    for index in range(total):
        if index < len(manual):
            value = manual[index]
        elif index < len(auto):
            value = auto[index]
        else:
            value = None
        if value is not None and slot_count and value > slot_count:
            value = None
        effective.append(value)
    return effective, auto, bool(manual)


def _page_payload(cfg, status, filaments_doc, error=""):
    filaments_doc = filaments_doc or {}
    filaments = list(filaments_doc.get("filaments") or [])
    slots = status.get("slots") or []
    slot_count = int(status.get("slot_count") or 0)
    mapping, auto, manual = _effective_mapping(cfg, filaments, slots, slot_count)
    with STATE_LOCK:
        last_gcode = STATE.get("last_gcode", "")
        last_remote = STATE.get("last_remote_file", "")
    return {
        "type": "state",
        "time": time.strftime("%H:%M:%S"),
        "config": {
            "protocol": cfg.get("protocol", "flashforge"),
            "printer_ip": cfg.get("printer_ip", DEFAULT_PRINTER_IP),
            "flashforge_port": cfg.get("flashforge_port", DEFAULT_FLASHFORGE_PORT),
            "serial_number": cfg.get("serial_number", ""),
            "check_code": cfg.get("check_code", ""),
            "moonraker": cfg.get("moonraker", DEFAULT_MOONRAKER),
            "poll_seconds": cfg.get("poll_seconds", 5),
            # УЛУЧШЕНИЯ 4 и 9: огдаём новые таймауты в UI, чтобы поля были
            # заполнены сохранёнными значениями, а не дефолтными.
            "control_timeout": cfg.get("control_timeout", DEFAULT_CONFIG["control_timeout"]),
            "upload_timeout": cfg.get("upload_timeout", DEFAULT_CONFIG["upload_timeout"]),
            "model_mode": cfg.get("model_mode", "auto"),
            "allow_mismatch": bool(cfg.get("allow_mismatch", False)),
            "leveling": bool(cfg.get("leveling", True)),
            "flow_cali": bool(cfg.get("flow_cali", False)),
            "time_lapse_video": bool(cfg.get("time_lapse_video", False)),
            "first_layer_inspection": bool(cfg.get("first_layer_inspection", False)),
        },
        "status": status,
        "filaments": filaments,
        "filaments_error": str(filaments_doc.get("error") or ""),
        "mapping": mapping,
        "auto_mapping": auto,
        "mapping_manual": manual,
        "materials": list(AD5X_MATERIALS),
        "palette": [{"name": name, "hex": value} for name, value in AD5X_PALETTE],
        "last_gcode": last_gcode or str(cfg.get("last_file") or ""),
        "last_remote": last_remote,
        "error": error,
    }


def _error_text(exc):
    text = str(exc).strip()
    return text or type(exc).__name__


# ---------------------------------------------------------------------------
# HTML-страница вкладки (OrcaSlicer Pages capability)
# ---------------------------------------------------------------------------

PAGE = r"""
<style>
  * { box-sizing: border-box; }
  body { padding: 12px 16px 80px; margin: 0; }
  h2 { margin: 0; font-size: 18px; }
  h3 { margin: 0 0 8px; font-size: 14px; }
  .row { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; }
  .spacer { flex: 1; }
  .muted { color: var(--orca-muted); font-size: 12px; }
  .panel { border: 1px solid var(--orca-border); border-radius: 10px; padding: 10px 12px; margin-bottom: 12px; }
  .chips { display: flex; gap: 6px; flex-wrap: wrap; margin-top: 4px; }
  .chip { border: 1px solid var(--orca-border); border-radius: 999px; padding: 2px 10px; font-size: 12px; }
  .chip.ok { border-color: #2e9e5b; color: #2e9e5b; }
  .chip.warn { border-color: #d99a00; color: #d99a00; }
  .chip.err { border-color: #d64545; color: #d64545; }
  .chip.on { border-color: var(--orca-accent); color: var(--orca-accent); font-weight: 600; }
  .errbox { border: 1px solid #d64545; border-radius: 8px; padding: 8px 10px; color: #d64545; margin-top: 8px; font-size: 13px; white-space: pre-wrap; }
  .progress { height: 8px; border-radius: 4px; background: var(--orca-border); overflow: hidden; margin: 6px 0; }
  .progress > div { height: 100%; background: var(--orca-accent); width: 0; }
  .slots { display: grid; grid-template-columns: repeat(auto-fit, minmax(250px, 1fr)); gap: 10px; }
  .slot { border: 1px solid var(--orca-border); border-radius: 10px; padding: 10px; display: flex; flex-direction: column; gap: 6px; }
  .slot.active { border-color: var(--orca-accent); box-shadow: 0 0 0 1px var(--orca-accent) inset; }
  .swatch { display: inline-block; width: 16px; height: 16px; border-radius: 4px; border: 1px solid var(--orca-border); vertical-align: middle; flex: 0 0 auto; }
  .swatch.big { width: 28px; height: 28px; border-radius: 6px; }
  button { padding: 5px 10px; cursor: pointer; }
  button:disabled { opacity: .45; cursor: default; }
  button.primary { background: var(--orca-accent); color: var(--orca-accent-fg); border: 1px solid var(--orca-accent); border-radius: 4px; }
  input, select { padding: 4px 6px; }
  input[type=text], input[type=password], input[type=number] { min-width: 0; }
  label.inline { display: inline-flex; align-items: center; gap: 5px; font-size: 13px; }
  .field { display: flex; flex-direction: column; gap: 3px; }
  .field > span { font-size: 12px; color: var(--orca-muted); }
  .form-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(190px, 1fr)); gap: 8px 12px; }
  details > summary { cursor: pointer; font-weight: 600; }
  table.map { width: 100%; border-collapse: collapse; }
  table.map td, table.map th { padding: 4px 6px; border-bottom: 1px solid var(--orca-border); text-align: left; font-size: 13px; vertical-align: middle; }
  .filename { font-weight: 600; word-break: break-all; }
  .busy { color: var(--orca-accent); font-size: 12px; }
  #toasts { position: fixed; right: 14px; bottom: 14px; z-index: 9999; display: flex; flex-direction: column; gap: 8px; max-width: 440px; }
  .toast { border: 1px solid var(--orca-border); border-radius: 8px; padding: 8px 12px; background: var(--orca-bg); box-shadow: 0 2px 10px rgba(0,0,0,.25); font-size: 13px; white-space: pre-wrap; }
  .toast.ok { border-color: #2e9e5b; }
  .toast.err { border-color: #d64545; }
  .toast.info { border-color: var(--orca-accent); }
</style>

<div class="row" style="margin-bottom:10px">
  <div>
    <h2>FlashForge IFS Studio</h2>
    <div class="muted" id="connLine">Подключение…</div>
  </div>
  <div class="spacer"></div>
  <span class="busy" id="busy"></span>
  <button data-act="refresh">Обновить</button>
</div>

<div class="panel" id="statusPanel"><span class="muted">Загрузка статуса…</span></div>

<details class="panel" id="settingsBox">
  <summary>Подключение и настройки</summary>
  <div class="muted" style="margin:6px 0 8px">
    Стоковый FlashForge: включите на принтере LAN Only Mode; Serial Number — в «О принтере», Check Code — на экране принтера (Настройки → LAN / Wi-Fi). Moonraker: адрес веб-интерфейса Z-Mod.
  </div>
  <div class="form-grid">
    <label class="field"><span>Протокол</span>
      <select id="stProtocol">
        <option value="flashforge">FlashForge LAN API (сток, порт 8898)</option>
        <option value="moonraker">Moonraker / Z-Mod (порт 7125)</option>
        <option value="auto">Авто (сначала FlashForge, потом Moonraker)</option>
      </select>
    </label>
    <label class="field"><span>IP принтера</span><input id="stIp" type="text" placeholder="192.168.1.183">
      <!-- УЛУЧШЕНИЕ 5: OrcaSlicer запрашивает сетевые разрешения до загрузки
           конфига, поэтому при смене IP новый адрес не будет «в белом списке».
           Честно предупреждаем: после смены IP подтвердите диалог разрешений
           при первом обращении и нажмите «Обновить». -->
      <span class="muted">После смены IP подтвердите диалог разрешений OrcaSlicer, затем нажмите «Обновить».</span>
    </label>
    <label class="field"><span>Порт FlashForge</span><input id="stPort" type="number" min="1" max="65535"></label>
    <label class="field"><span>Серийный номер</span><input id="stSerial" type="text" autocomplete="off"></label>
    <label class="field"><span>Check Code</span><input id="stCheck" type="password" autocomplete="off"></label>
    <label class="field"><span>Moonraker URL</span><input id="stMoonraker" type="text" placeholder="http://192.168.1.183:7125"></label>
    <label class="field"><span>Опрос, сек</span><input id="stPoll" type="number" min="2" max="120"></label>
    <!-- УЛУЧШЕНИЕ 4: таймаут команд IFS. Load/Unload — механическая операция,
         поэтому 8 секунд недостаточно. Поле позволяет увеличить ожидание. -->
    <label class="field"><span>Таймаут команд, сек (5–300)</span><input id="stControlTimeout" type="number" min="5" max="300"></label>
    <!-- УЛУЧШЕНИЕ 9: таймаут загрузки G-code. Большие файлы по Wi-Fi идут медленно. -->
    <label class="field"><span>Таймаут загрузки, сек (30–3600)</span><input id="stUploadTimeout" type="number" min="30" max="3600"></label>
    <label class="field"><span>Режим модели (Z-Mod)</span>
      <select id="stModel">
        <option value="auto">Авто</option>
        <option value="ad5x">AD5X (4 слота)</option>
        <option value="c5pro">Creator 5 Pro</option>
      </select>
    </label>
  </div>
  <div class="row" style="margin-top:8px">
    <label class="inline"><input id="stAllowMismatch" type="checkbox"> Разрешить печать при несовпадении материала слота и проекта</label>
    <div class="spacer"></div>
    <button class="primary" data-act="save_settings">Сохранить настройки</button>
  </div>
</details>

<div class="panel">
  <h3>Материальная станция IFS</h3>
  <div class="slots" id="slotsBox"><span class="muted">Нет данных о слотах</span></div>
  <div class="muted" id="slotsHint" style="margin-top:6px"></div>
</div>

<div class="panel">
  <h3>Филаменты проекта → слоты IFS</h3>
  <div id="mappingBox"><span class="muted">Нет данных о филаментах проекта</span></div>
  <div class="row" style="margin-top:8px">
    <button data-act="auto_map">Авто-подбор</button>
    <button data-act="save_map">Сохранить привязку</button>
    <span class="muted" id="mappingHint"></span>
  </div>
</div>

<div class="panel">
  <h3>Печать и загрузка G-code</h3>
  <div class="row" style="margin-bottom:8px">
    <input id="filePath" type="text" style="flex:1; min-width:240px" placeholder="Путь к .gcode или .3mf (нарезка OrcaSlicer)">
    <button data-act="use_last_file">Последний экспорт</button>
  </div>
  <div class="muted" id="lastGcodeHint" style="margin-bottom:8px"></div>
  <div class="row" style="margin-bottom:8px">
    <label class="inline">Пластина <input id="plateNo" type="number" min="1" max="16" value="1" style="width:60px"></label>
    <label class="inline">Файл на принтере <input id="remoteFile" type="text" style="min-width:220px" placeholder="имя для печати с принтера"></label>
  </div>
  <div class="row" style="margin-bottom:8px">
    <label class="inline"><input id="optLeveling" type="checkbox"> Калибровка стола</label>
    <label class="inline"><input id="optFlow" type="checkbox"> Калибровка потока</label>
    <label class="inline"><input id="optLapse" type="checkbox"> Таймлапс-видео</label>
    <label class="inline"><input id="optLayer" type="checkbox"> Контроль первого слоя</label>
  </div>
  <div class="row">
    <button class="primary" data-print="upload_print">Загрузить и печатать</button>
    <button data-print="upload_only">Только загрузить</button>
    <button data-print="local_print">Печать файла с принтера</button>
    <div class="spacer"></div>
    <button data-job="pause">Пауза</button>
    <button data-job="resume">Продолжить</button>
    <button data-job="cancel">Отменить печать</button>
    <button data-job="clear_plate">Пластина очищена</button>
  </div>
</div>

<div id="toasts"></div>
<script>
  const $ = id => document.getElementById(id);
  let last = null;
  let settingsTouched = false;
  let settingsInit = false;
  let printOptsInit = false;
  let fileTouched = false;
  let remoteTouched = false;
  let mappingDirty = false;

  function esc(v) {
    return String(v == null ? '' : v).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  }
  function hex(c) {
    c = String(c || '');
    return /^#?[0-9A-Fa-f]{6}$/.test(c) ? (c[0] === '#' ? c : '#' + c) : '';
  }
  function sw(c, big) {
    const h = hex(c) || '#888888';
    return '<span class="swatch' + (big ? ' big' : '') + '" style="background:' + h + '"></span>';
  }
  function toast(text, kind) {
    const box = document.createElement('div');
    box.className = 'toast ' + (kind || 'info');
    box.textContent = String(text || '');
    $('toasts').appendChild(box);
    setTimeout(() => { try { box.remove(); } catch (e) {} }, kind === 'err' ? 12000 : 6000);
  }
  function busy(text) { $('busy').textContent = text || ''; }
  function send(obj) { orca.postMessage(obj); }

  function fillSettings(cfg, first) {
    $('stProtocol').value = cfg.protocol || 'flashforge';
    $('stIp').value = cfg.printer_ip || '';
    $('stPort').value = cfg.flashforge_port || 8898;
    $('stSerial').value = cfg.serial_number || '';
    $('stCheck').value = cfg.check_code || '';
    $('stMoonraker').value = cfg.moonraker || '';
    $('stPoll').value = cfg.poll_seconds || 5;
    // УЛУЧШЕНИЯ 4 и 9: подставляем сохранённые таймауты в новые поля.
    $('stControlTimeout').value = cfg.control_timeout || 30;
    $('stUploadTimeout').value = cfg.upload_timeout || 900;
    $('stModel').value = cfg.model_mode || 'auto';
    $('stAllowMismatch').checked = !!cfg.allow_mismatch;
    if (first && (cfg.protocol === 'flashforge' || cfg.protocol === 'auto') && !cfg.serial_number) {
      $('settingsBox').open = true;
    }
  }

  function fmtTemp(t) {
    if (!t || t.actual == null) return '—';
    return String(t.actual) + '°' + (t.target == null ? '' : ' → ' + t.target + '°');
  }
  function stateClass(state) {
    if (state === 'printing' || state === 'heating') return 'on';
    if (state === 'paused' || state === 'busy') return 'warn';
    if (state === 'error' || state === 'offline') return 'err';
    if (state === 'complete' || state === 'standby' || state === 'cancelled') return 'ok';
    return '';
  }

  function renderStatus(data) {
    const st = data.status || {};
    const cfg = data.config || {};
    const proto = st.protocol === 'moonraker' ? 'Moonraker/Z-Mod' : (st.protocol === 'flashforge' ? 'FlashForge LAN' : (cfg.protocol || '—'));
    $('connLine').textContent = (st.online ? 'Онлайн' : 'Нет связи') + ' · ' + proto + ' · ' + (st.base_url || cfg.printer_ip || '') + ' · обновлено ' + (data.time || '—');
    let html = '<div class="chips">';
    html += '<span class="chip ' + (st.online ? 'ok' : 'err') + '">' + (st.online ? 'онлайн' : 'нет связи') + '</span>';
    html += '<span class="chip ' + stateClass(st.state) + '">' + esc(st.state_label || st.state || '—') + '</span>';
    if (st.model) html += '<span class="chip">' + esc(st.model) + (st.firmware ? ' · ' + esc(st.firmware) : '') + '</span>';
    if (st.protocol === 'flashforge') html += '<span class="chip">LAN API 8898</span>';
    else if (st.protocol === 'moonraker') html += '<span class="chip">Moonraker</span>' + (st.zmod ? '<span class="chip ok">Z-Mod</span>' : '');
    if (st.has_station) html += '<span class="chip ok">IFS: ' + esc(st.slot_count) + ' слот(ов)</span>';
    if (st.error_code) html += '<span class="chip err">код: ' + esc(st.error_code) + '</span>';
    html += '</div>';
    if (st.filename) {
      html += '<div style="margin-top:8px" class="filename">' + esc(st.filename) + '</div>';
      html += '<div class="progress"><div style="width:' + Math.max(0, Math.min(100, Number(st.progress) || 0)) + '%"></div></div>';
      let line = 'Прогресс: ' + (Number(st.progress) || 0) + '%';
      if (st.layer != null) line += ' · слой ' + esc(st.layer) + (st.total_layers != null ? ' / ' + esc(st.total_layers) : '');
      html += '<div class="muted">' + line + '</div>';
    }
    html += '<div class="row" style="margin-top:8px">';
    html += '<span class="muted">Сопло: <b>' + esc(fmtTemp(st.nozzle)) + '</b></span>';
    html += '<span class="muted">Стол: <b>' + esc(fmtTemp(st.bed)) + '</b></span>';
    html += '<span class="muted">Камера: <b>' + esc(fmtTemp(st.chamber)) + '</b></span>';
    if (st.active_slot) html += '<span class="muted">Активный слот: <b>' + esc(st.active_slot) + '</b></span>';
    if (st.protocol === 'flashforge') {
      html += '<span class="muted">Свет: <b>' + (st.lights_on ? 'вкл' : 'выкл') + '</b></span>';
      html += '<button data-light="1">Свет вкл</button><button data-light="0">Свет выкл</button>';
    }
    html += '</div>';
    if (st.station_busy) {
      // УЛУЧШЕНИЕ 7: показываем человекочитаемую стадию, prepared в Python;
      // сырые коды остаются внутри строки в квадратных скобках — на случай,
      // если наша эвристика не совпадёт с реальной прошивкой.
      html += '<div class="muted" style="margin-top:6px">Операция станции: ' + esc(st.station_stage || ('stateAction=' + st.state_action + ', stateStep=' + st.state_step)) + (st.loading_slot || st.active_slot ? ' · слот ' + esc(st.loading_slot || st.active_slot) : '') + '</div>';
    }
    if (!st.online && st.error) {
      html += '<div class="errbox">' + esc(st.error) + '</div>';
    } else if (st.message) {
      html += '<div class="muted" style="margin-top:6px">' + esc(st.message) + '</div>';
    }
    $('statusPanel').innerHTML = html;
  }

  function optionList(values, selected) {
    let out = '';
    const sel = String(selected || '').toUpperCase();
    values.forEach(v => {
      const label = typeof v === 'string' ? v : v.label;
      const value = typeof v === 'string' ? v : v.value;
      out += '<option value="' + esc(value) + '"' + (String(value).toUpperCase() === sel ? ' selected' : '') + '>' + esc(label) + '</option>';
    });
    return out;
  }

  function renderSlots(data) {
    const st = data.status || {};
    const slots = st.slots || [];
    const materials = (st.valid_types && st.valid_types.length ? st.valid_types : (data.materials || [])).slice();
    const palette = (data.palette || []).map(p => ({value: p.hex, label: p.hex + ' — ' + p.name}));
    const box = $('slotsBox');
    if (!slots.length) {
      box.innerHTML = '<span class="muted">Принтер не сообщил слоты IFS. Проверьте подключение и настройки (для AD5X нужны Serial Number и Check Code).</span>';
      $('slotsHint').textContent = '';
      return;
    }
    let html = '';
    slots.forEach(s => {
      const matList = materials.slice();
      if (s.material && !matList.some(m => m.toUpperCase() === s.material.toUpperCase())) matList.push(s.material);
      const colList = palette.slice();
      if (s.color && !colList.some(p => p.value.toUpperCase() === String(s.color).toUpperCase())) colList.push({value: s.color, label: s.color});
      html += '<div class="slot' + (s.active ? ' active' : '') + '">';
      html += '<div class="row"><b>Слот ' + esc(s.slot) + '</b>' + (s.active ? '<span class="chip on">активен</span>' : '') + (s.loading ? '<span class="chip warn">операция</span>' : '') + '<span class="spacer"></span><span class="muted">' + (s.present ? (s.ready ? 'готов' : 'есть филамент') : 'пусто') + '</span></div>';
      html += '<div class="row">' + sw(s.color, true) + '<div><b>' + esc(s.material || '—') + '</b><div class="muted">' + esc(s.color || '—') + (s.color_name ? ' · ' + esc(s.color_name) : '') + '</div></div></div>';
      html += '<div class="row">';
      html += '<button data-slot-act="load" data-slot="' + esc(s.slot) + '"' + (s.present ? '' : ' disabled') + '>Загрузить</button>';
      html += '<button data-slot-act="unload" data-slot="' + esc(s.slot) + '"' + (s.present ? '' : ' disabled') + '>Выгрузить</button>';
      html += '<button data-slot-act="cancel" data-slot="' + esc(s.slot) + '">Отмена</button>';
      html += '</div>';
      html += '<div class="row"><select id="slotMat' + esc(s.slot) + '" style="flex:1">' + optionList(matList, s.material || 'PLA') + '</select>';
      html += '<select id="slotCol' + esc(s.slot) + '" style="flex:1">' + optionList(colList, s.color || '#FFFFFF') + '</select></div>';
      html += '<button data-slot-save="' + esc(s.slot) + '">Сохранить слот</button>';
      html += '</div>';
    });
    box.innerHTML = html;
    $('slotsHint').textContent = 'Стоковый AD5X: Load/Unload/Cancel выполняются как ms_cmd, смена материала/цвета — msConfig_cmd. После команды статус обновляется опросом.';
  }

  function renderMapping(data) {
    if (mappingDirty) return;
    const fils = data.filaments || [];
    const st = data.status || {};
    const slots = st.slots || [];
    const box = $('mappingBox');
    if (data.filaments_error) {
      box.innerHTML = '<div class="errbox">' + esc(data.filaments_error) + '</div>';
      return;
    }
    if (!fils.length) {
      box.innerHTML = '<span class="muted">В текущем проекте OrcaSlicer не найдено филаментов. Добавьте филаменты в проекте или нажмите «Обновить».</span>';
      $('mappingHint').textContent = '';
      return;
    }
    const slotCount = Math.max(Number(st.slot_count) || 0, slots.length, 1);
    const mapping = data.mapping || [];
    let html = '<table class="map"><thead><tr><th>Инструмент</th><th>Материал проекта</th><th>Цвет</th><th>Слот IFS</th></tr></thead><tbody>';
    fils.forEach((f, i) => {
      const sel = mapping[i];
      let opts = '<option value="">— не назначен —</option>';
      for (let n = 1; n <= slotCount; n++) {
        const sl = slots.find(x => Number(x.slot) === n);
        let label = 'Слот ' + n;
        if (sl) label += ' · ' + (sl.material || '?') + (sl.ready ? ' · готов' : (sl.present ? ' · есть' : ' · пусто'));
        opts += '<option value="' + n + '"' + (Number(sel) === n ? ' selected' : '') + '>' + esc(label) + '</option>';
      }
      html += '<tr><td><b>T' + esc(f.tool) + '</b></td><td>' + esc(f.material || '—') + '<div class="muted">' + esc(f.name || '') + '</div></td><td>' + sw(f.color) + ' ' + esc(f.color || '—') + '</td><td><select class="map-sel" data-tool="' + esc(f.tool) + '">' + opts + '</select></td></tr>';
    });
    html += '</tbody></table>';
    box.innerHTML = html;
    $('mappingHint').textContent = data.mapping_manual ? 'Привязка сохранена вручную.' : 'Показан авто-подбор; сохраните или измените вручную.';
    box.querySelectorAll('select.map-sel').forEach(s => {
      s.addEventListener('change', () => {
        mappingDirty = true;
        $('mappingHint').textContent = 'Привязка изменена — нажмите «Сохранить привязку» или «Загрузить и печатать».';
      });
    });
  }

  function applyState(data) {
    last = data;
    const cfg = data.config || {};
    const first = !settingsInit;
    if (first || !settingsTouched) fillSettings(cfg, first);
    settingsInit = true;
    if (!printOptsInit) {
      $('optLeveling').checked = !!cfg.leveling;
      $('optFlow').checked = !!cfg.flow_cali;
      $('optLapse').checked = !!cfg.time_lapse_video;
      $('optLayer').checked = !!cfg.first_layer_inspection;
      printOptsInit = true;
    }
    if (!fileTouched && data.last_gcode) $('filePath').value = data.last_gcode;
    if (!remoteTouched && data.last_remote) $('remoteFile').value = data.last_remote;
    $('lastGcodeHint').textContent = data.last_gcode ? ('Последний экспорт G-code: ' + data.last_gcode) : 'Экспортируйте G-code из OrcaSlicer — путь подставится автоматически.';
    busy('');
    renderStatus(data);
    renderSlots(data);
    renderMapping(data);
  }

  function collectMapping() {
    const sels = document.querySelectorAll('#mappingBox select.map-sel');
    if (!sels.length) return null;
    return Array.from(sels).map(s => s.value ? parseInt(s.value, 10) : null);
  }
  function collectPrintOpts() {
    return {
      leveling: $('optLeveling').checked,
      flow_cali: $('optFlow').checked,
      time_lapse_video: $('optLapse').checked,
      first_layer_inspection: $('optLayer').checked,
    };
  }
  function doPrint(mode) {
    const path = $('filePath').value.trim();
    if ((mode === 'upload_print' || mode === 'upload_only') && !path) {
      toast('Укажите путь к G-code или нарежьте модель в OrcaSlicer', 'err');
      return;
    }
    const msg = {
      type: 'print', mode: mode,
      file_path: path,
      remote_file: $('remoteFile').value.trim(),
      plate: parseInt($('plateNo').value, 10) || 1,
    };
    Object.assign(msg, collectPrintOpts());
    const mp = collectMapping();
    if (mp) msg.mapping = mp;
    mappingDirty = false;
    $('mappingHint').textContent = '';
    busy(mode === 'upload_only' ? 'Загрузка G-code…' : 'Подготовка печати…');
    send(msg);
  }

  document.addEventListener('click', ev => {
    const t = ev.target.closest('button');
    if (!t || t.disabled) return;
    if (t.dataset.slotAct) {
      const slot = parseInt(t.dataset.slot, 10);
      const action = t.dataset.slotAct;
      const label = action === 'load' ? 'Загрузка филамента…' : action === 'unload' ? 'Выгрузка филамента…' : 'Отмена операции…';
      busy(label);
      send({type: 'slot_action', slot: slot, action: action});
      return;
    }
    if (t.dataset.slotSave) {
      const slot = parseInt(t.dataset.slotSave, 10);
      busy('Сохранение слота ' + slot + '…');
      send({type: 'slot_config', slot: slot, material: $('slotMat' + slot).value, color: $('slotCol' + slot).value});
      return;
    }
    if (t.dataset.print) { doPrint(t.dataset.print); return; }
    if (t.dataset.job) {
      const labels = {pause: 'Пауза…', resume: 'Возобновление…', cancel: 'Отмена печати…', clear_plate: 'Очистка пластины…'};
      busy(labels[t.dataset.job] || 'Команда…');
      send({type: 'job_control', action: t.dataset.job});
      return;
    }
    if (t.dataset.light) {
      busy('Переключение света…');
      send({type: 'light', on: t.dataset.light === '1'});
      return;
    }
    const act = t.dataset.act;
    if (!act) return;
    if (act === 'refresh') {
      settingsTouched = false; mappingDirty = false; fileTouched = false; remoteTouched = false;
      busy('Обновление…');
      send({type: 'refresh'});
    } else if (act === 'save_settings') {
      settingsTouched = false;
      busy('Сохранение настроек…');
      send({type: 'save_settings', settings: {
        protocol: $('stProtocol').value,
        printer_ip: $('stIp').value.trim(),
        flashforge_port: parseInt($('stPort').value, 10) || 8898,
        serial_number: $('stSerial').value.trim(),
        check_code: $('stCheck').value.trim(),
        moonraker: $('stMoonraker').value.trim(),
        poll_seconds: parseInt($('stPoll').value, 10) || 5,
        control_timeout: parseInt($('stControlTimeout').value, 10) || 30,
        upload_timeout: parseInt($('stUploadTimeout').value, 10) || 900,
        model_mode: $('stModel').value,
        allow_mismatch: $('stAllowMismatch').checked,
      }});
    } else if (act === 'auto_map') {
      mappingDirty = false;
      busy('Авто-подбор слотов…');
      send({type: 'auto_mapping'});
    } else if (act === 'save_map') {
      const mp = collectMapping();
      if (!mp) { toast('Нет филаментов проекта для привязки', 'info'); return; }
      mappingDirty = false;
      busy('Сохранение привязки…');
      send({type: 'mapping', mapping: mp});
    } else if (act === 'use_last_file') {
      if (last && last.last_gcode) {
        $('filePath').value = last.last_gcode;
        fileTouched = false;
        toast('Подставлен последний экспорт G-code', 'info');
      } else {
        toast('Пока нет сохранённого экспорта — нарежьте модель в OrcaSlicer', 'info');
      }
    }
  });

  ['stProtocol','stIp','stPort','stSerial','stCheck','stMoonraker','stPoll','stControlTimeout','stUploadTimeout','stModel','stAllowMismatch'].forEach(id => {
    const el = $(id);
    if (!el) return;
    el.addEventListener('input', () => { settingsTouched = true; });
    el.addEventListener('change', () => { settingsTouched = true; });
  });
  $('filePath').addEventListener('input', () => { fileTouched = true; });
  $('remoteFile').addEventListener('input', () => { remoteTouched = true; });

  orca.onMessage(msg => {
    if (!msg || typeof msg !== 'object') return;
    if (msg.type === 'state') applyState(msg.data || {});
    else if (msg.type === 'toast') toast(msg.text, msg.kind);
    else if (msg.type === 'busy') busy(msg.text);
  });

  send({type: 'ready'});
</script>
"""


# ---------------------------------------------------------------------------
# Capability: вкладка IFS (Pages)
# ---------------------------------------------------------------------------


class FlashForgeIFSPage(orca.pages.PagesPluginCapabilityBase):
    def get_name(self):
        return "FlashForge IFS"

    def get_ui(self):
        return PAGE

    def get_default_config(self):
        data = dict(DEFAULT_CONFIG)
        data["mapping"] = []
        return data

    # --- состояние экземпляра ------------------------------------------------
    def _ensure(self):
        if getattr(self, "_ff_ready", False):
            return
        self._ff_ready = True
        self._ff_lock = threading.Lock()
        self._ff_cache = {}
        self._ff_filaments = {"filaments": [], "error": ""}
        self._ff_last_status = None
        self._ff_stop = threading.Event()
        self._ff_stop.set()
        self._ff_thread = None

    def on_unload(self):
        self._ensure()
        self._ff_stop.set()

    def on_lifecycle_event(self, event, ctx):
        """Инвалидировать кэш филаментов, когда OrcaSlicer меняет проект/пресеты.

        УЛУЧШЕНИЕ 2: capability получает lifecycle-события автоматически.
        we интересуем только те, в названии которых есть preset/filament/project —
        на остальные события отвечаем мгновенно, без лишней работы.
        """
        name = str(getattr(event, "name", event) or "").lower()
        if any(word in name for word in ("preset", "filament", "project", "slice")):
            _invalidate_filaments_cache()

    def on_message(self, data):
        self._ensure()
        if not isinstance(data, dict):
            return
        kind = str(data.get("type") or "")
        try:
            self._dispatch(kind, data)
        except Exception as exc:
            print(f"[flashforge_ifs] on_message({kind}): {exc}")
            self.post_message({"type": "toast", "text": f"Ошибка: {_error_text(exc)}", "kind": "err"})

    # --- диспетчер сообщений страницы ---------------------------------------
    def _dispatch(self, kind, data):
        if kind in ("ready", "refresh"):
            storage = _storage_dir(self)
            cfg = _load_cfg(self, storage)
            filaments = _project_filaments()
            with self._ff_lock:
                self._ff_filaments = filaments
            self._restart_poll(cfg)
            return

        if kind == "save_settings":
            self._on_save_settings(data)
            return

        if kind == "mapping":
            self._on_mapping(data)
            return

        if kind == "auto_mapping":
            self._on_auto_mapping()
            return

        if kind == "slot_config":
            storage = _storage_dir(self)
            cfg = _load_cfg(self, storage)
            slot = _to_int(data.get("slot"), 0)
            material = str(data.get("material") or "")
            color = str(data.get("color") or "")

            def worker():
                try:
                    status, _proto = _fresh_status(self._ff_cache, cfg)
                    return True, _do_slot_config(cfg, status, slot, material, color)
                except Exception as exc:
                    return False, _error_text(exc)

            self._spawn_action("Настройка слота…", worker, cfg)
            return

        if kind == "slot_action":
            storage = _storage_dir(self)
            cfg = _load_cfg(self, storage)
            slot = _to_int(data.get("slot"), 0)
            action = str(data.get("action") or "")

            def worker():
                try:
                    status, _proto = _fresh_status(self._ff_cache, cfg)
                    return True, _do_slot_action(cfg, status, slot, action)
                except Exception as exc:
                    return False, _error_text(exc)

            self._spawn_action("Операция со слотом…", worker, cfg)
            return

        if kind == "job_control":
            storage = _storage_dir(self)
            cfg = _load_cfg(self, storage)
            action = str(data.get("action") or "")

            def worker():
                try:
                    status, _proto = _fresh_status(self._ff_cache, cfg)
                    return True, _do_job_control(cfg, status, action)
                except Exception as exc:
                    return False, _error_text(exc)

            self._spawn_action("Управление печатью…", worker, cfg)
            return

        if kind == "light":
            storage = _storage_dir(self)
            cfg = _load_cfg(self, storage)
            turn_on = data.get("on") is True

            def worker():
                try:
                    status, _proto = _fresh_status(self._ff_cache, cfg)
                    if status.get("protocol") != "flashforge":
                        raise ApiError("Управление светом есть только в стоковом API FlashForge")
                    ok, message = _ff_control(
                        cfg, "lightControl_cmd", {"status": "open" if turn_on else "close"}
                    )
                    if not ok:
                        raise ApiError(f"Принтер отклонил переключение света: {message}")
                    return True, "Свет включён" if turn_on else "Свет выключен"
                except Exception as exc:
                    return False, _error_text(exc)

            self._spawn_action("Переключение света…", worker, cfg)
            return

        if kind == "print":
            self._on_print(data)
            return

    # --- операции страницы ---------------------------------------------------
    def _restart_poll(self, cfg):
        self._ensure()
        self._ff_stop.set()
        stop = threading.Event()
        self._ff_stop = stop
        thread = threading.Thread(
            target=self._poll_loop, args=(dict(cfg), stop), name="ff-ifs-poll", daemon=True
        )
        self._ff_thread = thread
        thread.start()

    def _poll_loop(self, cfg, stop):
        while not stop.is_set():
            status = self._collect_and_post(cfg)
            # При отказе в сетевом разрешении не спамим диалогами: ждём
            # подтверждения пользователя и кнопки «Обновить».
            if isinstance(status, dict) and status.get("permission") and not status.get("online"):
                break
            delay = _clamp(cfg.get("poll_seconds"), 2, 120, 5)
            if stop.wait(delay):
                break

    def _collect_and_post(self, cfg):
        try:
            status, _protocol, _base = _fetch_snapshot(self._ff_cache, cfg)
        except ApiError as exc:
            status = _offline_snapshot(cfg, str(exc), exc.permission)
        except Exception as exc:
            status = _offline_snapshot(cfg, f"{type(exc).__name__}: {exc}")
        with self._ff_lock:
            self._ff_last_status = status
            filaments_doc = self._ff_filaments
        try:
            self.post_message({"type": "state", "data": _page_payload(cfg, status, filaments_doc)})
        except Exception as exc:
            print(f"[flashforge_ifs] post_message: {exc}")
        return status

    def _post_local_state(self, cfg):
        with self._ff_lock:
            status = self._ff_last_status
            filaments_doc = self._ff_filaments
        if status is None:
            status = _offline_snapshot(cfg, "Статус ещё не получен — нажмите «Обновить»")
        try:
            self.post_message({"type": "state", "data": _page_payload(cfg, status, filaments_doc)})
        except Exception as exc:
            print(f"[flashforge_ifs] post_message: {exc}")

    def _spawn_action(self, label, worker, cfg):
        try:
            self.post_message({"type": "busy", "text": label})
        except Exception:
            pass

        def run():
            try:
                ok, message = worker()
            except Exception as exc:
                ok, message = False, _error_text(exc)
            try:
                self.post_message({"type": "busy", "text": ""})
                self.post_message({"type": "toast", "text": message, "kind": "ok" if ok else "err"})
            except Exception as exc:
                print(f"[flashforge_ifs] post_message: {exc}")
            self._collect_and_post(cfg)

        threading.Thread(target=run, name="ff-ifs-action", daemon=True).start()

    def _on_save_settings(self, data):
        storage = _storage_dir(self)
        cfg = _load_cfg(self, storage)
        incoming = data.get("settings")
        if not isinstance(incoming, dict):
            incoming = {}
        try:
            if "protocol" in incoming:
                protocol = str(incoming.get("protocol") or "flashforge")
                if protocol not in ("flashforge", "moonraker", "auto"):
                    raise ValueError("Протокол должен быть flashforge, moonraker или auto")
                cfg["protocol"] = protocol
            if "printer_ip" in incoming:
                cfg["printer_ip"] = _norm_host(incoming.get("printer_ip") or DEFAULT_PRINTER_IP)
            if "flashforge_port" in incoming:
                port = _to_int(incoming.get("flashforge_port"), DEFAULT_FLASHFORGE_PORT)
                if not 1 <= port <= 65535:
                    raise ValueError("Порт FlashForge должен быть в диапазоне 1..65535")
                cfg["flashforge_port"] = port
            if "serial_number" in incoming:
                serial = str(incoming.get("serial_number") or "").strip()
                if len(serial) > 128:
                    raise ValueError("Слишком длинный серийный номер")
                cfg["serial_number"] = serial
            if "check_code" in incoming:
                check = str(incoming.get("check_code") or "").strip()
                if len(check) > 128:
                    raise ValueError("Слишком длинный Check Code")
                cfg["check_code"] = check
            if "moonraker" in incoming:
                raw = str(incoming.get("moonraker") or "").strip() or DEFAULT_MOONRAKER
                cfg["moonraker"] = _base_url_from_config({"moonraker": raw})
            if "poll_seconds" in incoming:
                cfg["poll_seconds"] = _clamp(incoming.get("poll_seconds"), 2, 120, 5)
            # УЛУЧШЕНИЯ 4 и 9: сохраняем новые таймауты с валидацией диапазонов.
            if "control_timeout" in incoming:
                cfg["control_timeout"] = _clamp(
                    incoming.get("control_timeout"), 5, 300, DEFAULT_CONFIG["control_timeout"]
                )
            if "upload_timeout" in incoming:
                cfg["upload_timeout"] = _clamp(
                    incoming.get("upload_timeout"), 30, 3600, DEFAULT_CONFIG["upload_timeout"]
                )
            if "model_mode" in incoming:
                mode = str(incoming.get("model_mode") or "auto")
                if mode not in ("auto", "ad5x", "c5pro"):
                    raise ValueError("Режим модели должен быть auto, ad5x или c5pro")
                cfg["model_mode"] = mode
            if "allow_mismatch" in incoming:
                cfg["allow_mismatch"] = bool(incoming.get("allow_mismatch"))
        except ValueError as exc:
            self.post_message({"type": "toast", "text": _error_text(exc), "kind": "err"})
            return
        if not _save_cfg(self, cfg, storage):
            self.post_message({"type": "toast", "text": "Не удалось сохранить настройки плагина", "kind": "err"})
            return
        self._ff_cache.clear()
        # УЛУЧШЕНИЕ 2: после сохранения настроек проект мог измениться —
        # принудительно сбрасываем кэш пресетов, чтобы следующая операция
        # не использовала устаревшие данные.
        _invalidate_filaments_cache()
        filaments = _project_filaments()
        with self._ff_lock:
            self._ff_filaments = filaments
        self._restart_poll(cfg)
        self.post_message({"type": "toast", "text": "Настройки сохранены", "kind": "ok"})

    def _on_mapping(self, data):
        storage = _storage_dir(self)
        cfg = _load_cfg(self, storage)
        mapping = data.get("mapping")
        if not isinstance(mapping, list):
            self.post_message({"type": "toast", "text": "Некорректная привязка", "kind": "err"})
            return
        cfg["mapping"] = _clean_mapping(mapping)
        if not _save_cfg(self, cfg, storage):
            self.post_message({"type": "toast", "text": "Не удалось сохранить привязку", "kind": "err"})
            return
        self._post_local_state(cfg)
        summary = ", ".join(
            f"T{i}→слот {value}" for i, value in enumerate(cfg["mapping"]) if value is not None
        )
        self.post_message({
            "type": "toast",
            "text": ("Привязка сохранена: " + summary) if summary else "Привязка сохранена (слоты не назначены)",
            "kind": "ok",
        })

    def _on_auto_mapping(self):
        storage = _storage_dir(self)
        cfg = _load_cfg(self, storage)
        with self._ff_lock:
            status = self._ff_last_status
            filaments_doc = self._ff_filaments
        filaments = filaments_doc.get("filaments") or []
        if not filaments:
            self.post_message({"type": "toast", "text": "В проекте нет филаментов для привязки", "kind": "err"})
            return
        slots = (status or {}).get("slots") or []
        slot_count = int((status or {}).get("slot_count") or 0)
        if not slots or slot_count <= 0:
            self.post_message({"type": "toast", "text": "Нет данных о слотах IFS — сначала обновите статус", "kind": "err"})
            return
        auto = _auto_mapping(filaments, slots, slot_count)
        if all(item is None for item in auto):
            self.post_message({"type": "toast", "text": "Не удалось подобрать слоты: нет доступных слотов с филаментом", "kind": "err"})
            return
        cfg["mapping"] = _clean_mapping(auto)
        if not _save_cfg(self, cfg, storage):
            self.post_message({"type": "toast", "text": "Не удалось сохранить привязку", "kind": "err"})
            return
        self._post_local_state(cfg)
        summary = ", ".join(
            f"T{i}→слот {value}" if value is not None else f"T{i}→—"
            for i, value in enumerate(cfg["mapping"])
        )
        self.post_message({"type": "toast", "text": "Авто-подбор: " + summary, "kind": "ok"})

    def _on_print(self, data):
        storage = _storage_dir(self)
        cfg = _load_cfg(self, storage)
        project = _project_filaments()
        with self._ff_lock:
            self._ff_filaments = project
        if isinstance(data.get("mapping"), list):
            cfg["mapping"] = _clean_mapping(data.get("mapping"))
            _save_cfg(self, cfg, storage)
        request = dict(data)
        request.pop("type", None)
        request.pop("mapping", None)
        for key in ("leveling", "flow_cali", "time_lapse_video", "first_layer_inspection"):
            request[key] = bool(data.get(key, cfg.get(key)))
        mode = str(request.get("mode") or "upload_print").strip().lower()
        label = {
            "upload_print": "Загрузка G-code и запуск печати…",
            "upload_only": "Загрузка G-code на принтер…",
            "local_print": "Запуск печати с принтера…",
        }.get(mode, "Печать…")

        def worker():
            try:
                status, _proto = _fresh_status(self._ff_cache, cfg)
                message = dict(request)
                if isinstance(data.get("mapping"), list):
                    message["mapping"] = _clean_mapping(data.get("mapping"))
                else:
                    effective, auto, manual = _effective_mapping(
                        cfg,
                        project.get("filaments") or [],
                        status.get("slots") or [],
                        int(status.get("slot_count") or 0),
                    )
                    message["mapping"] = effective if manual else (auto or effective)
                return True, _do_print(cfg, status, project, message, storage)
            except Exception as exc:
                return False, _error_text(exc)

        self._spawn_action(label, worker, cfg)


# ---------------------------------------------------------------------------
# Capability: диагностика (Script)
# ---------------------------------------------------------------------------


class FlashForgeDiag(orca.script.ScriptPluginCapabilityBase):
    def get_name(self):
        return "FlashForge IFS: диагностика"

    def get_default_config(self):
        data = dict(DEFAULT_CONFIG)
        data["mapping"] = []
        return data

    def execute(self):
        storage = _storage_dir(self)
        cfg = _load_cfg(self, storage)
        lines = ["=== FlashForge IFS: диагностика ==="]
        # УЛУЧШЕНИЕ 3: в отчёте показываем только ПОДСКАЗКУ о Check Code
        # (задан/не задан и маска), никогда не выводим значение целиком.
        lines.append(
            "Настройки: протокол={proto}, адрес={ip}:{port}, серийный номер={sn}, "
            "Check Code={cc}, Moonraker={mr}, таймауты: команды={ct}с, загрузка={ut}с".format(
                proto=cfg["protocol"],
                ip=cfg["printer_ip"],
                port=cfg["flashforge_port"],
                sn="задан" if cfg["serial_number"] else "НЕ ЗАДАН",
                cc=("задан (" + _mask_secret(cfg["check_code"]) + ")")
                   if cfg["check_code"] else "НЕ ЗАДАН",
                mr=cfg["moonraker"],
                ct=cfg.get("control_timeout", DEFAULT_CONFIG["control_timeout"]),
                ut=cfg.get("upload_timeout", DEFAULT_CONFIG["upload_timeout"]),
            )
        )
        try:
            status, protocol, base = _fetch_snapshot({}, cfg)
        except Exception as exc:
            # Маскируем секрет даже в тексте ошибки: сервер мог вернуть
            # наш же checkCode в теле неожиданного ответа (см. _response_preview).
            message = _error_text(exc)
            check = str(cfg.get("check_code") or "").strip()
            if check and check in message:
                message = message.replace(check, _mask_secret(check))
            lines.append(f"Связь: ОШИБКА — {message}")
            return orca.ExecutionResult.failure(orca.PluginResult.RecoverableError, "\n".join(lines))

        lines.append(f"Связь: OK (протокол {protocol}, {base})")
        lines.append(
            "Принтер: {model} / {name}, прошивка {fw}, IP {ip}, MAC {mac}".format(
                model=status.get("model") or "—",
                name=status.get("name") or "—",
                fw=status.get("firmware") or "—",
                ip=status.get("ip") or cfg["printer_ip"],
                mac=status.get("mac") or "—",
            )
        )
        lines.append(
            "Состояние: {label} ({state}), файл: {file}, прогресс: {progress}%".format(
                label=status.get("state_label") or "—",
                state=status.get("state") or "—",
                file=status.get("filename") or "—",
                progress=status.get("progress", 0),
            )
        )
        if status.get("layer") is not None or status.get("total_layers") is not None:
            lines.append(f"Слой: {status.get('layer')} / {status.get('total_layers')}")

        def temp_text(key):
            item = status.get(key) or {}
            actual = item.get("actual")
            target = item.get("target")
            if actual is None and target is None:
                return "—"
            return f"{actual if actual is not None else '—'}° / цель {target if target is not None else '—'}°"

        lines.append(
            f"Температуры: сопло {temp_text('nozzle')}, стол {temp_text('bed')}, камера {temp_text('chamber')}"
        )
        if status.get("error_code"):
            lines.append(f"Код ошибки: {status.get('error_code')}")
        if status.get("message"):
            lines.append(f"Сообщение: {status.get('message')}")
        if status.get("protocol") == "flashforge":
            lines.append(f"Свет: {'вкл' if status.get('lights_on') else 'выкл'}")
        if status.get("protocol") == "moonraker":
            lines.append(
                "Z-Mod: установлен={zmod}, IFS={ifs}, стиль={style}, homed={homed}".format(
                    zmod="да" if status.get("zmod") else "нет",
                    ifs="да" if status.get("ifs_enabled") else ("нет" if status.get("ifs_enabled") is False else "неизвестно"),
                    style=status.get("style") or "—",
                    homed=status.get("homed") or "—",
                )
            )

        slot_count = int(status.get("slot_count") or 0)
        slots = status.get("slots") or []
        # УЛУЧШЕНИЕ 7: сначала человекочитаемая стадия, затем сырые коды —
        # чтобы отчёт был понятен, но никто не потерял точные значения.
        lines.append(
            "Материальная станция IFS: {has}, слотов={count}, активный слот={active}, "
            "операция={stage}, loading_slot={loading}, busy={busy}".format(
                has="есть" if status.get("has_station") else "нет",
                count=slot_count,
                active=status.get("active_slot") if status.get("active_slot") is not None else "—",
                stage=status.get("station_stage") or _station_stage_text(
                    status.get("state_action", 0), status.get("state_step", 0), status.get("loading_slot")
                ),
                loading=status.get("loading_slot") if status.get("loading_slot") is not None else "—",
                busy="да" if status.get("station_busy") else "нет",
            )
        )
        if slots:
            for slot in slots:
                flags = []
                if slot.get("active"):
                    flags.append("активен")
                if slot.get("loading"):
                    flags.append("операция")
                suffix = (" [" + ", ".join(flags) + "]") if flags else ""
                lines.append(
                    "  слот {slot}: {presence}, {ready}, материал={mat}, цвет={color}{name}{suffix}".format(
                        slot=slot.get("slot"),
                        presence="филамент есть" if slot.get("present") else "пусто",
                        ready="готов" if slot.get("ready") else "не готов",
                        mat=slot.get("material") or "—",
                        color=slot.get("color") or "—",
                        name=(" (" + slot["color_name"] + ")") if slot.get("color_name") else "",
                        suffix=suffix,
                    )
                )
        else:
            lines.append("  Слоты не получены (нет связи, не LAN Only Mode или неверные Serial/Check Code).")

        project = _project_filaments()
        filaments = project.get("filaments") or []
        if project.get("error"):
            lines.append("Проект OrcaSlicer: " + str(project["error"]))
        effective, auto, manual = _effective_mapping(cfg, filaments, slots, slot_count)
        lines.append("Филаменты проекта и привязка (T→слот):")
        if not filaments:
            lines.append("  в проекте нет филаментов")
        for index, fil in enumerate(filaments):
            value = effective[index] if index < len(effective) else None
            lines.append(
                "  T{tool}: {mat} {color} «{name}» → {slot}".format(
                    tool=fil.get("tool", index),
                    mat=fil.get("material") or "—",
                    color=fil.get("color") or "—",
                    name=fil.get("name") or "—",
                    slot=("слот " + str(value)) if value is not None else "не назначен",
                )
            )
        lines.append(
            "Авто-подбор: " + (", ".join(
                f"T{i}→{v if v is not None else '—'}" for i, v in enumerate(auto)
            ) if auto else "—") + ("; привязка сохранена вручную" if manual else "; показан авто-подбор")
        )
        if filaments:
            try:
                mapping_for_check = effective if manual else auto
                wire, errors = _mapping_to_wire(cfg, filaments, slots, slot_count, mapping_for_check)
                if errors:
                    lines.append("Проверка привязки: ОШИБКИ — " + "; ".join(errors))
                else:
                    lines.append(
                        "Проверка привязки: OK (" + ", ".join(
                            "T{tool}→слот {slot} ({material})".format(
                                tool=item["toolId"], slot=item["slotId"], material=item["materialName"]
                            ) for item in wire
                        ) + ")" if wire else "Проверка привязки: OK (одиночная печать без станции)"
                    )
            except Exception as exc:
                lines.append("Проверка привязки: ошибка — " + _error_text(exc))
        return orca.ExecutionResult.success("\n".join(lines))


# ---------------------------------------------------------------------------
# Capability: запомнить путь экспортированного G-code (Slicing pipeline)
# ---------------------------------------------------------------------------


class GCodeKeeper(orca.slicing.SlicingPipelineCapabilityBase):
    def get_name(self):
        return "FlashForge IFS: запомнить G-code"

    def execute(self, ctx):
        if ctx.step != orca.slicing.Step.psGCodePostProcess:
            return orca.ExecutionResult.success()
        path = str(getattr(ctx, "gcode_path", "") or "").strip()
        if not path:
            return orca.ExecutionResult.success()
        output_name = str(getattr(ctx, "output_name", "") or "")
        with STATE_LOCK:
            STATE["last_gcode"] = path
            STATE["last_output_name"] = output_name
        print(f"[flashforge_ifs] запомнен экспорт G-code: {path}")
        return orca.ExecutionResult.success(f"G-code запомнен: {os.path.basename(path)}")


# ---------------------------------------------------------------------------
# Регистрация плагина
# ---------------------------------------------------------------------------


@orca.plugin
class FlashForgeIFSPlugin(orca.base):
    def register_capabilities(self):
        # УЛУЧШЕНИЕ 5: URL строятся под адрес из конфига (по умолчанию —
        # 192.168.1.183). Ограничение фреймворка: права запрашиваются ДО
        # загрузки конфига, поэтому при смене IP пользователь подтвердит
        # новый диалог — мы предупреждаем его в UI рядом с полем IP.
        orca.request_permissions(
            network_http=_permission_urls(),
            threading=True,
        )
        orca.register_capability(FlashForgeIFSPage)
        orca.register_capability(FlashForgeDiag)
        orca.register_capability(GCodeKeeper)
