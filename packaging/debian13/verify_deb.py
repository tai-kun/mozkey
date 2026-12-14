#!/usr/bin/env python3
"""Verify Debian 13 Mozkey .deb packages and live installations."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import pwd
import re
import signal
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET


EXPECTED_PACKAGE_NAME = "mozkey"
EXPECTED_COMPONENT_NAME = "org.mozkey.IBus.Mozkey"
EXPECTED_IBUS_ENGINE_PATH = "/usr/lib/ibus-mozkey/ibus-engine-mozkey"

REQUIRED_BINARY_PATHS = (
    "/usr/lib/mozkey/mozc_server",
    "/usr/lib/mozkey/mozc_tool",
    "/usr/lib/mozkey/mozc_renderer",
    EXPECTED_IBUS_ENGINE_PATH,
)

IBUS_SETUP_DESKTOP_PATHS = (
    "/usr/share/applications/ibus-setup-mozkey-jp.desktop",
    "/usr/share/applications/ibus-setup-mozkey-on.desktop",
    "/usr/share/applications/ibus-setup-mozkey-off.desktop",
)
EXPECTED_IBUS_SETUP_EXEC = "Exec=/usr/lib/mozkey/mozc_tool --mode=config_dialog"

REQUIRED_PACKAGE_PATHS = (
    REQUIRED_BINARY_PATHS
    + (
        "/usr/share/ibus/component/mozkey.xml",
        "/usr/share/ibus-mozkey/product_icon.png",
        "/usr/share/applications/mozkey-config.desktop",
        "/usr/share/applications/mozkey-dictionary-tool.desktop",
    )
    + IBUS_SETUP_DESKTOP_PATHS
    + ("/usr/share/doc/mozkey/copyright",)
)

ZENZ_RUNTIME_DIR = "/usr/lib/mozkey/ZenzRuntime"
ZENZ_LAUNCHER_PATH = f"{ZENZ_RUNTIME_DIR}/mozc_zenz_launcher"
ZENZ_SCORER_PATH = f"{ZENZ_RUNTIME_DIR}/mozc_zenz_scorer"
ZENZ_GUARD_PATH = f"{ZENZ_RUNTIME_DIR}/mozc_zenz_guard"
ZENZ_LLAMA_SERVER_PATH = f"{ZENZ_RUNTIME_DIR}/llama-server"

REQUIRED_ZENZ_BINARY_PATHS = (
    ZENZ_LAUNCHER_PATH,
    ZENZ_SCORER_PATH,
    ZENZ_GUARD_PATH,
    ZENZ_LLAMA_SERVER_PATH,
)

ZENZ_MODEL_PATH = f"{ZENZ_RUNTIME_DIR}/models/zenz-v3.2-small-Q5_K_M.gguf"

REQUIRED_ZENZ_DOC_PATHS = (
    "/usr/share/doc/mozkey/zenz/Apache-2.0.txt",
    "/usr/share/doc/mozkey/zenz/llama.cpp-MIT.txt",
    "/usr/share/doc/mozkey/zenz/zenz-v3.2-small-gguf.txt",
    "/usr/share/doc/mozkey/zenz/THIRD_PARTY_NOTICES.md",
)

REQUIRED_LLAMA_SERVER_MARKERS = (
    b"gpt2-small-japanese-char",
    b"--mozkey-zenz-dual-liveness-v1",
)

ZENZ_WIRE_MAGIC = 0x315A4E5A  # "ZNZ1"
ZENZ_WIRE_VERSION = 1
ZENZ_WIRE_KIND_REQUEST = 1
ZENZ_WIRE_KIND_RESPONSE = 2
ZENZ_WIRE_STATUS_OK = 0
ZENZ_WIRE_REQUEST_HEADER_STRUCT = struct.Struct("<IHHIIII")
ZENZ_WIRE_RESPONSE_HEADER_STRUCT = struct.Struct("<IHHIIIII")
ZENZ_TEST_PROMPT = "\uee02\uee00テスト\uee01"

REQUIRED_ICON_DIR_PREFIX = "/usr/share/icons/mozkey/"

FORBIDDEN_COLLISION_PATHS = (
    "/usr/lib/mozc",
    "/usr/lib/ibus-mozc",
    "/usr/share/ibus/component/mozc.xml",
    "/usr/share/ibus-mozc",
    "/usr/share/icons/mozc",
)

FORBIDDEN_NEEDED_LIB_PREFIXES = (
    "libcurl",
    "libqt6network",
    "libsoup",
    "libssl",
    "libcrypto",
    "libnghttp2",
)

EXPECTED_IBUS_ENGINE_NAMES = ("mozkey-jp", "mozkey-on", "mozkey-off")

_NEEDED_RE = re.compile(r"\(NEEDED\)\s+Shared library:\s+\[([^\]]+)\]")
_SHA256_LINE_RE = re.compile(r"^\s*([0-9a-fA-F]{64})(?:\s+\*?(.+?))?\s*$")
_HEX64_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_SOCKET_INODE_RE = re.compile(r"^socket:\[(\d+)\]$")
_VERSION_VAR_RE = re.compile(
    r"^\s*(MOZKEY_RELEASE_VERSION_(?:MAJOR|MINOR|PATCH))\s*=\s*(\d+)\s*$",
    re.MULTILINE,
)
_CONTENTS_LINE_RE = re.compile(
    r"^(?P<perms>[bcdflps-][rwxstST-]{9})\s+"
    r"(?P<owner>[^\s/]+/[^\s/]+)\s+"
    r"(?P<size>\S+)\s+"
    r"(?P<date>\d{4}-\d{2}-\d{2})\s+"
    r"(?P<time>\d{2}:\d{2})\s+"
    r"(?P<path>.+)$"
)


class VerificationError(RuntimeError):
    """Raised when a verification check fails."""


def repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def default_zenz_lock_json() -> Path:
    return repo_root() / "src" / "zenz_runtime" / "llama_runtime.lock.json"


def run_cmd(
    cmd: list[str],
    *,
    env: dict[str, str] | None = None,
    timeout: int = 60,
    user: int | None = None,
    group: int | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        env=env,
        timeout=timeout,
        user=user,
        group=group,
        check=False,
    )


def parse_mozkey_version(version_bzl_path: Path) -> str:
    if not version_bzl_path.is_file():
        raise VerificationError(f"version.bzl not found: {version_bzl_path}")
    text = version_bzl_path.read_text(encoding="utf-8")
    values = dict(_VERSION_VAR_RE.findall(text))
    missing = [
        key
        for key in (
            "MOZKEY_RELEASE_VERSION_MAJOR",
            "MOZKEY_RELEASE_VERSION_MINOR",
            "MOZKEY_RELEASE_VERSION_PATCH",
        )
        if key not in values
    ]
    if missing:
        raise VerificationError(
            f"Missing version constants in {version_bzl_path}: {', '.join(missing)}"
        )
    return (
        f"{values['MOZKEY_RELEASE_VERSION_MAJOR']}."
        f"{values['MOZKEY_RELEASE_VERSION_MINOR']}."
        f"{values['MOZKEY_RELEASE_VERSION_PATCH']}"
    )


def parse_zenz_model_sha256(lock_json_path: Path) -> str:
    if not lock_json_path.is_file():
        raise VerificationError(f"llama_runtime.lock.json not found: {lock_json_path}")
    try:
        data = json.loads(lock_json_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise VerificationError(
            f"Malformed JSON in {lock_json_path}: {exc}"
        ) from exc
    model = data.get("model") if isinstance(data, dict) else None
    sha256_value = model.get("sha256") if isinstance(model, dict) else None
    if not isinstance(sha256_value, str) or not _HEX64_RE.match(sha256_value.strip()):
        raise VerificationError(
            f"Missing or invalid model.sha256 in {lock_json_path}: {sha256_value!r}"
        )
    return sha256_value.strip().lower()


def extract_upstream_version(deb_version: str) -> str:
    version = deb_version.strip()
    if ":" in version:
        version = version.split(":", 1)[1]
    if "-" in version:
        version = version.rsplit("-", 1)[0]
    return version


def verify_version_matches(deb_version: str, expected_version: str) -> None:
    upstream = extract_upstream_version(deb_version)
    if upstream == expected_version:
        return
    if upstream.startswith(f"{expected_version}+") or upstream.startswith(
        f"{expected_version}~"
    ):
        return
    raise VerificationError(
        f"Package version {deb_version!r} (upstream {upstream!r}) "
        f"does not match expected version {expected_version!r}"
    )


def compute_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def verify_sha256_file(deb_path: Path, sha256_path: Path) -> None:
    if not sha256_path.is_file():
        raise VerificationError(f"SHA-256 file not found: {sha256_path}")
    lines = [
        line.strip()
        for line in sha256_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    if not lines:
        raise VerificationError(f"SHA-256 file is empty: {sha256_path}")

    matched_entry: tuple[str, str | None] | None = None
    for line in lines:
        match = _SHA256_LINE_RE.match(line)
        if not match:
            raise VerificationError(f"Invalid SHA-256 line in {sha256_path}: {line!r}")
        expected_hex, recorded_name = match.group(1).lower(), match.group(2)
        if recorded_name is None or Path(recorded_name).name == deb_path.name:
            matched_entry = (expected_hex, recorded_name)
            break

    if matched_entry is None:
        raise VerificationError(
            f"SHA-256 file {sha256_path} does not contain an entry for {deb_path.name}"
        )

    actual_hex = compute_sha256(deb_path)
    expected_hex = matched_entry[0]
    if actual_hex != expected_hex:
        raise VerificationError(
            f"SHA-256 mismatch for {deb_path.name}: expected {expected_hex}, got {actual_hex}"
        )


def normalize_deb_member_path(raw_path: str) -> str:
    path = raw_path.split(" -> ", 1)[0].split(" link to ", 1)[0].strip()
    if path.startswith("./"):
        path = path[1:]
    elif path == ".":
        path = "/"
    if len(path) > 1 and path.endswith("/"):
        path = path.rstrip("/")
    return path


def parse_dpkg_contents(contents_output: str) -> list[dict[str, str]]:
    entries: list[dict[str, str]] = []
    for raw_line in contents_output.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        match = _CONTENTS_LINE_RE.match(line)
        if not match:
            raise VerificationError(f"Unparseable dpkg-deb --contents line: {line!r}")
        entries.append(
            {
                "perms": match.group("perms"),
                "owner": match.group("owner"),
                "path": normalize_deb_member_path(match.group("path")),
            }
        )
    return entries


def check_contents_entries(
    entries: list[dict[str, str]],
    *,
    require_zenz: bool = False,
) -> None:
    if not entries:
        raise VerificationError("Package archive contains no entries")

    entry_by_path: dict[str, dict[str, str]] = {}
    file_paths: set[str] = set()

    for entry in entries:
        perms = entry["perms"]
        owner = entry["owner"]
        path = entry["path"]
        entry_by_path[path] = entry
        if perms[0] in ("-", "l"):
            file_paths.add(path)

        if owner != "root/root":
            raise VerificationError(f"Non-root ownership in package: {path} ({owner})")

        if perms[3] in ("s", "S") or perms[6] in ("s", "S"):
            raise VerificationError(f"SUID/SGID bit set in package: {path} ({perms})")

        if perms[0] != "l" and perms[8] == "w":
            raise VerificationError(f"World-writable path in package: {path} ({perms})")

        for forbidden in FORBIDDEN_COLLISION_PATHS:
            if path == forbidden or path.startswith(forbidden + "/"):
                raise VerificationError(
                    f"Forbidden ibus-mozc collision path in package: {path}"
                )

    missing_paths = [p for p in REQUIRED_PACKAGE_PATHS if p not in file_paths]
    if missing_paths:
        raise VerificationError(
            "Missing required files in package: " + ", ".join(missing_paths)
        )

    if not any(p.startswith(REQUIRED_ICON_DIR_PREFIX) for p in file_paths):
        raise VerificationError(
            f"No icon files found under {REQUIRED_ICON_DIR_PREFIX}"
        )

    if require_zenz:
        for zenz_bin in REQUIRED_ZENZ_BINARY_PATHS:
            entry = entry_by_path.get(zenz_bin)
            if entry is None:
                raise VerificationError(f"Missing required Zenz binary in package: {zenz_bin}")
            perms = entry["perms"]
            if perms[0] != "-":
                raise VerificationError(
                    f"Zenz binary must be a regular file (no symlinks): {zenz_bin} ({perms})"
                )
            if perms != "-rwxr-xr-x":
                raise VerificationError(
                    f"Zenz binary must have 0755 permissions: {zenz_bin} ({perms})"
                )

        model_entry = entry_by_path.get(ZENZ_MODEL_PATH)
        if model_entry is None:
            raise VerificationError(f"Missing required Zenz model in package: {ZENZ_MODEL_PATH}")
        if model_entry["perms"] != "-rw-r--r--":
            raise VerificationError(
                f"Zenz model must be a regular 0644 file: {ZENZ_MODEL_PATH} ({model_entry['perms']})"
            )

        missing_docs = [p for p in REQUIRED_ZENZ_DOC_PATHS if p not in entry_by_path]
        if missing_docs:
            raise VerificationError(
                "Missing required Zenz license docs in package: " + ", ".join(missing_docs)
            )
        for doc_path in REQUIRED_ZENZ_DOC_PATHS:
            doc_perms = entry_by_path[doc_path]["perms"]
            if doc_perms != "-rw-r--r--":
                raise VerificationError(
                    f"Zenz license doc must be a regular 0644 file: {doc_path} ({doc_perms})"
                )


def validate_mozkey_xml_text(xml_text: str, source_label: str = "mozkey.xml") -> None:
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as exc:
        raise VerificationError(f"Malformed XML in {source_label}: {exc}") from exc

    if root.tag != "component":
        raise VerificationError(
            f"Expected <component> root in {source_label}, got <{root.tag}>"
        )

    name_elem = root.find("name")
    if name_elem is None or (name_elem.text or "").strip() != EXPECTED_COMPONENT_NAME:
        actual = None if name_elem is None else (name_elem.text or "").strip()
        raise VerificationError(
            f"Unexpected <name> in {source_label}: expected {EXPECTED_COMPONENT_NAME!r}, got {actual!r}"
        )

    exec_elem = root.find("exec")
    exec_text = "" if exec_elem is None else (exec_elem.text or "").strip()
    if EXPECTED_IBUS_ENGINE_PATH not in exec_text:
        raise VerificationError(
            f"<exec> in {source_label} must reference {EXPECTED_IBUS_ENGINE_PATH}, got {exec_text!r}"
        )

    engines_elem = root.find("engines")
    if engines_elem is None:
        raise VerificationError(f"Missing <engines> element in {source_label}")

    engines_exec = (engines_elem.attrib.get("exec") or "").strip()
    has_child_engines = engines_elem.find("engine") is not None
    if not has_child_engines and EXPECTED_IBUS_ENGINE_PATH not in engines_exec:
        raise VerificationError(
            f"<engines> in {source_label} must either define <engine> elements or "
            f"reference {EXPECTED_IBUS_ENGINE_PATH} via exec attribute, got {engines_exec!r}"
        )


def validate_mozkey_xml_file(xml_path: Path) -> None:
    if not xml_path.is_file():
        raise VerificationError(f"mozkey.xml not found: {xml_path}")
    validate_mozkey_xml_text(xml_path.read_text(encoding="utf-8"), str(xml_path))


def validate_ibus_setup_desktop_text(
    desktop_text: str, source_label: str = "ibus-setup-mozkey.desktop"
) -> None:
    lines = [line.strip() for line in desktop_text.splitlines()]
    if "[Desktop Entry]" not in lines:
        raise VerificationError(
            f"Missing [Desktop Entry] header in {source_label}"
        )
    if EXPECTED_IBUS_SETUP_EXEC not in lines:
        raise VerificationError(
            f"Missing required {EXPECTED_IBUS_SETUP_EXEC!r} entry in {source_label}"
        )
    if "NoDisplay=true" not in lines:
        raise VerificationError(
            f"Missing required 'NoDisplay=true' entry in {source_label}"
        )


def validate_ibus_setup_desktop_files(root_dir: Path = Path("/")) -> None:
    for rel_path in IBUS_SETUP_DESKTOP_PATHS:
        desktop_path = root_dir / rel_path.lstrip("/")
        if not desktop_path.is_file() or desktop_path.is_symlink():
            raise VerificationError(
                f"IBus setup desktop file missing or symlink: {desktop_path}"
            )
        validate_ibus_setup_desktop_text(
            desktop_path.read_text(encoding="utf-8"), str(desktop_path)
        )


def is_elf_binary(path: Path) -> bool:
    with path.open("rb") as handle:
        return handle.read(4) == b"\x7fELF"


def parse_readelf_needed(readelf_output: str) -> list[str]:
    return _NEEDED_RE.findall(readelf_output)


def find_forbidden_needed_libs(needed_libs: list[str]) -> list[str]:
    violations: list[str] = []
    for lib in needed_libs:
        lower = lib.lower()
        if any(lower.startswith(prefix) for prefix in FORBIDDEN_NEEDED_LIB_PREFIXES):
            violations.append(lib)
    return sorted(set(violations))


def check_elf_dt_needed(binary_path: Path) -> list[str]:
    proc = run_cmd(["readelf", "-d", str(binary_path)])
    if proc.returncode != 0:
        raise VerificationError(
            f"readelf -d failed for {binary_path}: {proc.stderr.strip()}"
        )
    needed = parse_readelf_needed(proc.stdout)
    forbidden = find_forbidden_needed_libs(needed)
    if forbidden:
        raise VerificationError(
            f"Forbidden network library linked in {binary_path}: {', '.join(forbidden)}"
        )
    return needed


def check_llama_server_markers(binary_path: Path) -> None:
    if not binary_path.is_file():
        raise VerificationError(f"llama-server binary not found: {binary_path}")
    data = binary_path.read_bytes()
    missing = [
        marker.decode("ascii")
        for marker in REQUIRED_LLAMA_SERVER_MARKERS
        if marker not in data
    ]
    if missing:
        raise VerificationError(
            f"llama-server missing required patch markers ({binary_path}): {', '.join(missing)}"
        )


def verify_zenz_model_file(
    model_path: Path,
    *,
    lock_json_path: Path,
    skip_hash: bool = False,
) -> None:
    if not model_path.is_file() or model_path.is_symlink():
        raise VerificationError(f"Zenz GGUF model missing or symlink: {model_path}")
    if skip_hash:
        return
    expected_sha = parse_zenz_model_sha256(lock_json_path)
    actual_sha = compute_sha256(model_path)
    if actual_sha != expected_sha:
        raise VerificationError(
            f"Zenz model SHA-256 mismatch for {model_path.name}: "
            f"expected {expected_sha}, got {actual_sha}"
        )


def check_no_network_strings(binary_paths: list[Path], script_path: Path) -> None:
    if not script_path.is_file():
        raise VerificationError(f"check_no_network_strings.py not found: {script_path}")
    proc = run_cmd([sys.executable, str(script_path), *[str(p) for p in binary_paths]])
    if proc.returncode != 0:
        details = (proc.stderr or proc.stdout).strip()
        raise VerificationError(
            f"check_no_network_strings.py failed (rc={proc.returncode}): {details}"
        )


def check_extracted_permissions(root_dir: Path) -> None:
    for path in root_dir.rglob("*"):
        if path.is_symlink():
            continue
        mode = path.lstat().st_mode
        rel = "/" + path.relative_to(root_dir).as_posix()
        if mode & (stat.S_ISUID | stat.S_ISGID):
            raise VerificationError(
                f"SUID/SGID bit set on extracted path: {rel} ({oct(stat.S_IMODE(mode))})"
            )
        if mode & stat.S_IWOTH:
            raise VerificationError(
                f"World-writable extracted path: {rel} ({oct(stat.S_IMODE(mode))})"
            )


def verify_package_mode(
    deb_path: Path,
    *,
    sha256_path: Path | None,
    expected_version: str,
    no_network_strings_script: Path,
    require_elf: bool,
    require_zenz: bool = False,
    zenz_lock_json: Path | None = None,
    skip_zenz_model_hash: bool = False,
) -> None:
    if not deb_path.is_file():
        raise VerificationError(f".deb package not found: {deb_path}")

    lock_json_path = zenz_lock_json if zenz_lock_json is not None else default_zenz_lock_json()

    if sha256_path is not None:
        verify_sha256_file(deb_path, sha256_path)
        print(f"[OK] SHA-256 verified: {sha256_path.name}")

    info_proc = run_cmd(["dpkg-deb", "--info", str(deb_path)])
    if info_proc.returncode != 0:
        raise VerificationError(
            f"dpkg-deb --info failed for {deb_path}: {info_proc.stderr.strip()}"
        )

    pkg_proc = run_cmd(["dpkg-deb", "-f", str(deb_path), "Package"])
    ver_proc = run_cmd(["dpkg-deb", "-f", str(deb_path), "Version"])
    if pkg_proc.returncode != 0 or ver_proc.returncode != 0:
        raise VerificationError("Failed to read Package/Version fields via dpkg-deb -f")

    pkg_name = pkg_proc.stdout.strip()
    deb_version = ver_proc.stdout.strip()
    if pkg_name != EXPECTED_PACKAGE_NAME:
        raise VerificationError(
            f"Unexpected Package name: expected {EXPECTED_PACKAGE_NAME!r}, got {pkg_name!r}"
        )
    verify_version_matches(deb_version, expected_version)
    print(f"[OK] Package metadata: {pkg_name} {deb_version}")

    contents_proc = run_cmd(["dpkg-deb", "--contents", str(deb_path)])
    if contents_proc.returncode != 0:
        raise VerificationError(
            f"dpkg-deb --contents failed for {deb_path}: {contents_proc.stderr.strip()}"
        )
    entries = parse_dpkg_contents(contents_proc.stdout)
    check_contents_entries(entries, require_zenz=require_zenz)
    print(f"[OK] Archive contents verified ({len(entries)} entries, zero ibus-mozc collisions)")

    with tempfile.TemporaryDirectory(prefix="mozkey-verify-deb-") as tmp:
        extract_dir = Path(tmp) / "root"
        extract_dir.mkdir()
        extract_proc = run_cmd(["dpkg-deb", "-x", str(deb_path), str(extract_dir)])
        if extract_proc.returncode != 0:
            raise VerificationError(
                f"dpkg-deb -x failed for {deb_path}: {extract_proc.stderr.strip()}"
            )

        check_extracted_permissions(extract_dir)

        xml_path = extract_dir / "usr/share/ibus/component/mozkey.xml"
        validate_mozkey_xml_file(xml_path)
        print("[OK] mozkey.xml validated")

        validate_ibus_setup_desktop_files(extract_dir)
        print("[OK] ibus-setup-mozkey-*.desktop files validated")

        if require_zenz:
            extracted_model = extract_dir / ZENZ_MODEL_PATH.lstrip("/")
            verify_zenz_model_file(
                extracted_model,
                lock_json_path=lock_json_path,
                skip_hash=skip_zenz_model_hash,
            )
            if skip_zenz_model_hash:
                print("[SKIP] Zenz model SHA-256 check skipped (--skip-zenz-model-hash)")
            else:
                print(f"[OK] Zenz model SHA-256 verified: {extracted_model.name}")

        target_binary_paths = list(REQUIRED_BINARY_PATHS)
        if require_zenz:
            target_binary_paths.extend(REQUIRED_ZENZ_BINARY_PATHS)

        extracted_binaries = [extract_dir / p.lstrip("/") for p in target_binary_paths]
        elf_binaries = [p for p in extracted_binaries if is_elf_binary(p)]
        if require_elf and len(elf_binaries) != len(extracted_binaries):
            non_elf = [
                str(p.relative_to(extract_dir))
                for p in extracted_binaries
                if p not in elf_binaries
            ]
            raise VerificationError(
                f"Expected real ELF binaries (--require-elf), non-ELF found: {', '.join(non_elf)}"
            )

        if elf_binaries:
            for binary in elf_binaries:
                check_elf_dt_needed(binary)
            print(f"[OK] ELF DT_NEEDED offline check passed ({len(elf_binaries)} binaries)")
            if require_zenz:
                extracted_llama = extract_dir / ZENZ_LLAMA_SERVER_PATH.lstrip("/")
                if is_elf_binary(extracted_llama):
                    check_llama_server_markers(extracted_llama)
                    print("[OK] llama-server patch markers verified")
            check_no_network_strings(elf_binaries, no_network_strings_script)
            print("[OK] check_no_network_strings.py passed")
        else:
            print("[SKIP] ELF checks skipped (non-ELF fixtures without --require-elf)")


def encode_zenz_request(
    prompt: str,
    *,
    generation: int = 1,
    timeout_msec: int = 30000,
    max_output_chars: int = 32,
) -> bytes:
    prompt_bytes = prompt.encode("utf-8")
    header = ZENZ_WIRE_REQUEST_HEADER_STRUCT.pack(
        ZENZ_WIRE_MAGIC,
        ZENZ_WIRE_VERSION,
        ZENZ_WIRE_KIND_REQUEST,
        generation,
        timeout_msec,
        max_output_chars,
        len(prompt_bytes),
    )
    return header + prompt_bytes


def decode_zenz_response_header(header_bytes: bytes) -> dict[str, int]:
    if len(header_bytes) != ZENZ_WIRE_RESPONSE_HEADER_STRUCT.size:
        raise VerificationError(
            f"Invalid ZNZ1 response header length: expected "
            f"{ZENZ_WIRE_RESPONSE_HEADER_STRUCT.size}, got {len(header_bytes)}"
        )
    (
        magic,
        version,
        kind,
        generation,
        status,
        latency_msec,
        value_size,
        debug_size,
    ) = ZENZ_WIRE_RESPONSE_HEADER_STRUCT.unpack(header_bytes)
    return {
        "magic": magic,
        "version": version,
        "kind": kind,
        "generation": generation,
        "status": status,
        "latency_msec": latency_msec,
        "value_size": value_size,
        "debug_size": debug_size,
    }


def decode_zenz_response(
    raw_bytes: bytes,
    *,
    expected_generation: int,
) -> dict[str, object]:
    header_size = ZENZ_WIRE_RESPONSE_HEADER_STRUCT.size
    if len(raw_bytes) < header_size:
        raise VerificationError(
            f"Truncated ZNZ1 response: expected at least {header_size} bytes, got {len(raw_bytes)}"
        )
    header = decode_zenz_response_header(raw_bytes[:header_size])
    if header["magic"] != ZENZ_WIRE_MAGIC:
        raise VerificationError(
            f"Invalid ZNZ1 response magic: expected 0x{ZENZ_WIRE_MAGIC:08X}, "
            f"got 0x{header['magic']:08X}"
        )
    if header["version"] != ZENZ_WIRE_VERSION:
        raise VerificationError(
            f"Unexpected ZNZ1 response version: expected {ZENZ_WIRE_VERSION}, "
            f"got {header['version']}"
        )
    if header["kind"] != ZENZ_WIRE_KIND_RESPONSE:
        raise VerificationError(
            f"Unexpected ZNZ1 response kind: expected {ZENZ_WIRE_KIND_RESPONSE}, "
            f"got {header['kind']}"
        )
    if header["generation"] != expected_generation:
        raise VerificationError(
            f"ZNZ1 response generation mismatch: expected {expected_generation}, "
            f"got {header['generation']}"
        )

    value_size = header["value_size"]
    debug_size = header["debug_size"]
    expected_total = header_size + value_size + debug_size
    if len(raw_bytes) < expected_total:
        raise VerificationError(
            f"Truncated ZNZ1 response payload: expected {expected_total} bytes, got {len(raw_bytes)}"
        )

    value_bytes = raw_bytes[header_size : header_size + value_size]
    debug_bytes = raw_bytes[header_size + value_size : expected_total]
    try:
        value = value_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise VerificationError(f"Invalid UTF-8 in ZNZ1 response value: {exc}") from exc
    debug = debug_bytes.decode("utf-8", errors="replace")

    if header["status"] != ZENZ_WIRE_STATUS_OK:
        raise VerificationError(
            f"ZNZ1 inference failed with status={header['status']} "
            f"(latency_msec={header['latency_msec']}, debug={debug!r})"
        )

    return {
        "generation": header["generation"],
        "status": header["status"],
        "latency_msec": header["latency_msec"],
        "value": value,
        "debug": debug,
    }


def _recv_exact(sock: socket.socket, size: int) -> bytes:
    chunks: list[bytes] = []
    remaining = size
    while remaining > 0:
        chunk = sock.recv(remaining)
        if not chunk:
            raise VerificationError(
                f"Unexpected EOF while reading {size} bytes from Zenz scorer socket "
                f"({size - remaining} bytes received)"
            )
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def send_zenz_inference_request(
    socket_path: Path,
    prompt: str = ZENZ_TEST_PROMPT,
    *,
    generation: int = 1,
    timeout_msec: int = 30000,
    max_output_chars: int = 32,
) -> dict[str, object]:
    payload = encode_zenz_request(
        prompt,
        generation=generation,
        timeout_msec=timeout_msec,
        max_output_chars=max_output_chars,
    )
    sock_timeout = (timeout_msec / 1000.0) + 10.0
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(sock_timeout)
        sock.connect(str(socket_path))
        sock.sendall(payload)
        header_bytes = _recv_exact(sock, ZENZ_WIRE_RESPONSE_HEADER_STRUCT.size)
        header = decode_zenz_response_header(header_bytes)
        body_size = header["value_size"] + header["debug_size"]
        body_bytes = _recv_exact(sock, body_size) if body_size > 0 else b""
    return decode_zenz_response(header_bytes + body_bytes, expected_generation=generation)


def parse_proc_net_tcp(content: str, *, ipv6: bool = False) -> list[dict[str, object]]:
    entries: list[dict[str, object]] = []
    expected_ip_len = 32 if ipv6 else 8
    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("sl "):
            continue
        parts = line.split()
        if len(parts) < 10:
            continue
        local_addr = parts[1]
        rem_addr = parts[2]
        state = parts[3].upper()
        inode = parts[9]
        if ":" not in local_addr or ":" not in rem_addr:
            continue
        local_ip_hex, local_port_hex = local_addr.split(":", 1)
        rem_ip_hex, rem_port_hex = rem_addr.split(":", 1)
        if len(local_ip_hex) != expected_ip_len or len(rem_ip_hex) != expected_ip_len:
            continue
        entries.append(
            {
                "local_ip_hex": local_ip_hex.upper(),
                "local_port": int(local_port_hex, 16),
                "rem_ip_hex": rem_ip_hex.upper(),
                "rem_port": int(rem_port_hex, 16),
                "state": state,
                "inode": inode,
                "ipv6": ipv6,
            }
        )
    return entries


def is_loopback_hex_ip(hex_ip: str, *, ipv6: bool = False) -> bool:
    normalized = hex_ip.upper()
    if not ipv6:
        return normalized == "0100007F"
    return normalized in (
        "00000000000000000000000001000000",  # ::1
        "0000000000000000FFFF00000100007F",  # ::ffff:127.0.0.1
    )


def audit_zenz_tcp_sockets(
    tcp_entries: list[dict[str, object]],
    *,
    llama_inodes: set[str],
    all_zenz_inodes: set[str],
) -> list[int]:
    llama_listen_ports: list[int] = []

    for entry in tcp_entries:
        inode = str(entry["inode"])
        if inode not in all_zenz_inodes:
            continue
        ipv6 = bool(entry["ipv6"])
        local_ip = str(entry["local_ip_hex"]).upper()
        local_port = int(entry["local_port"])
        rem_ip = str(entry["rem_ip_hex"]).upper()
        rem_port = int(entry["rem_port"])
        state = str(entry["state"]).upper()
        zero_ip = "0" * (32 if ipv6 else 8)

        if not is_loopback_hex_ip(local_ip, ipv6=ipv6):
            raise VerificationError(
                f"Zenz process socket bound to non-loopback address: "
                f"local={local_ip}:{local_port} state={state} ipv6={ipv6}"
            )

        if rem_port != 0 or rem_ip != zero_ip:
            if not is_loopback_hex_ip(rem_ip, ipv6=ipv6):
                raise VerificationError(
                    f"Zenz process socket connected to non-loopback address: "
                    f"remote={rem_ip}:{rem_port} state={state} ipv6={ipv6}"
                )

        if inode in llama_inodes and state == "0A":
            if ipv6 or local_ip != "0100007F":
                raise VerificationError(
                    f"llama-server LISTEN socket must bind strictly to 127.0.0.1: "
                    f"got {local_ip}:{local_port} (ipv6={ipv6})"
                )
            if local_port <= 0 or local_port == 18080:
                raise VerificationError(
                    f"llama-server LISTEN socket must use a non-zero ephemeral port "
                    f"(not 18080): got {local_port}"
                )
            llama_listen_ports.append(local_port)

    if not llama_listen_ports:
        raise VerificationError(
            "No valid 127.0.0.1 LISTEN socket found for llama-server"
        )
    return sorted(set(llama_listen_ports))


_PROC_COLLECT_SCRIPT = r"""
import json, os, re, sys
from pathlib import Path

root_pid = int(sys.argv[1])
scorer_path, guard_path, llama_path = sys.argv[2], sys.argv[3], sys.argv[4]
target_exes = {scorer_path, guard_path, llama_path}
socket_re = re.compile(r"^socket:\[(\d+)\]$")

ppid_map = {}
exe_map = {}
for entry in Path("/proc").iterdir():
    if not entry.name.isdigit():
        continue
    pid = int(entry.name)
    try:
        status_text = (entry / "status").read_text(encoding="utf-8", errors="ignore")
    except OSError:
        continue
    for line in status_text.splitlines():
        if line.startswith("PPid:"):
            try:
                ppid_map[pid] = int(line.split(":", 1)[1].strip())
            except ValueError:
                pass
            break
    try:
        exe_map[pid] = os.readlink(entry / "exe")
    except OSError:
        continue

def is_descendant(pid):
    current = pid
    seen = set()
    while current > 1 and current not in seen:
        if current == root_pid:
            return True
        seen.add(current)
        current = ppid_map.get(current, 0)
    return False

matched_pids = {}
for pid, exe in exe_map.items():
    if exe in target_exes and is_descendant(pid):
        matched_pids[pid] = exe

if not any(exe == llama_path for exe in matched_pids.values()):
    for pid, exe in exe_map.items():
        if exe in target_exes:
            matched_pids[pid] = exe

llama_inodes = set()
all_zenz_inodes = set()
for pid, exe in matched_pids.items():
    fd_dir = Path("/proc") / str(pid) / "fd"
    try:
        fds = list(fd_dir.iterdir())
    except OSError:
        continue
    for fd_link in fds:
        try:
            target = os.readlink(fd_link)
        except OSError:
            continue
        match = socket_re.match(target)
        if not match:
            continue
        inode = match.group(1)
        all_zenz_inodes.add(inode)
        if exe == llama_path:
            llama_inodes.add(inode)

print(json.dumps({
    "matched_pids": {str(k): v for k, v in matched_pids.items()},
    "llama_inodes": sorted(llama_inodes),
    "all_zenz_inodes": sorted(all_zenz_inodes),
}))
"""

_PROC_SURVIVING_SCRIPT = r"""
import json, os, sys
from pathlib import Path

tracked = json.loads(sys.argv[1])
surviving = {}

for pid_str, expected_exe in tracked.items():
    proc_dir = Path("/proc") / pid_str
    if not proc_dir.exists():
        continue
    try:
        if os.readlink(proc_dir / "exe") == expected_exe:
            surviving[pid_str] = expected_exe
        continue
    except (FileNotFoundError, ProcessLookupError):
        continue
    except PermissionError:
        pass
    except OSError:
        if not proc_dir.exists():
            continue

    expected_name = Path(expected_exe).name
    try:
        raw_cmdline = (proc_dir / "cmdline").read_bytes()
    except (FileNotFoundError, ProcessLookupError):
        continue
    except OSError:
        raw_cmdline = b""

    if raw_cmdline:
        argv0 = raw_cmdline.split(b"\x00", 1)[0].decode("utf-8", errors="ignore")
        if argv0 == expected_exe or Path(argv0).name == expected_name:
            surviving[pid_str] = expected_exe
        continue

    try:
        stat_text = (proc_dir / "stat").read_text(encoding="utf-8", errors="ignore")
    except (FileNotFoundError, ProcessLookupError):
        continue
    except PermissionError:
        surviving[pid_str] = expected_exe
        continue
    except OSError:
        continue

    lparen = stat_text.find("(")
    rparen = stat_text.rfind(")")
    if lparen != -1 and rparen > lparen:
        comm = stat_text[lparen + 1 : rparen]
        rest = stat_text[rparen + 1 :].lstrip()
        state = rest[:1]
        if state != "Z" and comm == expected_name[:15]:
            surviving[pid_str] = expected_exe

print(json.dumps(surviving))
"""


def _collect_zenz_processes_and_inodes(
    root_pid: int,
    uid: int | None = None,
    gid: int | None = None,
) -> tuple[dict[int, str], set[str], set[str]]:
    # Without CAP_SYS_PTRACE (e.g. root in containers), reading /proc/<pid>/{exe,fd}
    # for another UID fails with EACCES; scan from a helper running as that UID.
    if uid is not None and os.geteuid() != uid:
        proc = subprocess.run(
            [
                sys.executable,
                "-c",
                _PROC_COLLECT_SCRIPT,
                str(root_pid),
                ZENZ_SCORER_PATH,
                ZENZ_GUARD_PATH,
                ZENZ_LLAMA_SERVER_PATH,
            ],
            capture_output=True,
            text=True,
            timeout=15,
            user=uid,
            group=gid,
            check=False,
        )
        if proc.returncode != 0:
            raise VerificationError(
                f"Failed to inspect Zenz processes as uid={uid} (rc={proc.returncode}): "
                f"{(proc.stderr or proc.stdout).strip()}"
            )
        try:
            data = json.loads(proc.stdout)
            matched_pids = {int(pid): str(exe) for pid, exe in data["matched_pids"].items()}
            llama_inodes = {str(inode) for inode in data["llama_inodes"]}
            all_zenz_inodes = {str(inode) for inode in data["all_zenz_inodes"]}
        except (json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
            raise VerificationError(
                f"Invalid JSON from Zenz process inspection helper: {exc}"
            ) from exc
        return matched_pids, llama_inodes, all_zenz_inodes

    target_exes = {ZENZ_SCORER_PATH, ZENZ_GUARD_PATH, ZENZ_LLAMA_SERVER_PATH}
    ppid_map: dict[int, int] = {}
    exe_map: dict[int, str] = {}

    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        try:
            status_text = (entry / "status").read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        for line in status_text.splitlines():
            if line.startswith("PPid:"):
                try:
                    ppid_map[pid] = int(line.split(":", 1)[1].strip())
                except ValueError:
                    pass
                break
        try:
            exe_map[pid] = os.readlink(entry / "exe")
        except OSError:
            continue

    def is_descendant(pid: int) -> bool:
        current = pid
        seen: set[int] = set()
        while current > 1 and current not in seen:
            if current == root_pid:
                return True
            seen.add(current)
            current = ppid_map.get(current, 0)
        return False

    matched_pids: dict[int, str] = {}
    for pid, exe in exe_map.items():
        if exe in target_exes and is_descendant(pid):
            matched_pids[pid] = exe

    # Also match by executable path if a child reparented briefly during startup.
    if not any(exe == ZENZ_LLAMA_SERVER_PATH for exe in matched_pids.values()):
        for pid, exe in exe_map.items():
            if exe in target_exes:
                matched_pids[pid] = exe

    llama_inodes: set[str] = set()
    all_zenz_inodes: set[str] = set()
    for pid, exe in matched_pids.items():
        fd_dir = Path("/proc") / str(pid) / "fd"
        try:
            fds = list(fd_dir.iterdir())
        except OSError:
            continue
        for fd_link in fds:
            try:
                target = os.readlink(fd_link)
            except OSError:
                continue
            match = _SOCKET_INODE_RE.match(target)
            if not match:
                continue
            inode = match.group(1)
            all_zenz_inodes.add(inode)
            if exe == ZENZ_LLAMA_SERVER_PATH:
                llama_inodes.add(inode)

    return matched_pids, llama_inodes, all_zenz_inodes


def _pid_matches_exe(pid: int, expected_exe: str) -> bool:
    proc_dir = Path("/proc") / str(pid)
    if not proc_dir.exists():
        return False
    try:
        return os.readlink(proc_dir / "exe") == expected_exe
    except (FileNotFoundError, ProcessLookupError):
        return False
    except PermissionError:
        pass
    except OSError:
        if not proc_dir.exists():
            return False

    expected_name = Path(expected_exe).name
    try:
        raw_cmdline = (proc_dir / "cmdline").read_bytes()
    except (FileNotFoundError, ProcessLookupError):
        return False
    except OSError:
        raw_cmdline = b""

    if raw_cmdline:
        argv0 = raw_cmdline.split(b"\x00", 1)[0].decode("utf-8", errors="ignore")
        return argv0 == expected_exe or Path(argv0).name == expected_name

    try:
        stat_text = (proc_dir / "stat").read_text(encoding="utf-8", errors="ignore")
    except (FileNotFoundError, ProcessLookupError):
        return False
    except PermissionError:
        # Fail closed when procfs denies inspection so orphans are not missed.
        return True
    except OSError:
        return False

    lparen = stat_text.find("(")
    rparen = stat_text.rfind(")")
    if lparen != -1 and rparen > lparen:
        comm = stat_text[lparen + 1 : rparen]
        rest = stat_text[rparen + 1 :].lstrip()
        state = rest[:1]
        return state != "Z" and comm == expected_name[:15]
    return False


def _find_surviving_zenz_pids(
    tracked_pids: dict[int, str],
    uid: int | None = None,
    gid: int | None = None,
) -> dict[int, str]:
    if not tracked_pids:
        return {}
    if uid is not None and os.geteuid() != uid:
        payload = json.dumps({str(pid): exe for pid, exe in tracked_pids.items()})
        proc = subprocess.run(
            [sys.executable, "-c", _PROC_SURVIVING_SCRIPT, payload],
            capture_output=True,
            text=True,
            timeout=15,
            user=uid,
            group=gid,
            check=False,
        )
        if proc.returncode != 0:
            raise VerificationError(
                f"Failed to check surviving Zenz processes as uid={uid} "
                f"(rc={proc.returncode}): {(proc.stderr or proc.stdout).strip()}"
            )
        try:
            data = json.loads(proc.stdout)
            return {int(pid): str(exe) for pid, exe in data.items()}
        except (json.JSONDecodeError, TypeError, ValueError) as exc:
            raise VerificationError(
                f"Invalid JSON from Zenz teardown helper: {exc}"
            ) from exc

    return {
        pid: exe
        for pid, exe in tracked_pids.items()
        if _pid_matches_exe(pid, exe)
    }


def _smoke_test_zenz_runtime(
    env: dict[str, str],
    uid: int | None,
    gid: int | None,
) -> None:
    runtime_dir = Path(env["XDG_RUNTIME_DIR"])
    socket_path = runtime_dir / "mozkey-zenz" / "scorer.sock"

    helper_script = (
        "import os, signal, subprocess, sys\n"
        "launcher = sys.argv[1]\n"
        "child = subprocess.Popen([launcher, str(os.getpid())])\n"
        "print(child.pid, flush=True)\n"
        "def _handle_term(_signum, _frame):\n"
        "    try:\n"
        "        child.terminate()\n"
        "    except OSError:\n"
        "        pass\n"
        "    try:\n"
        "        child.wait(timeout=5)\n"
        "    except Exception:\n"
        "        try:\n"
        "            child.kill()\n"
        "        except OSError:\n"
        "            pass\n"
        "    sys.exit(0)\n"
        "signal.signal(signal.SIGTERM, _handle_term)\n"
        "signal.signal(signal.SIGINT, _handle_term)\n"
        "sys.exit(child.wait())\n"
    )

    helper_proc = subprocess.Popen(
        [sys.executable, "-c", helper_script, ZENZ_LAUNCHER_PATH],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
        user=uid,
        group=gid,
    )

    tracked_pids: dict[int, str] = {}
    try:
        if helper_proc.stdout is None:
            raise VerificationError("Failed to capture Zenz launcher helper stdout")
        pid_line = helper_proc.stdout.readline().strip()
        if not pid_line.isdigit():
            _, stderr = helper_proc.communicate(timeout=5)
            raise VerificationError(
                f"Zenz launcher helper failed to start scorer (stdout={pid_line!r}, "
                f"stderr={stderr.strip()!r})"
            )
        scorer_pid = int(pid_line)
        tracked_pids[scorer_pid] = ZENZ_SCORER_PATH

        deadline = time.monotonic() + 120.0
        socket_ready = False
        while time.monotonic() < deadline:
            rc = helper_proc.poll()
            if rc is not None:
                _, stderr = helper_proc.communicate(timeout=5)
                raise VerificationError(
                    f"mozc_zenz_launcher/scorer exited prematurely (rc={rc}): "
                    f"{stderr.strip()}"
                )
            if socket_path.exists():
                try:
                    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
                        probe.settimeout(1.0)
                        probe.connect(str(socket_path))
                    socket_ready = True
                    break
                except OSError:
                    pass
            time.sleep(0.25)

        if not socket_ready:
            raise VerificationError(
                f"Timed out after 120s waiting for Zenz scorer socket: {socket_path}"
            )

        response = send_zenz_inference_request(
            socket_path,
            ZENZ_TEST_PROMPT,
            generation=1,
            timeout_msec=30000,
            max_output_chars=32,
        )
        value = str(response["value"])
        if not value.strip():
            raise VerificationError(
                f"ZNZ1 inference returned empty output (latency_msec={response['latency_msec']})"
            )
        print(
            f"[OK] Zenz real-model inference passed "
            f"(status={response['status']}, latency_msec={response['latency_msec']}, "
            f"output_chars={len(value)})"
        )

        # Loopback-only socket audit while llama-server is alive (SEC-011, SEC-012).
        found_pids, llama_inodes, all_zenz_inodes = _collect_zenz_processes_and_inodes(
            helper_proc.pid, uid=uid, gid=gid
        )
        tracked_pids.update(found_pids)
        llama_pids = [
            pid for pid, exe in tracked_pids.items() if exe == ZENZ_LLAMA_SERVER_PATH
        ]
        if not llama_pids:
            raise VerificationError(
                "Could not locate running llama-server process for loopback socket audit"
            )

        net_proc_root = Path("/proc") / str(llama_pids[0]) / "net"
        tcp_entries: list[dict[str, object]] = []
        for fname, is_ipv6 in (("tcp", False), ("tcp6", True)):
            proc_net_file = net_proc_root / fname
            if not proc_net_file.is_file():
                proc_net_file = Path("/proc/net") / fname
            if proc_net_file.is_file():
                tcp_entries.extend(
                    parse_proc_net_tcp(
                        proc_net_file.read_text(encoding="utf-8", errors="ignore"),
                        ipv6=is_ipv6,
                    )
                )

        listen_ports = audit_zenz_tcp_sockets(
            tcp_entries,
            llama_inodes=llama_inodes,
            all_zenz_inodes=all_zenz_inodes,
        )
        ports_str = ", ".join(str(p) for p in listen_ports)
        print(
            f"[OK] Zenz loopback-only socket audit passed "
            f"(llama-server LISTEN on 127.0.0.1:{ports_str})"
        )

        # Zero-orphan teardown check (SEC-016).
        helper_proc.send_signal(signal.SIGTERM)
        try:
            helper_proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            helper_proc.kill()
            helper_proc.wait(timeout=5)

        teardown_deadline = time.monotonic() + 10.0
        surviving: dict[int, str] = {}
        while time.monotonic() < teardown_deadline:
            surviving = _find_surviving_zenz_pids(tracked_pids, uid=uid, gid=gid)
            if not surviving:
                break
            time.sleep(0.2)

        if surviving:
            summary = ", ".join(f"{pid} ({Path(exe).name})" for pid, exe in surviving.items())
            raise VerificationError(
                f"Orphan Zenz process(es) survived teardown after 10s: {summary}"
            )
        print("[OK] Zenz zero-orphan teardown verified (scorer, guard, llama-server exited)")
    finally:
        if helper_proc.poll() is None:
            helper_proc.kill()
            try:
                helper_proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
        if tracked_pids:
            try:
                surviving_cleanup = _find_surviving_zenz_pids(
                    tracked_pids, uid=uid, gid=gid
                )
            except VerificationError:
                surviving_cleanup = {}
            for pid in surviving_cleanup:
                try:
                    os.kill(pid, signal.SIGKILL)
                except OSError:
                    pass


def _resolve_unprivileged_ids() -> tuple[int | None, int | None]:
    # mozc_server refuses to run as UID 0 (RunLevel::DENY in src/base/run_level.cc).
    if os.geteuid() != 0:
        return None, None
    pw = pwd.getpwnam("nobody")
    return pw.pw_uid, pw.pw_gid


def _prepare_isolated_env(
    base_dir: Path, uid: int | None, gid: int | None
) -> dict[str, str]:
    home_dir = base_dir / "home"
    config_dir = base_dir / "config"
    cache_dir = base_dir / "cache"
    runtime_dir = base_dir / "runtime"
    for directory in (home_dir, config_dir, cache_dir, runtime_dir):
        directory.mkdir(parents=True, exist_ok=True)
    os.chmod(base_dir, 0o755)
    os.chmod(runtime_dir, 0o700)
    if uid is not None and gid is not None:
        for directory in (base_dir, home_dir, config_dir, cache_dir, runtime_dir):
            os.chown(directory, uid, gid)

    env = os.environ.copy()
    env.update(
        {
            "HOME": str(home_dir),
            "XDG_CONFIG_HOME": str(config_dir),
            "XDG_CACHE_HOME": str(cache_dir),
            "XDG_RUNTIME_DIR": str(runtime_dir),
            "LANG": "C.UTF-8",
        }
    )
    return env


def _verify_ldd(binary_path: Path) -> None:
    proc = run_cmd(["ldd", str(binary_path)])
    if proc.returncode != 0:
        raise VerificationError(
            f"ldd failed for {binary_path}: {(proc.stderr or proc.stdout).strip()}"
        )
    missing = [line.strip() for line in proc.stdout.splitlines() if "not found" in line]
    if missing:
        raise VerificationError(
            f"Unresolved shared libraries in {binary_path}: {'; '.join(missing)}"
        )


def _smoke_test_mozc_server(
    env: dict[str, str], uid: int | None, gid: int | None
) -> None:
    server_path = "/usr/lib/mozkey/mozc_server"
    proc = subprocess.Popen(
        [server_path],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
        user=uid,
        group=gid,
    )
    try:
        # mozc_server ignores --help/--version and runs an IPC loop; staying alive
        # for 1.5s without fatal exit proves clean initialization.
        deadline = time.monotonic() + 1.5
        while time.monotonic() < deadline:
            rc = proc.poll()
            if rc is not None:
                stdout, stderr = proc.communicate(timeout=5)
                if rc != 0:
                    raise VerificationError(
                        f"mozc_server exited prematurely with rc={rc}: "
                        f"{(stderr or stdout).strip()}"
                    )
                return
            time.sleep(0.1)
        proc.send_signal(signal.SIGTERM)
        try:
            proc.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate(timeout=5)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.communicate(timeout=5)


def validate_ibus_engines_xml(xml_text: str) -> list[str]:
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as exc:
        raise VerificationError(
            f"Malformed XML from ibus-engine-mozkey --xml: {exc}"
        ) from exc

    if root.tag != "engines":
        raise VerificationError(
            f"Expected <engines> root from ibus-engine-mozkey --xml, got <{root.tag}>"
        )

    names = [
        (elem.text or "").strip()
        for elem in root.findall("./engine/name")
        if (elem.text or "").strip()
    ]
    if "mozkey-jp" not in names:
        raise VerificationError(
            f"ibus-engine-mozkey --xml did not report 'mozkey-jp'; found: {names}"
        )
    return names


def verify_installed_mode(
    *,
    no_network_strings_script: Path,
    require_zenz: bool = False,
    zenz_lock_json: Path | None = None,
    skip_zenz_model_hash: bool = False,
) -> None:
    lock_json_path = zenz_lock_json if zenz_lock_json is not None else default_zenz_lock_json()

    status_proc = run_cmd(
        ["dpkg-query", "-W", "-f=${Status}\n", EXPECTED_PACKAGE_NAME]
    )
    status = status_proc.stdout.strip()
    if status_proc.returncode != 0 or status != "install ok installed":
        raise VerificationError(
            f"Package {EXPECTED_PACKAGE_NAME!r} is not cleanly installed "
            f"(status={status!r}, stderr={status_proc.stderr.strip()!r})"
        )
    print(f"[OK] dpkg status: {status}")

    target_binary_paths = list(REQUIRED_BINARY_PATHS)
    if require_zenz:
        target_binary_paths.extend(REQUIRED_ZENZ_BINARY_PATHS)

    binary_paths = [Path(p) for p in target_binary_paths]
    for path in binary_paths:
        if not path.is_file() or path.is_symlink():
            raise VerificationError(f"Installed binary missing or symlink: {path}")
        if not os.access(path, os.X_OK):
            raise VerificationError(f"Installed binary not executable: {path}")
        _verify_ldd(path)
        check_elf_dt_needed(path)
    print(f"[OK] All {len(binary_paths)} binaries executable with resolved shared libraries")

    if require_zenz:
        check_llama_server_markers(Path(ZENZ_LLAMA_SERVER_PATH))
        print("[OK] Installed llama-server patch markers verified")
        verify_zenz_model_file(
            Path(ZENZ_MODEL_PATH),
            lock_json_path=lock_json_path,
            skip_hash=skip_zenz_model_hash,
        )
        print(f"[OK] Installed Zenz model verified: {ZENZ_MODEL_PATH}")

    if no_network_strings_script.is_file():
        check_no_network_strings(binary_paths, no_network_strings_script)
        print("[OK] check_no_network_strings.py passed on installed binaries")

    validate_mozkey_xml_file(Path("/usr/share/ibus/component/mozkey.xml"))
    print("[OK] /usr/share/ibus/component/mozkey.xml validated")

    validate_ibus_setup_desktop_files(Path("/"))
    print("[OK] Installed ibus-setup-mozkey-*.desktop files validated")

    uid, gid = _resolve_unprivileged_ids()
    with tempfile.TemporaryDirectory(prefix="mozkey-verify-installed-", dir="/tmp") as tmp:
        env = _prepare_isolated_env(Path(tmp), uid, gid)

        _smoke_test_mozc_server(env, uid, gid)
        print("[OK] mozc_server smoke test passed")

        xml_proc = run_cmd(
            [EXPECTED_IBUS_ENGINE_PATH, "--xml"],
            env=env,
            timeout=15,
            user=uid,
            group=gid,
        )
        if xml_proc.returncode != 0:
            raise VerificationError(
                f"ibus-engine-mozkey --xml failed (rc={xml_proc.returncode}): "
                f"{(xml_proc.stderr or xml_proc.stdout).strip()}"
            )
        engine_names = validate_ibus_engines_xml(xml_proc.stdout)
        print(f"[OK] ibus-engine-mozkey --xml reported engines: {', '.join(engine_names)}")

        cache_proc = run_cmd(
            ["ibus", "write-cache"], env=env, timeout=15, user=uid, group=gid
        )
        if cache_proc.returncode != 0:
            raise VerificationError(
                f"ibus write-cache failed (rc={cache_proc.returncode}): "
                f"{(cache_proc.stderr or cache_proc.stdout).strip()}"
            )
        print("[OK] ibus write-cache succeeded")

        dbus_script = (
            "set -eu\n"
            "ibus-daemon --daemonize --replace --panel=disable\n"
            'engines=""\n'
            "for _ in 1 2 3 4 5 6 7 8 9 10; do\n"
            '  if engines="$(ibus list-engine 2>/dev/null)" && [ -n "$engines" ]; then\n'
            "    break\n"
            "  fi\n"
            "  sleep 0.5\n"
            "done\n"
            "ibus exit >/dev/null 2>&1 || true\n"
            'printf "%s\\n" "$engines"\n'
        )
        ibus_proc = run_cmd(
            ["dbus-run-session", "--", "sh", "-c", dbus_script],
            env=env,
            timeout=30,
            user=uid,
            group=gid,
        )
        if ibus_proc.returncode != 0:
            raise VerificationError(
                f"dbus-run-session / ibus list-engine failed (rc={ibus_proc.returncode}): "
                f"{(ibus_proc.stderr or ibus_proc.stdout).strip()}"
            )
        discovered = [
            name for name in EXPECTED_IBUS_ENGINE_NAMES if name in ibus_proc.stdout
        ]
        if not discovered:
            raise VerificationError(
                "ibus list-engine did not discover any Mozkey engine "
                f"({', '.join(EXPECTED_IBUS_ENGINE_NAMES)}). Output:\n{ibus_proc.stdout}"
            )
        print(f"[OK] ibus list-engine discovered: {', '.join(discovered)}")

        if require_zenz:
            _smoke_test_zenz_runtime(env, uid, gid)


def build_arg_parser() -> argparse.ArgumentParser:
    root = repo_root()
    parser = argparse.ArgumentParser(
        description="Verify Debian 13 Mozkey .deb packages and installed runtime."
    )
    parser.add_argument(
        "--mode",
        choices=("package", "installed"),
        required=True,
        help="Verification mode: inspect a .deb package or verify a live installation.",
    )
    parser.add_argument(
        "--deb",
        type=Path,
        help="Path to the .deb file (required for --mode package).",
    )
    parser.add_argument(
        "--sha256",
        type=Path,
        help="Optional path to the .sha256 checksum file (for --mode package).",
    )
    parser.add_argument(
        "--version-bzl",
        type=Path,
        default=root / "src" / "version.bzl",
        help="Path to src/version.bzl for expected package version.",
    )
    parser.add_argument(
        "--expected-version",
        help="Override expected Mozkey release version instead of reading src/version.bzl.",
    )
    parser.add_argument(
        "--no-network-strings-script",
        type=Path,
        default=root / "tools" / "check_no_network_strings.py",
        help="Path to tools/check_no_network_strings.py.",
    )
    parser.add_argument(
        "--require-elf",
        action="store_true",
        help="Fail in --mode package if any runtime binary is not a real ELF binary.",
    )
    parser.add_argument(
        "--require-zenz",
        action="store_true",
        help="Verify bundled Zenz runtime binaries, model, docs, and (in installed mode) live inference.",
    )
    parser.add_argument(
        "--zenz-lock-json",
        type=Path,
        default=default_zenz_lock_json(),
        help="Path to src/zenz_runtime/llama_runtime.lock.json for expected model SHA-256.",
    )
    parser.add_argument(
        "--skip-zenz-model-hash",
        action="store_true",
        help="Skip Zenz GGUF model SHA-256 verification (for synthetic unit tests only).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    try:
        if args.mode == "package":
            if args.deb is None:
                parser.error("--deb is required when --mode package is selected")
            expected_version = (
                args.expected_version
                if args.expected_version
                else parse_mozkey_version(args.version_bzl)
            )
            verify_package_mode(
                args.deb,
                sha256_path=args.sha256,
                expected_version=expected_version,
                no_network_strings_script=args.no_network_strings_script,
                require_elf=args.require_elf,
                require_zenz=args.require_zenz,
                zenz_lock_json=args.zenz_lock_json,
                skip_zenz_model_hash=args.skip_zenz_model_hash,
            )
        else:
            verify_installed_mode(
                no_network_strings_script=args.no_network_strings_script,
                require_zenz=args.require_zenz,
                zenz_lock_json=args.zenz_lock_json,
                skip_zenz_model_hash=args.skip_zenz_model_hash,
            )
    except VerificationError as exc:
        print(f"[FAIL] {exc}", file=sys.stderr)
        return 1

    print(f"[PASS] Debian 13 verification ({args.mode} mode) succeeded.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
