#!/usr/bin/env python3
"""Unit tests for packaging/debian13/verify_deb.py."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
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
        "usr/share/doc/mozkey/copyright": (b"BSD-3-Clause\n", 0o644),
    }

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


if __name__ == "__main__":
    unittest.main()
