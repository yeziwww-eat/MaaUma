"""Explicit, read-only MuMu configuration. PREPARE ONLY: no runtime wiring.

No discovery, environment defaults, executable/version derivation, subprocess,
controller, socket, or writes. File reads/stat occur only in load_device_config.
Manager JSON is supplied by an authorized caller; this module never queries it.
"""
from __future__ import annotations

import ipaddress
import json
import os
import re
from dataclasses import dataclass
from pathlib import Path

MAX_CONFIG_BYTES = 65536
_FIELDS = frozenset({
    "adb_executable", "mumu_manager_executable", "instance_index", "adb_address",
})


class DeviceConfigError(ValueError):
    """Safe diagnostic containing field names/reasons, never supplied values."""


@dataclass(frozen=True, repr=False)
class DeviceConfig:
    adb_executable: Path
    mumu_manager_executable: Path
    instance_index: int
    # Optional identity assertion, NEVER a fallback for manager output.
    adb_address: str | None = None

    @property
    def manager_info_args(self) -> tuple[str, ...]:
        """Argument vector only. The caller owns authorization and execution."""
        return (str(self.mumu_manager_executable), "info", "--vmindex",
                str(self.instance_index))


@dataclass(frozen=True, repr=False)
class ManagerState:
    running: bool
    android: bool
    address: str | None


def _fail(field: str, reason: str):
    raise DeviceConfigError(f"{field}: {reason}") from None


def _index(value, field="instance_index") -> int:
    if type(value) is not int or value < 0:
        _fail(field, "required non-negative integer (boolean/string not accepted)")
    return value


def validate_adb_address(value) -> str:
    """Only canonical IPv4 loopback:port; no DNS, IPv6 or implicit port."""
    if not isinstance(value, str):
        _fail("adb_address", "expected IPv4 loopback:port string")
    match = re.fullmatch(r"([0-9.]+):([1-9][0-9]{0,4})", value)
    if match is None:
        _fail("adb_address", "expected IPv4 loopback:port with port 1..65535")
    try:
        host = ipaddress.IPv4Address(match[1])
    except ipaddress.AddressValueError:
        _fail("adb_address", "invalid IPv4 loopback")
    if not host.is_loopback or not 1 <= int(match[2]) <= 65535:
        _fail("adb_address", "requires IPv4 loopback and port 1..65535")
    return f"{host}:{int(match[2])}"


def _file(value, field: str, *, executable=False) -> Path:
    if not isinstance(value, (str, Path)) or not str(value):
        _fail(field, "required absolute file path")
    raw = str(value)
    if any(ord(c) < 32 for c in raw):
        _fail(field, "control characters are not allowed")
    path = Path(raw)
    if not path.is_absolute():
        _fail(field, "must be absolute; no cwd, home or environment expansion")
    if os.name == "nt":
        # Do not let explicit local configuration trigger UNC/device-path IO.
        if raw.startswith(("\\\\", "//")) or ":" in raw[2:]:
            _fail(field, "requires local drive path; UNC/device paths and ADS refused")
        if executable and path.suffix.lower() != ".exe":
            _fail(field, "requires an .exe file on Windows")
    try:
        # No redirected ancestor is silently followed to another installation.
        for part in (*reversed(path.parents), path):
            info = part.lstat()
            if part.is_symlink() or getattr(info, "st_file_attributes", 0) & 0x400:
                _fail(field, "symbolic links/reparse paths are not accepted")
        if not path.is_file():
            _fail(field, "must reference an existing regular file")
    except (OSError, ValueError) as exc:
        if isinstance(exc, DeviceConfigError):
            raise
        _fail(field, "file missing or inaccessible")
    return path


def _pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            _fail("json", "duplicate field")
        result[key] = value
    return result


def _bad_constant(_value):
    _fail("json", "non-finite numbers are not accepted")


def _json(text):
    try:
        return json.loads(text, object_pairs_hook=_pairs,
                          parse_constant=_bad_constant)
    except (ValueError, RecursionError):
        _fail("json", "invalid JSON or duplicate field")


def _read_config(config_path) -> dict:
    path = _file(config_path, "config_path")
    try:
        with path.open("rb") as stream:
            raw = stream.read(MAX_CONFIG_BYTES + 1)
        if len(raw) > MAX_CONFIG_BYTES:
            _fail("config_path", "configuration exceeds size limit")
        data = _json(raw.decode("utf-8"))
    except (OSError, UnicodeError):
        _fail("config_path", "cannot read UTF-8 configuration")
    if type(data) is not dict:
        _fail("config", "expected object")
    if set(data) - (_FIELDS | {"schema_version"}):
        _fail("config", "unknown field")
    if type(data.get("schema_version")) is not int or data["schema_version"] != 1:
        _fail("schema_version", "required integer version 1")
    return {k: v for k, v in data.items() if k != "schema_version"}


def load_device_config(config_path=None, *, overrides=None) -> DeviceConfig:
    """Effective values: explicit overrides > explicitly named local JSON.

    Neither source is discovered. Missing explicitly named files, corrupt JSON,
    unknown keys and wrong schema fail even if overrides supply every field.
    Validate effective values after merging. Required: both executables + index.
    Omitted overrides inherit; explicit None is invalid for required fields,
    and explicitly removes the optional address assertion. No legacy defaults:
    compatibility callers must pass their already-authorized old values here.
    """
    data = {} if config_path is None else _read_config(config_path)
    if overrides is not None:
        if type(overrides) is not dict or set(overrides) - _FIELDS:
            _fail("overrides", "expected object containing only supported fields")
        data.update(overrides)
    for field in ("adb_executable", "mumu_manager_executable", "instance_index"):
        if field not in data:
            _fail(field, "required; provide local configuration or explicit override")
    adb = _file(data["adb_executable"], "adb_executable", executable=True)
    manager = _file(data["mumu_manager_executable"], "mumu_manager_executable",
                    executable=True)
    try:
        same_file = os.path.samefile(adb, manager)
    except OSError:
        _fail("executables", "cannot verify file identity; reload configuration")
    if same_file:
        _fail("mumu_manager_executable", "must be distinct from adb_executable")
    index = _index(data["instance_index"])
    address = data.get("adb_address")
    if address is not None:
        address = validate_adb_address(address)
    return DeviceConfig(adb, manager, index, address)


def parse_manager_state(config: DeviceConfig, payload, *,
                        queried_index: int) -> ManagerState:
    """Parse caller-supplied JSON/object from exactly manager_info_args.

    queried_index must attest the command actually run, not be filled from a
    remembered default. A direct node without an embedded index is bound only
    by this caller attestation; this is not independent proof of device/account
    identity. For an indexed map, only the exact selected key is accepted.
    """
    index = _index(config.instance_index)
    if _index(queried_index, "queried_index") != index:
        _fail("instance_index", "query/config conflict")
    if isinstance(payload, str):
        payload = _json(payload)
    if type(payload) is not dict:
        _fail("manager", "expected object")
    if "is_process_started" in payload:
        # Reject an ambiguous mixture of direct-node and indexed-map shapes.
        if any(isinstance(k, str) and k.isdecimal() for k in payload):
            _fail("manager", "ambiguous direct/indexed response")
        node = payload
    else:
        node = payload.get(str(index))
        if type(node) is not dict:
            _fail("instance_index", "selected instance absent; no alternate allowed")
    for key in ("index", "vmindex", "instance_index"):
        if key in node:
            value = node[key]
            if isinstance(value, str) and re.fullmatch(r"0|[1-9][0-9]*", value):
                value = int(value)
            if _index(value, "manager index") != index:
                _fail("instance_index", "response/config conflict")
    for field in ("is_process_started", "is_android_started"):
        if type(node.get(field)) is not bool:
            _fail("manager", "requires boolean process/android readiness fields")
    running, android = node["is_process_started"], node["is_android_started"]
    if android and not running:
        _fail("manager", "inconsistent readiness")
    if not (running and android):
        return ManagerState(running, android, None)
    port = node.get("adb_port")
    if type(port) is not int or not 1 <= port <= 65535:
        _fail("adb_port", "requires integer 1..65535")
    host = node.get("adb_host_ip")
    if not isinstance(host, str):
        _fail("adb_host_ip", "required IPv4 loopback string")
    address = validate_adb_address(f"{host}:{port}")
    if config.adb_address is not None and address != config.adb_address:
        _fail("adb_address", "configured assertion conflicts with selected instance")
    return ManagerState(running, android, address)


def resolve_manager_address(config: DeviceConfig, payload, *,
                            queried_index: int) -> str:
    """Require ready selected instance; NEVER return the configured assertion."""
    state = parse_manager_state(config, payload, queried_index=queried_index)
    if state.address is None:
        _fail("manager", "selected instance is not ready")
    return state.address
