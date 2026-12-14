#!/usr/bin/env python3
"""Unit tests for packaging/debian13/verify_deb.py."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

PACKAGING_DIR = Path(__file__).resolve().parents[1]
if str(PACKAGING_DIR) not in sys.path:
    sys.path.insert(0, str(PACKAGING_DIR))

import verify_deb


VALID_MOZKEY_XML = """<component>
  <name>org.mozkey.IBus.Mozkey</name>
  <description>Mozkey Component</description>
  <exec>/usr/lib/ibus-mozkey/ibus-engine-mozkey --ibus</exec>
  <version>0.0.0.0</version>
  <author>Mozkey contributors</author>
  <license>New BSD</license>
  <homepage>https://github.com/koyasi777/mozkey</homepage>
  <textdomain>ibus-mozkey</textdomain>
  <engines exec="/usr/lib/ibus-mozkey/ibus-engine-mozkey --xml" />
</component>
"""

VALID_IBUS_SETUP_DESKTOP = (
    "[Desktop Entry]\n"
    "Type=Application\n"
    "Name=Mozkey Setup\n"
    "Exec=/usr/lib/mozkey/mozc_tool --mode=config_dialog\n"
    "Icon=/usr/share/ibus-mozkey/product_icon.png\n"
    "Terminal=false\n"
    "NoDisplay=true\n"
    "StartupNotify=true\n"
)

VALID_LLAMA_SERVER_BYTES = (
    b"\x7fELFfake-llama-server "
    b"gpt2-small-japanese-char "
    b"--mozkey-zenz-dual-liveness-v1\n"
)


def build_test_deb(
    root: Path,
    *,
    package: str = "mozkey",
    version: str = "1.4.0-1~deb13u1",
    xml_content: str = VALID_MOZKEY_XML,
    extra_files: dict[str, tuple[bytes, int]] | None = None,
    omit_paths: set[str] | None = None,
    mode_overrides: dict[str, int] | None = None,
    root_owner_group: bool = True,
    include_zenz: bool = False,
    zenz_model_bytes: bytes = b"GGUF-synthetic-zenz-model",
    llama_server_bytes: bytes = b"#!/bin/sh\nexit 0\n",
) -> Path:
    staging = root / "staging"
    debian_dir = staging / "DEBIAN"
    debian_dir.mkdir(parents=True)
    (debian_dir / "control").write_text(
        f"Package: {package}\n"
        f"Version: {version}\n"
        f"Architecture: amd64\n"
        f"Maintainer: Mozkey Packaging <packaging@example.invalid>\n"
        f"Description: Mozkey test package\n",
        encoding="utf-8",
    )

    files: dict[str, tuple[bytes, int]] = {
        "usr/lib/mozkey/mozc_server": (b"#!/bin/sh\nexit 0\n", 0o755),
        "usr/lib/mozkey/mozc_tool": (b"#!/bin/sh\nexit 0\n", 0o755),
        "usr/lib/mozkey/mozc_renderer": (b"#!/bin/sh\nexit 0\n", 0o755),
        "usr/lib/ibus-mozkey/ibus-engine-mozkey": (b"#!/bin/sh\nexit 0\n", 0o755),
        "usr/share/ibus/component/mozkey.xml": (xml_content.encode("utf-8"), 0o644),
        "usr/share/ibus-mozkey/product_icon.png": (b"\x89PNG\r\n\x1a\n", 0o644),
        "usr/share/icons/mozkey/mozkey.svg": (b"<svg></svg>", 0o644),
        "usr/share/applications/mozkey-config.desktop": (
            b"[Desktop Entry]\nName=Mozkey Settings\n",
            0o644,
        ),
        "usr/share/applications/mozkey-dictionary-tool.desktop": (
            b"[Desktop Entry]\nName=Mozkey Dictionary\n",
            0o644,
        ),
        "usr/share/applications/ibus-setup-mozkey-jp.desktop": (
            VALID_IBUS_SETUP_DESKTOP.encode("utf-8"),
            0o644,
        ),
        "usr/share/applications/ibus-setup-mozkey-on.desktop": (
            VALID_IBUS_SETUP_DESKTOP.encode("utf-8"),
            0o644,
        ),
        "usr/share/applications/ibus-setup-mozkey-off.desktop": (
            VALID_IBUS_SETUP_DESKTOP.encode("utf-8"),
            0o644,
        ),
        "usr/share/doc/mozkey/copyright": (b"BSD-3-Clause\n", 0o644),
    }

    if include_zenz:
        files.update(
            {
                "usr/lib/mozkey/ZenzRuntime/mozc_zenz_launcher": (
                    b"#!/bin/sh\nexit 0\n",
                    0o755,
                ),
                "usr/lib/mozkey/ZenzRuntime/mozc_zenz_scorer": (
                    b"#!/bin/sh\nexit 0\n",
                    0o755,
                ),
                "usr/lib/mozkey/ZenzRuntime/mozc_zenz_guard": (
                    b"#!/bin/sh\nexit 0\n",
                    0o755,
                ),
                "usr/lib/mozkey/ZenzRuntime/llama-server": (
                    llama_server_bytes,
                    0o755,
                ),
                "usr/lib/mozkey/ZenzRuntime/models/zenz-v3.2-small-Q5_K_M.gguf": (
                    zenz_model_bytes,
                    0o644,
                ),
                "usr/share/doc/mozkey/zenz/Apache-2.0.txt": (b"Apache-2.0\n", 0o644),
                "usr/share/doc/mozkey/zenz/llama.cpp-MIT.txt": (b"MIT\n", 0o644),
                "usr/share/doc/mozkey/zenz/zenz-v3.2-small-gguf.txt": (
                    b"zenz-v3.2-small-gguf\n",
                    0o644,
                ),
                "usr/share/doc/mozkey/zenz/THIRD_PARTY_NOTICES.md": (
                    b"# Notices\n",
                    0o644,
                ),
            }
        )

    if omit_paths:
        for rel in omit_paths:
            files.pop(rel.lstrip("/"), None)

    if extra_files:
        files.update(extra_files)

    if mode_overrides:
        for rel, mode in mode_overrides.items():
            key = rel.lstrip("/")
            if key in files:
                files[key] = (files[key][0], mode)

    for rel, (content, mode) in files.items():
        target = staging / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
        os.chmod(target, mode)

    deb_path = root / f"{package}_{version}_amd64.deb"
    cmd = ["dpkg-deb"]
    if root_owner_group:
        cmd.append("--root-owner-group")
    cmd.extend(["--build", str(staging), str(deb_path)])
    subprocess.run(cmd, check=True, capture_output=True, text=True)
    return deb_path


def write_sha256(deb_path: Path, digest_override: str | None = None) -> Path:
    digest = digest_override or hashlib.sha256(deb_path.read_bytes()).hexdigest()
    sha_path = deb_path.with_suffix(".deb.sha256")
    sha_path.write_text(f"{digest}  {deb_path.name}\n", encoding="utf-8")
    return sha_path


def write_zenz_lock_json(root: Path, model_bytes: bytes) -> Path:
    lock_path = root / "llama_runtime.lock.json"
    digest = hashlib.sha256(model_bytes).hexdigest().upper()
    lock_path.write_text(
        json.dumps({"schema_version": 1, "model": {"sha256": digest}}),
        encoding="utf-8",
    )
    return lock_path


class TestVerifyDebPackage(unittest.TestCase):
    def setUp(self) -> None:
        self.repo_root = Path(__file__).resolve().parents[3]
        self.version_bzl = self.repo_root / "src" / "version.bzl"
        self.expected_version = verify_deb.parse_mozkey_version(self.version_bzl)
        self.strings_script = self.repo_root / "tools" / "check_no_network_strings.py"

    def test_valid_package_and_sha256_passes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            deb_path = build_test_deb(root, version=f"{self.expected_version}-1~deb13u1")
            sha_path = write_sha256(deb_path)

            rc = verify_deb.main(
                [
                    "--mode",
                    "package",
                    "--deb",
                    str(deb_path),
                    "--sha256",
                    str(sha_path),
                    "--version-bzl",
                    str(self.version_bzl),
                ]
            )
            self.assertEqual(rc, 0)

    def test_sha256_mismatch_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            deb_path = build_test_deb(root, version=f"{self.expected_version}-1~deb13u1")
            sha_path = write_sha256(deb_path, digest_override="0" * 64)

            with self.assertRaisesRegex(verify_deb.VerificationError, "SHA-256 mismatch"):
                verify_deb.verify_package_mode(
                    deb_path,
                    sha256_path=sha_path,
                    expected_version=self.expected_version,
                    no_network_strings_script=self.strings_script,
                    require_elf=False,
                )

    def test_suid_bit_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            deb_path = build_test_deb(
                root,
                version=f"{self.expected_version}-1~deb13u1",
                mode_overrides={"usr/lib/mozkey/mozc_server": 0o4755},
            )
            with self.assertRaisesRegex(verify_deb.VerificationError, "SUID/SGID"):
                verify_deb.verify_package_mode(
                    deb_path,
                    sha256_path=None,
                    expected_version=self.expected_version,
                    no_network_strings_script=self.strings_script,
                    require_elf=False,
                )

    def test_world_writable_file_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            deb_path = build_test_deb(
                root,
                version=f"{self.expected_version}-1~deb13u1",
                mode_overrides={"usr/share/doc/mozkey/copyright": 0o666},
            )
            with self.assertRaisesRegex(verify_deb.VerificationError, "World-writable"):
                verify_deb.verify_package_mode(
                    deb_path,
                    sha256_path=None,
                    expected_version=self.expected_version,
                    no_network_strings_script=self.strings_script,
                    require_elf=False,
                )

    def test_ibus_mozc_collision_paths_rejected(self) -> None:
        collision_paths = (
            "usr/lib/mozc/mozc_server",
            "usr/lib/ibus-mozc/ibus-engine-mozc",
            "usr/share/ibus/component/mozc.xml",
        )
        for collision_path in collision_paths:
            with self.subTest(collision_path=collision_path):
                with tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    deb_path = build_test_deb(
                        root,
                        version=f"{self.expected_version}-1~deb13u1",
                        extra_files={collision_path: (b"collision", 0o644)},
                    )
                    with self.assertRaisesRegex(
                        verify_deb.VerificationError, "collision"
                    ):
                        verify_deb.verify_package_mode(
                            deb_path,
                            sha256_path=None,
                            expected_version=self.expected_version,
                            no_network_strings_script=self.strings_script,
                            require_elf=False,
                        )

    def test_malformed_mozkey_xml_rejected(self) -> None:
        cases = (
            ("broken syntax", "<component><name>org.mozkey.IBus.Mozkey"),
            (
                "wrong component name",
                VALID_MOZKEY_XML.replace("org.mozkey.IBus.Mozkey", "com.google.IBus.Mozc"),
            ),
            (
                "wrong exec path",
                VALID_MOZKEY_XML.replace(
                    "/usr/lib/ibus-mozkey/ibus-engine-mozkey",
                    "/usr/lib/ibus-mozc/ibus-engine-mozc",
                ),
            ),
        )
        for label, xml_content in cases:
            with self.subTest(case=label):
                with tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    deb_path = build_test_deb(
                        root,
                        version=f"{self.expected_version}-1~deb13u1",
                        xml_content=xml_content,
                    )
                    with self.assertRaises(verify_deb.VerificationError):
                        verify_deb.verify_package_mode(
                            deb_path,
                            sha256_path=None,
                            expected_version=self.expected_version,
                            no_network_strings_script=self.strings_script,
                            require_elf=False,
                        )

    def test_missing_ibus_setup_desktop_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            deb_path = build_test_deb(
                root,
                version=f"{self.expected_version}-1~deb13u1",
                omit_paths={"usr/share/applications/ibus-setup-mozkey-jp.desktop"},
            )
            with self.assertRaisesRegex(
                verify_deb.VerificationError,
                "ibus-setup-mozkey-jp.desktop",
            ):
                verify_deb.verify_package_mode(
                    deb_path,
                    sha256_path=None,
                    expected_version=self.expected_version,
                    no_network_strings_script=self.strings_script,
                    require_elf=False,
                )

    def test_invalid_ibus_setup_desktop_content_rejected(self) -> None:
        cases = (
            (
                "missing Exec",
                VALID_IBUS_SETUP_DESKTOP.replace(
                    "Exec=/usr/lib/mozkey/mozc_tool --mode=config_dialog",
                    "Exec=/usr/bin/false",
                ),
                "Exec=/usr/lib/mozkey/mozc_tool --mode=config_dialog",
            ),
            (
                "missing NoDisplay",
                VALID_IBUS_SETUP_DESKTOP.replace("NoDisplay=true\n", ""),
                "NoDisplay=true",
            ),
        )
        for label, bad_content, expected_msg in cases:
            with self.subTest(case=label):
                with tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    deb_path = build_test_deb(
                        root,
                        version=f"{self.expected_version}-1~deb13u1",
                        extra_files={
                            "usr/share/applications/ibus-setup-mozkey-on.desktop": (
                                bad_content.encode("utf-8"),
                                0o644,
                            )
                        },
                    )
                    with self.assertRaisesRegex(
                        verify_deb.VerificationError, expected_msg
                    ):
                        verify_deb.verify_package_mode(
                            deb_path,
                            sha256_path=None,
                            expected_version=self.expected_version,
                            no_network_strings_script=self.strings_script,
                            require_elf=False,
                        )

    def test_validate_ibus_setup_desktop_files_installed_root(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            apps_dir = root / "usr/share/applications"
            apps_dir.mkdir(parents=True)
            for rel_path in verify_deb.IBUS_SETUP_DESKTOP_PATHS:
                (root / rel_path.lstrip("/")).write_text(
                    VALID_IBUS_SETUP_DESKTOP, encoding="utf-8"
                )
            verify_deb.validate_ibus_setup_desktop_files(root)

            (apps_dir / "ibus-setup-mozkey-jp.desktop").unlink()
            with self.assertRaisesRegex(
                verify_deb.VerificationError, "ibus-setup-mozkey-jp.desktop"
            ):
                verify_deb.validate_ibus_setup_desktop_files(root)

    def test_require_elf_rejects_non_elf_binaries(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            deb_path = build_test_deb(root, version=f"{self.expected_version}-1~deb13u1")
            with self.assertRaisesRegex(verify_deb.VerificationError, "real ELF"):
                verify_deb.verify_package_mode(
                    deb_path,
                    sha256_path=None,
                    expected_version=self.expected_version,
                    no_network_strings_script=self.strings_script,
                    require_elf=True,
                )

    def test_version_mismatch_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            deb_path = build_test_deb(root, version="0.0.1-1~deb13u1")
            with self.assertRaisesRegex(verify_deb.VerificationError, "does not match"):
                verify_deb.verify_package_mode(
                    deb_path,
                    sha256_path=None,
                    expected_version=self.expected_version,
                    no_network_strings_script=self.strings_script,
                    require_elf=False,
                )

    def test_non_root_ownership_rejected(self) -> None:
        entries = verify_deb.parse_dpkg_contents(
            "-rwxr-xr-x builder/builder 123 2026-12-13 00:00 ./usr/lib/mozkey/mozc_server\n"
        )
        with self.assertRaisesRegex(verify_deb.VerificationError, "Non-root ownership"):
            verify_deb.check_contents_entries(entries)

    def test_forbidden_dt_needed_libraries_detected(self) -> None:
        clean_readelf = (
            " 0x0000000000000001 (NEEDED)             Shared library: [libQt6Widgets.so.6]\n"
            " 0x0000000000000001 (NEEDED)             Shared library: [libc.so.6]\n"
        )
        dirty_readelf = (
            clean_readelf
            + " 0x0000000000000001 (NEEDED)             Shared library: [libcurl.so.4]\n"
            + " 0x0000000000000001 (NEEDED)             Shared library: [libQt6Network.so.6]\n"
            + " 0x0000000000000001 (NEEDED)             Shared library: [libssl.so.3]\n"
        )

        self.assertEqual(
            verify_deb.find_forbidden_needed_libs(
                verify_deb.parse_readelf_needed(clean_readelf)
            ),
            [],
        )
        self.assertEqual(
            verify_deb.find_forbidden_needed_libs(
                verify_deb.parse_readelf_needed(dirty_readelf)
            ),
            ["libQt6Network.so.6", "libcurl.so.4", "libssl.so.3"],
        )

        fake_result = subprocess.CompletedProcess(
            args=["readelf", "-d", "dummy"],
            returncode=0,
            stdout=dirty_readelf,
            stderr="",
        )
        with mock.patch.object(verify_deb, "run_cmd", return_value=fake_result):
            with self.assertRaisesRegex(
                verify_deb.VerificationError, "Forbidden network library"
            ):
                verify_deb.check_elf_dt_needed(Path("/tmp/fake_bin"))

    def test_no_network_strings_violation_detected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            clean_bin = root / "mozc_server"
            clean_bin.write_bytes(b"\x7fELFclean-offline-binary")
            verify_deb.check_no_network_strings([clean_bin], self.strings_script)

            dirty_bin = root / "mozc_tool"
            dirty_bin.write_bytes(b"\x7fELFclients2.google.com")
            with self.assertRaisesRegex(
                verify_deb.VerificationError, "check_no_network_strings.py failed"
            ):
                verify_deb.check_no_network_strings([dirty_bin], self.strings_script)

    def test_validate_ibus_engines_xml(self) -> None:
        valid = (
            "<engines>\n"
            "  <engine><name>mozkey-jp</name><longname>Mozkey</longname></engine>\n"
            "  <engine><name>mozkey-on</name><longname>Mozkey:あ</longname></engine>\n"
            "</engines>\n"
        )
        self.assertEqual(
            verify_deb.validate_ibus_engines_xml(valid), ["mozkey-jp", "mozkey-on"]
        )

        missing_jp = "<engines><engine><name>mozc-jp</name></engine></engines>"
        with self.assertRaisesRegex(verify_deb.VerificationError, "mozkey-jp"):
            verify_deb.validate_ibus_engines_xml(missing_jp)

    def test_require_zenz_package_passes_with_matching_lock_and_skip_flag(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            model_bytes = b"GGUF-zenz-v3.2-small-test-payload"
            lock_path = write_zenz_lock_json(root, model_bytes)
            deb_path = build_test_deb(
                root,
                version=f"{self.expected_version}-1~deb13u1",
                include_zenz=True,
                zenz_model_bytes=model_bytes,
            )

            rc = verify_deb.main(
                [
                    "--mode",
                    "package",
                    "--deb",
                    str(deb_path),
                    "--version-bzl",
                    str(self.version_bzl),
                    "--require-zenz",
                    "--zenz-lock-json",
                    str(lock_path),
                ]
            )
            self.assertEqual(rc, 0)

            rc_skip = verify_deb.main(
                [
                    "--mode",
                    "package",
                    "--deb",
                    str(deb_path),
                    "--version-bzl",
                    str(self.version_bzl),
                    "--require-zenz",
                    "--skip-zenz-model-hash",
                ]
            )
            self.assertEqual(rc_skip, 0)

    def test_require_zenz_missing_binary_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            deb_path = build_test_deb(
                root,
                version=f"{self.expected_version}-1~deb13u1",
                include_zenz=True,
                omit_paths={"usr/lib/mozkey/ZenzRuntime/mozc_zenz_guard"},
            )
            with self.assertRaisesRegex(
                verify_deb.VerificationError, "Missing required Zenz binary"
            ):
                verify_deb.verify_package_mode(
                    deb_path,
                    sha256_path=None,
                    expected_version=self.expected_version,
                    no_network_strings_script=self.strings_script,
                    require_elf=False,
                    require_zenz=True,
                    skip_zenz_model_hash=True,
                )

    def test_require_zenz_missing_model_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            deb_path = build_test_deb(
                root,
                version=f"{self.expected_version}-1~deb13u1",
                include_zenz=True,
                omit_paths={
                    "usr/lib/mozkey/ZenzRuntime/models/zenz-v3.2-small-Q5_K_M.gguf"
                },
            )
            with self.assertRaisesRegex(
                verify_deb.VerificationError, "Missing required Zenz model"
            ):
                verify_deb.verify_package_mode(
                    deb_path,
                    sha256_path=None,
                    expected_version=self.expected_version,
                    no_network_strings_script=self.strings_script,
                    require_elf=False,
                    require_zenz=True,
                    skip_zenz_model_hash=True,
                )

    def test_require_zenz_model_sha256_mismatch_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            lock_path = write_zenz_lock_json(root, b"expected-model-bytes")
            deb_path = build_test_deb(
                root,
                version=f"{self.expected_version}-1~deb13u1",
                include_zenz=True,
                zenz_model_bytes=b"corrupted-model-bytes",
            )
            with self.assertRaisesRegex(
                verify_deb.VerificationError, "Zenz model SHA-256 mismatch"
            ):
                verify_deb.verify_package_mode(
                    deb_path,
                    sha256_path=None,
                    expected_version=self.expected_version,
                    no_network_strings_script=self.strings_script,
                    require_elf=False,
                    require_zenz=True,
                    zenz_lock_json=lock_path,
                    skip_zenz_model_hash=False,
                )

    def test_require_zenz_missing_llama_server_markers_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            good_llama = root / "llama-server-good"
            good_llama.write_bytes(VALID_LLAMA_SERVER_BYTES)
            verify_deb.check_llama_server_markers(good_llama)

            bad_llama = root / "llama-server-bad"
            bad_llama.write_bytes(b"\x7fELFfake-llama-server gpt2-small-japanese-char\n")
            with self.assertRaisesRegex(
                verify_deb.VerificationError, "--mozkey-zenz-dual-liveness-v1"
            ):
                verify_deb.check_llama_server_markers(bad_llama)

            deb_path = build_test_deb(
                root,
                version=f"{self.expected_version}-1~deb13u1",
                include_zenz=True,
                llama_server_bytes=b"\x7fELFmissing-markers",
            )
            real_run_cmd = verify_deb.run_cmd

            def fake_run_cmd(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
                if cmd and cmd[0] == "readelf":
                    return subprocess.CompletedProcess(
                        args=cmd,
                        returncode=0,
                        stdout=" 0x0000000000000001 (NEEDED) Shared library: [libc.so.6]\n",
                        stderr="",
                    )
                return real_run_cmd(cmd, **kwargs)  # type: ignore[arg-type]

            with mock.patch.object(verify_deb, "run_cmd", side_effect=fake_run_cmd):
                with self.assertRaisesRegex(
                    verify_deb.VerificationError, "missing required patch markers"
                ):
                    verify_deb.verify_package_mode(
                        deb_path,
                        sha256_path=None,
                        expected_version=self.expected_version,
                        no_network_strings_script=self.strings_script,
                        require_elf=False,
                        require_zenz=True,
                        skip_zenz_model_hash=True,
                    )

    def test_require_zenz_missing_license_docs_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            deb_path = build_test_deb(
                root,
                version=f"{self.expected_version}-1~deb13u1",
                include_zenz=True,
                omit_paths={"usr/share/doc/mozkey/zenz/THIRD_PARTY_NOTICES.md"},
            )
            with self.assertRaisesRegex(
                verify_deb.VerificationError, "Missing required Zenz license docs"
            ):
                verify_deb.verify_package_mode(
                    deb_path,
                    sha256_path=None,
                    expected_version=self.expected_version,
                    no_network_strings_script=self.strings_script,
                    require_elf=False,
                    require_zenz=True,
                    skip_zenz_model_hash=True,
                )

    def test_zenz_wire_protocol_round_trip(self) -> None:
        prompt = verify_deb.ZENZ_TEST_PROMPT
        encoded = verify_deb.encode_zenz_request(
            prompt, generation=7, timeout_msec=30000, max_output_chars=32
        )
        self.assertEqual(len(encoded), 24 + len(prompt.encode("utf-8")))
        magic, version, kind, generation, timeout_msec, max_chars, prompt_size = (
            struct.unpack("<IHHIIII", encoded[:24])
        )
        self.assertEqual(magic, 0x315A4E5A)
        self.assertEqual(version, 1)
        self.assertEqual(kind, 1)
        self.assertEqual(generation, 7)
        self.assertEqual(timeout_msec, 30000)
        self.assertEqual(max_chars, 32)
        self.assertEqual(prompt_size, len(prompt.encode("utf-8")))
        self.assertEqual(encoded[24:].decode("utf-8"), prompt)

        value_bytes = "テスト".encode("utf-8")
        debug_bytes = b"ok"
        resp_header = struct.pack(
            "<IHHIIIII",
            0x315A4E5A,
            1,
            2,
            7,
            0,
            42,
            len(value_bytes),
            len(debug_bytes),
        )
        decoded = verify_deb.decode_zenz_response(
            resp_header + value_bytes + debug_bytes, expected_generation=7
        )
        self.assertEqual(decoded["generation"], 7)
        self.assertEqual(decoded["status"], 0)
        self.assertEqual(decoded["latency_msec"], 42)
        self.assertEqual(decoded["value"], "テスト")
        self.assertEqual(decoded["debug"], "ok")

        with self.assertRaisesRegex(verify_deb.VerificationError, "generation mismatch"):
            verify_deb.decode_zenz_response(
                resp_header + value_bytes + debug_bytes, expected_generation=8
            )

        error_header = struct.pack(
            "<IHHIIIII", 0x315A4E5A, 1, 2, 7, 1, 10, 0, len(b"backend_error")
        )
        with self.assertRaisesRegex(verify_deb.VerificationError, "status=1"):
            verify_deb.decode_zenz_response(
                error_header + b"backend_error", expected_generation=7
            )

    def test_proc_net_tcp_loopback_audit(self) -> None:
        header = (
            "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when "
            "retrnsmt   uid  timeout inode\n"
        )
        # 127.0.0.1:43210 (0xA8CA) LISTEN, plus established loopback connection
        valid_tcp = (
            header
            + "   0: 0100007F:A8CA 00000000:0000 0A 00000000:00000000 00:00000000 00000000 65534 0 10001 1\n"
            + "   1: 0100007F:C350 0100007F:A8CA 01 00000000:00000000 00:00000000 00000000 65534 0 10002 1\n"
        )
        entries = verify_deb.parse_proc_net_tcp(valid_tcp, ipv6=False)
        ports = verify_deb.audit_zenz_tcp_sockets(
            entries, llama_inodes={"10001"}, all_zenz_inodes={"10001", "10002"}
        )
        self.assertEqual(ports, [43210])

        # Reject 0.0.0.0 wildcard bind
        wildcard_tcp = (
            header
            + "   0: 00000000:A8CA 00000000:0000 0A 00000000:00000000 00:00000000 00000000 65534 0 20001 1\n"
        )
        with self.assertRaisesRegex(verify_deb.VerificationError, "non-loopback"):
            verify_deb.audit_zenz_tcp_sockets(
                verify_deb.parse_proc_net_tcp(wildcard_tcp, ipv6=False),
                llama_inodes={"20001"},
                all_zenz_inodes={"20001"},
            )

        # Reject external IP connection (8.8.8.8 = 08080808)
        external_tcp = (
            header
            + "   0: 0100007F:A8CA 00000000:0000 0A 00000000:00000000 00:00000000 00000000 65534 0 30001 1\n"
            + "   1: 0100007F:C351 08080808:01BB 01 00000000:00000000 00:00000000 00000000 65534 0 30002 1\n"
        )
        with self.assertRaisesRegex(verify_deb.VerificationError, "non-loopback"):
            verify_deb.audit_zenz_tcp_sockets(
                verify_deb.parse_proc_net_tcp(external_tcp, ipv6=False),
                llama_inodes={"30001"},
                all_zenz_inodes={"30001", "30002"},
            )

        # Reject fixed port 18080 (0x46A0) on llama-server
        fixed_port_tcp = (
            header
            + "   0: 0100007F:46A0 00000000:0000 0A 00000000:00000000 00:00000000 00000000 65534 0 40001 1\n"
        )
        with self.assertRaisesRegex(verify_deb.VerificationError, "18080"):
            verify_deb.audit_zenz_tcp_sockets(
                verify_deb.parse_proc_net_tcp(fixed_port_tcp, ipv6=False),
                llama_inodes={"40001"},
                all_zenz_inodes={"40001"},
            )

        # Reject IPv6 wildcard :: bind
        wildcard_tcp6 = (
            header
            + "   0: 00000000000000000000000000000000:A8CA 00000000000000000000000000000000:0000 0A 00000000:00000000 00:00000000 00000000 65534 0 50001 1\n"
        )
        with self.assertRaisesRegex(verify_deb.VerificationError, "non-loopback"):
            verify_deb.audit_zenz_tcp_sockets(
                verify_deb.parse_proc_net_tcp(wildcard_tcp6, ipv6=True),
                llama_inodes={"50001"},
                all_zenz_inodes={"50001"},
            )


    def test_collect_zenz_processes_delegates_to_uid_subprocess(self) -> None:
        fake_payload = json.dumps(
            {
                "matched_pids": {
                    "201": verify_deb.ZENZ_SCORER_PATH,
                    "202": verify_deb.ZENZ_GUARD_PATH,
                    "203": verify_deb.ZENZ_LLAMA_SERVER_PATH,
                },
                "llama_inodes": ["10001"],
                "all_zenz_inodes": ["10001", "10002"],
            }
        )
        fake_result = subprocess.CompletedProcess(
            args=[sys.executable, "-c", "..."],
            returncode=0,
            stdout=fake_payload,
            stderr="",
        )
        with (
            mock.patch.object(verify_deb.os, "geteuid", return_value=0),
            mock.patch.object(
                verify_deb.subprocess, "run", return_value=fake_result
            ) as mock_run,
        ):
            matched_pids, llama_inodes, all_zenz_inodes = (
                verify_deb._collect_zenz_processes_and_inodes(
                    100, uid=65534, gid=65534
                )
            )

        mock_run.assert_called_once()
        call_args, call_kwargs = mock_run.call_args
        self.assertEqual(call_args[0][0], sys.executable)
        self.assertEqual(call_args[0][1], "-c")
        self.assertEqual(call_args[0][3], "100")
        self.assertEqual(call_kwargs["user"], 65534)
        self.assertEqual(call_kwargs["group"], 65534)
        self.assertEqual(
            matched_pids,
            {
                201: verify_deb.ZENZ_SCORER_PATH,
                202: verify_deb.ZENZ_GUARD_PATH,
                203: verify_deb.ZENZ_LLAMA_SERVER_PATH,
            },
        )
        self.assertEqual(llama_inodes, {"10001"})
        self.assertEqual(all_zenz_inodes, {"10001", "10002"})

    def test_find_surviving_zenz_pids_delegates_to_uid_subprocess(self) -> None:
        tracked = {
            201: verify_deb.ZENZ_SCORER_PATH,
            203: verify_deb.ZENZ_LLAMA_SERVER_PATH,
        }
        fake_result = subprocess.CompletedProcess(
            args=[sys.executable, "-c", "..."],
            returncode=0,
            stdout=json.dumps({"203": verify_deb.ZENZ_LLAMA_SERVER_PATH}),
            stderr="",
        )
        with (
            mock.patch.object(verify_deb.os, "geteuid", return_value=0),
            mock.patch.object(
                verify_deb.subprocess, "run", return_value=fake_result
            ) as mock_run,
        ):
            surviving = verify_deb._find_surviving_zenz_pids(
                tracked, uid=65534, gid=65534
            )

        mock_run.assert_called_once()
        call_args, call_kwargs = mock_run.call_args
        self.assertEqual(call_args[0][0], sys.executable)
        self.assertEqual(call_args[0][1], "-c")
        self.assertEqual(
            json.loads(call_args[0][3]),
            {
                "201": verify_deb.ZENZ_SCORER_PATH,
                "203": verify_deb.ZENZ_LLAMA_SERVER_PATH,
            },
        )
        self.assertEqual(call_kwargs["user"], 65534)
        self.assertEqual(call_kwargs["group"], 65534)
        self.assertEqual(surviving, {203: verify_deb.ZENZ_LLAMA_SERVER_PATH})

    def test_find_surviving_zenz_pids_in_process_and_permission_fallback(self) -> None:
        self_pid = os.getpid()
        self_exe = os.readlink(f"/proc/{self_pid}/exe")
        with mock.patch.object(verify_deb.subprocess, "run") as mock_run:
            surviving = verify_deb._find_surviving_zenz_pids(
                {self_pid: self_exe, 99999999: verify_deb.ZENZ_LLAMA_SERVER_PATH},
                uid=os.geteuid(),
                gid=os.getegid(),
            )
        mock_run.assert_not_called()
        self.assertEqual(surviving, {self_pid: self_exe})

        # PermissionError on /proc/<pid>/exe must fall back to cmdline/stat, not report exited.
        with mock.patch.object(
            verify_deb.os, "readlink", side_effect=PermissionError("EACCES")
        ):
            self.assertTrue(verify_deb._pid_matches_exe(self_pid, sys.executable))
            self.assertFalse(
                verify_deb._pid_matches_exe(self_pid, verify_deb.ZENZ_LLAMA_SERVER_PATH)
            )

    def test_proc_helper_scripts_execute_cleanly(self) -> None:
        self_pid = os.getpid()
        self_exe = os.readlink(f"/proc/{self_pid}/exe")

        collect_proc = subprocess.run(
            [
                sys.executable,
                "-c",
                verify_deb._PROC_COLLECT_SCRIPT,
                str(self_pid),
                verify_deb.ZENZ_SCORER_PATH,
                verify_deb.ZENZ_GUARD_PATH,
                verify_deb.ZENZ_LLAMA_SERVER_PATH,
            ],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        self.assertEqual(collect_proc.returncode, 0, collect_proc.stderr)
        collect_data = json.loads(collect_proc.stdout)
        self.assertIn("matched_pids", collect_data)
        self.assertIn("llama_inodes", collect_data)
        self.assertIn("all_zenz_inodes", collect_data)

        surviving_proc = subprocess.run(
            [
                sys.executable,
                "-c",
                verify_deb._PROC_SURVIVING_SCRIPT,
                json.dumps({str(self_pid): self_exe, "99999999": verify_deb.ZENZ_LLAMA_SERVER_PATH}),
            ],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        self.assertEqual(surviving_proc.returncode, 0, surviving_proc.stderr)
        self.assertEqual(json.loads(surviving_proc.stdout), {str(self_pid): self_exe})


if __name__ == "__main__":
    unittest.main()
