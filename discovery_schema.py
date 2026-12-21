"""Hardware discovery report schema 1.0: validation and legacy normalization.

Vendored copy of the canonical schema in ocp-airgap
(roles/hw_collector/files/schemas/hardware-report-1.0.schema.json). The sibling
.sha256 file records its hash; verify_schema_hash() checks it.

Only the Python standard library is required. When the optional jsonschema
package is importable, validate_report() uses its Draft 2020-12 validator;
otherwise it uses the stdlib checker validate_stdlib(), which covers the
keyword subset the schema uses (type, required, const, enum, pattern, minimum,
maximum, maxLength, items, properties, $ref to #/$defs, anyOf) plus the uuid
and date-time formats.
"""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
SCHEMA_DIR = APP_DIR / "schemas"
SCHEMA_FILE = SCHEMA_DIR / "hardware-report-1.0.schema.json"
SCHEMA_HASH_FILE = SCHEMA_DIR / "hardware-report-1.0.schema.json.sha256"
SCHEMA_VERSION = "1.0"

UNUSABLE_IDENTIFIERS = {
    "unknown",
    "none",
    "n/a",
    "not applicable",
    "not specified",
    "default string",
    "system serial number",
    "to be filled by o.e.m.",
}

_MAC_ANY = re.compile(r"^(?:[0-9a-fA-F]{2}[:-]){5}[0-9a-fA-F]{2}$|^[0-9a-fA-F]{12}$")
_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
_PRIMARY_ID_BAD = re.compile(r"[^A-Za-z0-9._-]")
_SIZE_RE = re.compile(r"^\s*([0-9]+(?:\.[0-9]+)?)\s*([kmgtpe]?)(i?)b?\s*$", re.IGNORECASE)
_UNIT_POWER = {"": 0, "k": 1, "m": 2, "g": 3, "t": 4, "p": 5, "e": 6}

_schema_cache = None


def load_schema():
    global _schema_cache
    if _schema_cache is None:
        _schema_cache = json.loads(SCHEMA_FILE.read_text(encoding="utf-8"))
    return _schema_cache


def verify_schema_hash():
    """Return True when the vendored schema matches its recorded sha256."""
    recorded = SCHEMA_HASH_FILE.read_text(encoding="utf-8").split()[0].lower()
    actual = hashlib.sha256(SCHEMA_FILE.read_bytes()).hexdigest()
    return recorded == actual


# --------------------------------------------------------------------------
# Validation
# --------------------------------------------------------------------------

_TYPES = {
    "object": lambda v: isinstance(v, dict),
    "array": lambda v: isinstance(v, list),
    "string": lambda v: isinstance(v, str),
    "integer": lambda v: isinstance(v, int) and not isinstance(v, bool),
    "number": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
    "boolean": lambda v: isinstance(v, bool),
    "null": lambda v: v is None,
}


def _is_uuid(value):
    return isinstance(value, str) and _UUID_RE.fullmatch(value) is not None


def _is_datetime(value):
    if not isinstance(value, str):
        return False
    if not re.fullmatch(
        r"\d{4}-\d{2}-\d{2}[Tt ]\d{2}:\d{2}:\d{2}(\.\d+)?([Zz]|[+-]\d{2}:\d{2})", value
    ):
        return False
    try:
        datetime.fromisoformat(value.upper().replace("Z", "+00:00"))
    except ValueError:
        return False
    return True


def _resolve(schema, root):
    ref = schema.get("$ref")
    if ref is None:
        return schema
    if not ref.startswith("#/"):
        raise ValueError(f"Unsupported $ref {ref}")
    target = root
    for part in ref[2:].split("/"):
        target = target[part]
    return target


def _check(value, schema, root, path, errors):
    schema = _resolve(schema, root)
    if "anyOf" in schema:
        for option in schema["anyOf"]:
            sub = []
            _check(value, option, root, path, sub)
            if not sub:
                break
        else:
            errors.append(f"{path}: does not match any allowed form")
            return
    if "const" in schema and value != schema["const"]:
        errors.append(f"{path}: must be {json.dumps(schema['const'])}")
    if "enum" in schema and not any(
        value == item and isinstance(value, bool) == isinstance(item, bool)
        for item in schema["enum"]
    ):
        errors.append(f"{path}: must be one of {json.dumps(schema['enum'])}")
    if "type" in schema:
        types = schema["type"] if isinstance(schema["type"], list) else [schema["type"]]
        if not any(_TYPES[t](value) for t in types):
            errors.append(f"{path}: must be of type {' or '.join(types)}")
            return
    if isinstance(value, str):
        if "pattern" in schema and re.search(schema["pattern"], value) is None:
            errors.append(f"{path}: does not match pattern {schema['pattern']}")
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            errors.append(f"{path}: longer than {schema['maxLength']} characters")
        fmt = schema.get("format")
        if fmt == "uuid" and not _is_uuid(value):
            errors.append(f"{path}: must be a UUID")
        if fmt == "date-time" and not _is_datetime(value):
            errors.append(f"{path}: must be an RFC 3339 date-time")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if "minimum" in schema and value < schema["minimum"]:
            errors.append(f"{path}: must be >= {schema['minimum']}")
        if "maximum" in schema and value > schema["maximum"]:
            errors.append(f"{path}: must be <= {schema['maximum']}")
    if isinstance(value, dict):
        for key in schema.get("required", []):
            if key not in value:
                errors.append(f"{path}: missing required property '{key}'")
        for key, sub in schema.get("properties", {}).items():
            if key in value:
                _check(value[key], sub, root, f"{path}.{key}", errors)
    if isinstance(value, list) and "items" in schema:
        for index, item in enumerate(value):
            _check(item, schema["items"], root, f"{path}[{index}]", errors)


def validate_stdlib(report, schema=None):
    schema = schema or load_schema()
    errors = []
    _check(report, schema, schema, "$", errors)
    errors.extend(e for e in _primary_id_newline(report) if e not in errors)
    return errors


def jsonschema_available():
    try:
        import jsonschema  # noqa: F401
    except ImportError:
        return False
    return True


def validate_jsonschema(report, schema=None):
    import jsonschema

    schema = schema or load_schema()
    validator_cls = jsonschema.Draft202012Validator
    validator = validator_cls(schema)
    errors = []
    for error in sorted(validator.iter_errors(report), key=lambda e: list(e.absolute_path)):
        path = "$" + "".join(
            f"[{p}]" if isinstance(p, int) else f".{p}" for p in error.absolute_path
        )
        errors.append(f"{path}: {error.message}")
    # jsonschema treats format as an annotation unless a format checker is
    # enabled; apply the stdlib uuid/date-time checks so both agree.
    stdlib = [e for e in validate_stdlib(report, schema) if "UUID" in e or "RFC 3339" in e]
    errors.extend(e for e in stdlib if e not in errors)
    # jsonschema counts 32.0 as an integer; the stdlib checker (and the
    # canonical ocp-airgap validator) does not. Apply the stdlib rule.
    errors.extend(_non_integer_numbers(report))
    errors.extend(_primary_id_newline(report))
    return errors


def _non_integer_numbers(value, schema=None, root=None, path="$"):
    """Flag integral floats (32.0) wherever the schema says integer."""
    root = root or schema or load_schema()
    schema = schema or root
    errors = []
    options = schema.get("anyOf") or [schema]
    for option in options:
        option = _resolve(option, root)
        types = option.get("type")
        types = types if isinstance(types, list) else [types]
        if (
            "integer" in types
            and isinstance(value, float)
            and value.is_integer()
        ):
            errors.append(f"{path}: must be of type integer")
        if isinstance(value, dict):
            for key, sub in option.get("properties", {}).items():
                if key in value:
                    errors.extend(_non_integer_numbers(value[key], sub, root, f"{path}.{key}"))
        if isinstance(value, list) and "items" in option:
            for index, item in enumerate(value):
                errors.extend(
                    _non_integer_numbers(item, option["items"], root, f"{path}[{index}]")
                )
    return errors


def _primary_id_newline(report):
    # The schema pattern ends in "$", which also matches before a final
    # newline. Reject that without changing the canonical schema file.
    primary_id = report.get("primary_id") if isinstance(report, dict) else None
    if isinstance(primary_id, str) and primary_id.endswith("\n"):
        return ["$.primary_id: must not end with a newline"]
    return []


def validate_report(report, prefer_jsonschema=True):
    """Return a list of "path: message" strings (empty when valid)."""
    if prefer_jsonschema and jsonschema_available():
        return validate_jsonschema(report)
    return validate_stdlib(report)


def schema_major(version):
    if not isinstance(version, str):
        return None
    match = re.fullmatch(r"(\d+)\.(\d+)", version.strip())
    return int(match.group(1)) if match else None


# --------------------------------------------------------------------------
# Normalization helpers
# --------------------------------------------------------------------------


def _text(value):
    if isinstance(value, bool) or value is None:
        return ""
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, str):
        return value.strip()
    return ""


def _first(*values):
    for value in values:
        text = _text(value)
        if text:
            return text
    return ""


def is_usable_identifier(value):
    if not isinstance(value, str):
        return False
    identifier = value.strip()
    if not identifier or identifier.casefold() in UNUSABLE_IDENTIFIERS:
        return False
    try:
        parsed = uuid.UUID(identifier)
    except ValueError:
        return True
    return parsed.int not in {0, (1 << 128) - 1}


def clean_serial(value):
    text = _text(value)
    if not text or text.casefold() in UNUSABLE_IDENTIFIERS:
        return None
    return text


def normalize_mac(value):
    text = _text(value).lower()
    if not text or not _MAC_ANY.fullmatch(text):
        return None
    hexdigits = re.sub(r"[:-]", "", text)
    return ":".join(hexdigits[i : i + 2] for i in range(0, 12, 2))


def real_uuid(value):
    text = _text(value)
    if not text:
        return None
    try:
        parsed = uuid.UUID(text)
    except ValueError:
        return None
    if parsed.int in {0, (1 << 128) - 1}:
        return None
    return str(parsed)


def to_int(value):
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, float):
        return int(value) if value >= 0 else None
    text = _text(value)
    if re.fullmatch(r"\d+", text):
        return int(text)
    return None


def size_to_bytes(value):
    """Parse an integer byte count or a human size such as '31Gi' or '500 GB'."""
    direct = to_int(value)
    if direct is not None:
        return direct
    text = _text(value)
    match = _SIZE_RE.fullmatch(text)
    if not match:
        return None
    number, unit, binary = match.groups()
    power = _UNIT_POWER[unit.lower()]
    base = 1 if power == 0 else (1024 if binary else 1000)
    return int(float(number) * (base ** power))


def memory_to_mb(value):
    direct = to_int(value)
    if direct is not None:
        return direct
    size = size_to_bytes(value)
    return None if size is None else size // (1024 * 1024)


def to_bool(value):
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    text = _text(value).lower()
    if text in {"1", "true", "yes", "y"}:
        return True
    if text in {"0", "false", "no", "n"}:
        return False
    return None


def normalize_time(value, fallback=None):
    text = _text(value)
    parsed = None
    if text:
        candidate = text.replace("Z", "+00:00").replace("z", "+00:00")
        try:
            parsed = datetime.fromisoformat(candidate)
        except ValueError:
            parsed = None
    if parsed is None:
        parsed = fallback or datetime.now(timezone.utc)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace(
        "+00:00", "Z"
    )


def derive_node_uuid(system_uuid, serial, primary_id, *fallback_ids):
    """Same rule as btb report_adapter._node_uuid (design 1.3 item 4)."""
    parsed = real_uuid(system_uuid)
    if parsed:
        return parsed
    identity = next(
        (
            value.strip()
            for value in (serial, primary_id, *fallback_ids)
            if is_usable_identifier(value)
        ),
        "",
    )
    if not identity:
        raise ValueError(
            "Report must include a usable system UUID, serial number, primary_id, or MAC."
        )
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"urn:hw-discovery:{identity}"))


def _clean_primary_id(value):
    text = _PRIMARY_ID_BAD.sub("-", _text(value)).strip("-")[:64]
    return text or None


def _dict(value):
    return value if isinstance(value, dict) else {}


def _list(value):
    return value if isinstance(value, list) else []


# --------------------------------------------------------------------------
# Disks and NICs
# --------------------------------------------------------------------------


def _pct(value):
    number = to_int(value)
    if number is None or number > 100:
        return None
    return number


def _disk_from_detailed(disk):
    device = _first(disk.get("device"), disk.get("path"), disk.get("name"), disk.get("kname"))
    if not device:
        return None
    if not device.startswith("/"):
        device = f"/dev/{device}"
    size = to_int(disk.get("size_bytes"))
    if size is None and disk.get("size_gib") is not None:
        try:
            size = int(float(disk.get("size_gib")) * (1024 ** 3))
        except (TypeError, ValueError):
            size = None
    if size is None:
        size = size_to_bytes(disk.get("size"))
    return {
        "device": device,
        "by_path": _text(disk.get("by_path")) or None,
        "by_id": _text(disk.get("by_id")) or None,
        "model": _text(disk.get("model")) or None,
        "vendor": _text(disk.get("vendor")) or None,
        "serial": clean_serial(disk.get("serial")),
        "wwn": _text(disk.get("wwn")) or None,
        "transport": _text(disk.get("transport") or disk.get("tran")) or None,
        "size_bytes": size,
        "rotational": to_bool(disk.get("rotational", disk.get("rota"))),
        "hctl": _text(disk.get("hctl")) or None,
        "physical_sector_bytes": to_int(
            disk.get("physical_sector_bytes", disk.get("sector_size"))
        ),
        "ssd_life_remaining_pct": _pct(
            disk.get("ssd_life_remaining_pct", disk.get("ssd_life_remaining"))
        ),
    }


def normalize_disks(payload, inventory=None):
    out = []
    if isinstance(payload.get("disks_detailed"), list):
        source = payload["disks_detailed"]
        skip_parts = False
    else:
        source = payload.get("disks")
        if isinstance(source, dict):
            source = source.get("blockdevices")
        skip_parts = True
        if not isinstance(source, list) and inventory is not None:
            source = inventory.get("disks")
    for disk in _list(source):
        if not isinstance(disk, dict):
            continue
        if skip_parts:
            kind = _text(disk.get("type")).lower()
            if kind and kind != "disk" and not kind.startswith("raid"):
                continue
        entry = _disk_from_detailed(disk)
        if entry:
            out.append(entry)
    return out


def _nic(nic):
    name = _first(nic.get("name"), nic.get("ifname"))
    if not name:
        return None
    ipv4 = _text(nic.get("ipv4")) or None
    if ipv4 is None:
        for addr in _list(nic.get("addr_info")):
            if isinstance(addr, dict) and addr.get("family") == "inet":
                ipv4 = _text(addr.get("local")) or None
                break
    return {
        "name": name,
        "mac": normalize_mac(_first(nic.get("mac"), nic.get("address"), nic.get("mac_address"))),
        "speed_mbps": to_int(nic.get("speed_mbps")),
        "state": _first(nic.get("state"), nic.get("operstate"), nic.get("link_status")).lower()
        or None,
        "driver": _text(nic.get("driver")) or None,
        "pci_address": _text(nic.get("pci_address")) or None,
        "is_boot_interface": to_bool(nic.get("is_boot_interface")),
        "ipv4": ipv4,
    }


def normalize_nics(payload, inventory=None):
    for key in ("nics_detailed", "nics", "interfaces"):
        raw = payload.get(key)
        if isinstance(raw, list):
            return [n for n in (_nic(x) for x in raw if isinstance(x, dict)) if n]
    if inventory is not None and isinstance(inventory.get("interfaces"), list):
        return [
            n for n in (_nic(x) for x in inventory["interfaces"] if isinstance(x, dict)) if n
        ]
    return []


# --------------------------------------------------------------------------
# Shape detection and normalization
# --------------------------------------------------------------------------


def detect_shape(payload):
    """Return 'v1', 'envelope', or 'legacy'."""
    if "schema_version" in payload and not isinstance(payload.get("schema_version"), int):
        return "v1"
    if isinstance(payload.get("inventory"), dict):
        return "envelope"
    return "legacy"


def _lscpu(cpu, label):
    for entry in _list(_dict(cpu).get("lscpu")):
        if isinstance(entry, dict):
            field = _text(entry.get("field")).rstrip(":").lower()
            if field == label.lower():
                return _text(entry.get("data"))
    return ""


def _boot_mode(value):
    text = _text(value).lower()
    if text in {"uefi", "efi"}:
        return "UEFI"
    if text in {"legacy", "bios"}:
        return "Legacy"
    return None


def _discovery_mode(payload, shape):
    prov = _dict(payload.get("provenance"))
    mode = _text(prov.get("discovery_mode"))
    if mode in {"ipa-pxe", "virtual-media", "inband", "manual", "legacy"}:
        return mode
    method = _text(payload.get("discovery_method")).lower()
    source = _text(payload.get("source")).lower()
    if "inband" in method or "in-band" in method:
        return "inband"
    if "virtual" in method or "virtual" in source:
        return "virtual-media"
    if source in {"hw-discovery-element", "hw-discovery"}:
        return "ipa-pxe"
    if shape == "envelope":
        return "manual"
    return "legacy"


def _enum_or_none(value, allowed):
    text = _text(value).lower()
    return text if text in allowed else None


def normalize_legacy(payload, shape="legacy", path_uuid=None, received_at=None):
    """Build a schema 1.0 report from a legacy discovery report or envelope."""
    inventory = _dict(payload.get("inventory")) if shape == "envelope" else None
    inv = inventory or {}
    system = _dict(payload.get("system"))
    inv_vendor = _dict(inv.get("system_vendor"))
    inv_system = _dict(inv.get("system"))

    serial = clean_serial(
        _first(
            payload.get("serial_number"),
            system.get("serial"),
            system.get("serial_number"),
            inv.get("serial_number"),
            inv_vendor.get("serial_number"),
            inv_vendor.get("serial"),
            inv_system.get("serial_number"),
        )
    )
    system_uuid = real_uuid(_first(system.get("uuid"), inv_system.get("uuid")))
    mac = normalize_mac(_first(payload.get("mac"), payload.get("management_mac")))
    boot_mac = normalize_mac(payload.get("boot_mac"))
    if mac is None:
        mac = boot_mac
    nics = normalize_nics(payload, inventory)
    if mac is None:
        mac = next((n["mac"] for n in nics if n.get("mac")), None)

    explicit_uuid = None
    if shape == "envelope" or path_uuid:
        candidate = path_uuid or payload.get("uuid") or payload.get("node_uuid")
        explicit_uuid = real_uuid(candidate)
        if explicit_uuid is None:
            raise ValueError("A valid node UUID is required.")
        payload_uuid = payload.get("uuid") or payload.get("node_uuid")
        if path_uuid and payload_uuid and real_uuid(payload_uuid) != explicit_uuid:
            raise ValueError("The report UUID does not match the URL UUID.")

    primary_id = _clean_primary_id(
        _first(
            payload.get("primary_id"),
            serial,
            (mac or "").replace(":", ""),
            explicit_uuid,
        )
    )
    if primary_id is None:
        raise ValueError("Hardware report is missing primary_id.")

    node_uuid = explicit_uuid or derive_node_uuid(system_uuid, serial or "", primary_id, mac or "")

    cpu_raw = payload.get("cpu")
    cpu_count = to_int(payload.get("cpu_count"))
    if cpu_count is None:
        cpu_count = to_int(_lscpu(cpu_raw, "CPU(s)"))
    if cpu_count is None:
        cpu_count = to_int(_dict(inv.get("cpu")).get("count"))
    cpu_model = (
        _first(
            payload.get("cpu_model"),
            _dict(cpu_raw).get("model"),
            _lscpu(cpu_raw, "Model name"),
            _dict(inv.get("cpu")).get("model_name"),
        )
        or None
    )

    memory_mb = memory_to_mb(payload.get("ram_total_mb"))
    if memory_mb is None:
        mem = payload.get("memory")
        memory_mb = memory_to_mb(mem.get("total_mb") if isinstance(mem, dict) else mem)
    if memory_mb is None:
        memory_mb = memory_to_mb(_dict(inv.get("memory")).get("physical_mb"))

    bmc_address = (
        _first(payload.get("bmc_address"), payload.get("management_ip"), inv.get("bmc_address"))
        or None
    )

    lldp = payload.get("lldp_neighbors")
    if lldp is None:
        lldp = payload.get("lldp", inv.get("lldp"))
    if not isinstance(lldp, (dict, list)):
        lldp = None

    mode = _discovery_mode(payload, shape)
    source = _first(payload.get("source"), payload.get("discovery_method")) or (
        "inspection-envelope" if shape == "envelope" else "legacy"
    )
    producer = "unknown"
    if source == "hw-discovery-element" or "discovery_method" in payload:
        producer = "ocp-airgap"
    elif source == "hw-discovery":
        producer = "build-the-builder"

    report = {
        "schema_version": SCHEMA_VERSION,
        "primary_id": primary_id,
        "collected_at": normalize_time(
            _first(payload.get("timestamp"), payload.get("collected_at")), received_at
        ),
        "identity": {
            "serial": serial,
            "uuid": system_uuid,
            "hostname": _text(payload.get("hostname")) or None,
            "primary_mac": mac,
            "boot_mac": boot_mac,
            "node_uuid": node_uuid,
        },
        "system": {
            "manufacturer": _first(
                system.get("manufacturer"),
                payload.get("manufacturer"),
                inv_vendor.get("manufacturer"),
            )
            or None,
            "product": _first(
                system.get("product"), system.get("product_name"), inv_vendor.get("product_name")
            )
            or None,
            "version": _text(system.get("version")) or None,
            "sku": _text(system.get("sku")) or None,
            "chassis_serial": clean_serial(system.get("chassis_serial")),
            "baseboard_serial": clean_serial(system.get("baseboard_serial")),
            "boot_mode": _boot_mode(system.get("boot_mode")),
            "architecture": _first(payload.get("os_architecture"), inv.get("os_architecture"))
            or None,
        },
        "cpu": {
            "count": cpu_count,
            "model": cpu_model,
            "microcode": _first(payload.get("cpu_microcode"), inv.get("cpu_microcode")) or None,
        },
        "memory": {"total_mb": memory_mb},
        "disks": normalize_disks(payload, inventory),
        "nics": nics,
        "bmc": {
            "address": bmc_address,
            "mac": normalize_mac(payload.get("management_mac"))
            if payload.get("management_ip")
            else None,
            "source": "ipmi-inband" if mode == "inband" and bmc_address else None,
        },
        "network": {
            "current_ip": _first(payload.get("current_ip"), inv.get("current_ip")) or None,
            "boot_interface": _text(payload.get("boot_interface")) or None,
            "lldp_neighbors": lldp,
        },
        "boot": {
            "boot_sequence": _first(payload.get("boot_sequence"), inv.get("boot_sequence")) or None,
            "active_boot_target": _first(
                payload.get("active_boot_target"), inv.get("active_boot_target")
            )
            or None,
        },
        "discovery": {
            "wipe_mode": _enum_or_none(payload.get("wipe_mode"), {"none", "strong"}),
            "chain_mode": _enum_or_none(payload.get("chain_mode"), {"yes", "no"}),
        },
        "provenance": {
            "collector_version": _text(payload.get("collector_version")) or None,
            "discovery_mode": mode,
            "source": source,
            "producer": producer,
            "normalized_from": "legacy",
        },
    }
    report_id = real_uuid(payload.get("report_id"))
    if report_id:
        report["report_id"] = report_id
    # Keep legacy top-level keys so old readers of the stored payload still work.
    for key in (
        "mac",
        "boot_mac",
        "current_ip",
        "timestamp",
        "cpu_count",
        "ram_total_mb",
        "serial_number",
        "management_ip",
        "management_mac",
        "disks_detailed",
        "nics_detailed",
    ):
        if key in payload and key not in report:
            report[key] = payload[key]
    return report


def normalize_v1(payload):
    """Normalize MAC case and fill identity.node_uuid when a 1.x report omits it."""
    report = json.loads(json.dumps(payload))
    identity = report.get("identity")
    if isinstance(identity, dict):
        for key in ("primary_mac", "boot_mac"):
            if isinstance(identity.get(key), str):
                identity[key] = normalize_mac(identity[key]) or identity[key].strip().lower()
        if identity.get("node_uuid") and real_uuid(identity.get("node_uuid")):
            identity["node_uuid"] = real_uuid(identity.get("node_uuid"))
        elif not identity.get("node_uuid"):
            identity["node_uuid"] = derive_node_uuid(
                identity.get("uuid"),
                identity.get("serial") or "",
                _text(report.get("primary_id")),
                identity.get("primary_mac") or "",
            )
    return report


def ui_inventory_from_report(report):
    """UI inventory view built from a 1.0 report (design 2.5 step 4)."""
    identity = _dict(report.get("identity"))
    system = _dict(report.get("system"))
    cpu = _dict(report.get("cpu"))
    memory = _dict(report.get("memory"))
    network = _dict(report.get("network"))
    boot = _dict(report.get("boot"))
    discovery = _dict(report.get("discovery"))
    serial = identity.get("serial") or ""
    disks = []
    for disk in _list(report.get("disks")):
        if not isinstance(disk, dict):
            continue
        name = _text(disk.get("device"))
        model = _first(disk.get("model"), disk.get("vendor"), "Unknown disk")
        disks.append(
            {
                "name": name,
                "serial": _first(disk.get("serial"), disk.get("wwn"), name),
                "model": model,
                "size": disk.get("size_bytes") or 0,
                "wwn": _text(disk.get("wwn")),
                "rotational": disk.get("rotational"),
            }
        )
    interfaces = []
    for nic in _list(report.get("nics")):
        if not isinstance(nic, dict) or not _text(nic.get("name")):
            continue
        state = _text(nic.get("state"))
        interfaces.append(
            {
                "name": nic["name"],
                "mac_address": _text(nic.get("mac")),
                "state": state,
                "link_status": state,
            }
        )
    return {
        "system_vendor": {
            "manufacturer": system.get("manufacturer") or "",
            "product_name": system.get("product") or "",
            "serial_number": serial,
        },
        "system": {"serial_number": serial, "uuid": identity.get("uuid") or ""},
        "cpu": {"count": cpu.get("count") or 0, "model_name": cpu.get("model") or "Unknown CPU"},
        "memory": {"physical_mb": memory.get("total_mb") or 0},
        "disks": disks,
        "interfaces": interfaces,
        "lldp": network.get("lldp_neighbors") or [],
        "os_architecture": system.get("architecture") or "",
        "boot_sequence": boot.get("boot_sequence") or "",
        "active_boot_target": boot.get("active_boot_target") or "",
        "cpu_microcode": cpu.get("microcode") or "",
        "wipe_mode": discovery.get("wipe_mode") or "",
        "chain_mode": discovery.get("chain_mode") or "",
        "current_ip": network.get("current_ip") or "",
        "mac": identity.get("primary_mac") or "",
        "timestamp": report.get("collected_at") or "",
    }
