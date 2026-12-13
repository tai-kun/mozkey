#!/usr/bin/env python3
"""Verify Debian 13 Mozkey .deb packages and live installations."""

from __future__ import annotations

import argparse
import hashlib
import os
from pathlib import Path
import pwd
import re
import signal
import stat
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

REQUIRED_PACKAGE_PATHS = REQUIRED_BINARY_PATHS + (
    "/usr/share/ibus/component/mozkey.xml",
    "/usr/share/ibus-mozkey/product_icon.png",
    "/usr/share/applications/mozkey-config.desktop",
    "/usr/share/applications/mozkey-dictionary-tool.desktop",
    "/usr/share/doc/mozkey/copyright",
)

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


def check_contents_entries(entries: list[dict[str, str]]) -> None:
    if not entries:
        raise VerificationError("Package archive contains no entries")

    paths: set[str] = set()
    file_paths: set[str] = set()

    for entry in entries:
        perms = entry["perms"]
        owner = entry["owner"]
        path = entry["path"]
        paths.add(path)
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
) -> None:
    if not deb_path.is_file():
        raise VerificationError(f".deb package not found: {deb_path}")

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
    check_contents_entries(entries)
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

        extracted_binaries = [extract_dir / p.lstrip("/") for p in REQUIRED_BINARY_PATHS]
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
            check_no_network_strings(elf_binaries, no_network_strings_script)
            print("[OK] check_no_network_strings.py passed")
        else:
            print("[SKIP] ELF checks skipped (non-ELF fixtures without --require-elf)")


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


def verify_installed_mode(*, no_network_strings_script: Path) -> None:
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

    binary_paths = [Path(p) for p in REQUIRED_BINARY_PATHS]
    for path in binary_paths:
        if not path.is_file():
            raise VerificationError(f"Installed binary missing: {path}")
        if not os.access(path, os.X_OK):
            raise VerificationError(f"Installed binary not executable: {path}")
        _verify_ldd(path)
        check_elf_dt_needed(path)
    print(f"[OK] All {len(binary_paths)} binaries executable with resolved shared libraries")

    if no_network_strings_script.is_file():
        check_no_network_strings(binary_paths, no_network_strings_script)
        print("[OK] check_no_network_strings.py passed on installed binaries")

    validate_mozkey_xml_file(Path("/usr/share/ibus/component/mozkey.xml"))
    print("[OK] /usr/share/ibus/component/mozkey.xml validated")

    uid, gid = _resolve_unprivileged_ids()
    with tempfile.TemporaryDirectory(prefix="mozkey-verify-installed-") as tmp:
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
            "ibus-daemon --daemonize --replace\n"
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
        help="Fail in --mode package if any of the 4 runtime binaries is not a real ELF binary.",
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
            )
        else:
            verify_installed_mode(
                no_network_strings_script=args.no_network_strings_script,
            )
    except VerificationError as exc:
        print(f"[FAIL] {exc}", file=sys.stderr)
        return 1

    print(f"[PASS] Debian 13 verification ({args.mode} mode) succeeded.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
