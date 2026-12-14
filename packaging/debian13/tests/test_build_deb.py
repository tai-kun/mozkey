#!/usr/bin/env python3
"""Unit tests for packaging/debian13/build_deb.py, build_zenz_runtime.py, and install.sh."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
import zipfile

DEBIAN13_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = DEBIAN13_DIR.parents[1]
sys.path.insert(0, str(DEBIAN13_DIR))

import build_deb  # noqa: E402
import build_zenz_runtime  # noqa: E402


def _create_synthetic_mozc_zip(
    zip_path: Path, omit: set[str] | None = None
) -> None:
  omit = omit or set()
  entries = {
      "usr/lib/mozkey/mozc_server": b"#!/bin/sh\necho server\n",
      "usr/lib/mozkey/mozc_tool": b"#!/bin/sh\necho tool\n",
      "usr/lib/mozkey/mozc_renderer": b"#!/bin/sh\necho renderer\n",
      "usr/lib/ibus-mozkey/ibus-engine-mozkey": b"#!/bin/sh\necho engine\n",
      "usr/share/ibus/component/mozkey.xml": b"<component><name>org.mozkey.IBus.Mozkey</name></component>\n",
      "usr/share/icons/mozkey/mozc.png": b"\x89PNG\r\n\x1a\n",
      "usr/share/icons/mozkey/hiragana.svg": b"<svg></svg>\n",
      "usr/share/ibus-mozkey/product_icon.png": b"\x89PNG\r\n\x1a\n",
      "usr/share/ibus-mozkey/hiragana.png": b"\x89PNG\r\n\x1a\n",
  }
  with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
    for name, data in entries.items():
      if name in omit:
        continue
      zf.writestr(name, data)


def _create_synthetic_zenz_runtime_dir(
    zenz_dir: Path, omit: set[str] | None = None
) -> None:
  omit = omit or set()
  entries = {
      "mozc_zenz_launcher": b"#!/bin/sh\necho launcher\n",
      "mozc_zenz_scorer": b"#!/bin/sh\necho scorer\n",
      "mozc_zenz_guard": b"#!/bin/sh\necho guard\n",
      "llama-server": (
          b"#!/bin/sh\n"
          b"# gpt2-small-japanese-char --mozkey-zenz-dual-liveness-v1\n"
      ),
      "models/zenz-v3.2-small-Q5_K_M.gguf": b"GGUF-synthetic-test-payload\n",
  }
  zenz_dir.mkdir(parents=True, exist_ok=True)
  for rel, data in entries.items():
    if rel in omit:
      continue
    target = zenz_dir / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)


class TestBuildDeb(unittest.TestCase):

  def test_read_mozkey_version_from_repo(self) -> None:
    version = build_deb.read_mozkey_version(REPO_ROOT / "src/version.bzl")
    self.assertRegex(version, r"^\d+\.\d+\.\d+$")

  def test_read_mozkey_version_missing_field_raises(self) -> None:
    with tempfile.TemporaryDirectory() as tmp:
      bad_bzl = Path(tmp) / "version.bzl"
      bad_bzl.write_text("MOZKEY_RELEASE_VERSION_MAJOR = 1\n", encoding="utf-8")
      with self.assertRaises(ValueError):
        build_deb.read_mozkey_version(bad_bzl)

  def test_zip_slip_paths_rejected(self) -> None:
    bad_names = [
        "../evil.txt",
        "/etc/passwd",
        "usr/lib/../../../etc/evil",
        "usr\\..\\evil.txt",
    ]
    for bad_name in bad_names:
      with self.subTest(bad_name=bad_name):
        with tempfile.TemporaryDirectory() as tmp:
          tmp_path = Path(tmp)
          zip_path = tmp_path / "bad.zip"
          stage_dir = tmp_path / "stage"
          stage_dir.mkdir()
          with zipfile.ZipFile(zip_path, "w") as zf:
            zf.writestr(bad_name, b"evil")
          with self.assertRaises(ValueError):
            build_deb.safe_extract_zip(zip_path, stage_dir)

    with tempfile.TemporaryDirectory() as tmp:
      with self.assertRaises(ValueError):
        build_deb._validate_zip_member_path(
            "usr/lib/mozkey/null\x00byte", Path(tmp)
        )

  def test_zip_symlink_rejected(self) -> None:
    with tempfile.TemporaryDirectory() as tmp:
      tmp_path = Path(tmp)
      zip_path = tmp_path / "symlink.zip"
      stage_dir = tmp_path / "stage"
      stage_dir.mkdir()
      with zipfile.ZipFile(zip_path, "w") as zf:
        info = zipfile.ZipInfo("usr/lib/mozkey/link")
        info.create_system = 3
        info.external_attr = (stat.S_IFLNK | 0o777) << 16
        zf.writestr(info, "/etc/passwd")
      with self.assertRaises(ValueError):
        build_deb.safe_extract_zip(zip_path, stage_dir)

  def test_missing_required_payload_rejected(self) -> None:
    for omitted in (
        "usr/lib/mozkey/mozc_server",
        "usr/share/ibus/component/mozkey.xml",
        "usr/share/ibus-mozkey/product_icon.png",
    ):
      with self.subTest(omitted=omitted):
        with tempfile.TemporaryDirectory() as tmp:
          tmp_path = Path(tmp)
          zip_path = tmp_path / "incomplete.zip"
          _create_synthetic_mozc_zip(zip_path, omit={omitted})
          with self.assertRaises(ValueError):
            build_deb.build_deb(
                mozc_zip=zip_path,
                output_dir=tmp_path / "out",
                arch="amd64",
                skip_shlibdeps=True,
            )

  def test_shlibdeps_not_silently_skipped_on_non_elf(self) -> None:
    with tempfile.TemporaryDirectory() as tmp:
      tmp_path = Path(tmp)
      zip_path = tmp_path / "mozc.zip"
      _create_synthetic_mozc_zip(zip_path)
      with self.assertRaises((subprocess.CalledProcessError, RuntimeError)):
        build_deb.build_deb(
            mozc_zip=zip_path,
            output_dir=tmp_path / "out",
            arch="amd64",
            skip_shlibdeps=False,
        )

  def test_build_real_deb_and_verify_metadata_contents_sha256(self) -> None:
    expected_version = build_deb.read_mozkey_version(
        REPO_ROOT / "src/version.bzl"
    )
    with tempfile.TemporaryDirectory() as tmp:
      tmp_path = Path(tmp)
      zip_path = tmp_path / "mozc.zip"
      out_dir = tmp_path / "dist"
      _create_synthetic_mozc_zip(zip_path)

      deb_path, sha_path = build_deb.build_deb(
          mozc_zip=zip_path,
          output_dir=out_dir,
          package_revision="2",
          arch="amd64",
          skip_shlibdeps=True,
      )

      self.assertEqual(
          deb_path.name, f"mozkey_{expected_version}-2~deb13u1_amd64.deb"
      )
      self.assertTrue(deb_path.is_file())
      self.assertTrue(sha_path.is_file())

      copied_install = out_dir / "install.sh"
      self.assertTrue(copied_install.is_file())
      self.assertEqual(stat.S_IMODE(copied_install.stat().st_mode), 0o755)

      sha_check = subprocess.run(
          ["sha256sum", "-c", sha_path.name],
          cwd=out_dir,
          check=True,
          capture_output=True,
          text=True,
      )
      self.assertIn(f"{deb_path.name}: OK", sha_check.stdout)

      info_out = subprocess.run(
          ["dpkg-deb", "--info", str(deb_path)],
          check=True,
          capture_output=True,
          text=True,
      ).stdout
      self.assertIn("Package: mozkey", info_out)
      self.assertIn(f"Version: {expected_version}-2~deb13u1", info_out)
      self.assertIn("Architecture: amd64", info_out)
      self.assertIn("Section: utils", info_out)
      self.assertIn("Priority: optional", info_out)
      self.assertIn("Depends: ibus, qt6-wayland", info_out)
      self.assertIn("Recommends: xwayland", info_out)
      self.assertNotIn("Conflicts:", info_out)
      self.assertRegex(info_out, r"Installed-Size:\s+[1-9]\d*")

      ctrl_dir = tmp_path / "ctrl"
      subprocess.run(
          ["dpkg-deb", "-e", str(deb_path), str(ctrl_dir)], check=True
      )
      for script_name in ("postinst", "postrm"):
        script_path = ctrl_dir / script_name
        self.assertTrue(script_path.is_file())
        self.assertEqual(stat.S_IMODE(script_path.stat().st_mode), 0o755)

      contents_out = subprocess.run(
          ["dpkg-deb", "--contents", str(deb_path)],
          check=True,
          capture_output=True,
          text=True,
      ).stdout

      file_modes: dict[str, str] = {}
      for line in contents_out.splitlines():
        parts = line.split()
        mode, owner, path = parts[0], parts[1], parts[-1]
        self.assertEqual(owner, "root/root", f"Non-root owner in {line}")
        self.assertNotIn("s", mode.lower(), f"Unexpected SUID/SGID in {line}")
        normalized = path.lstrip("./")
        file_modes[normalized] = mode

      for rel_exec in build_deb.REQUIRED_EXECUTABLES:
        self.assertEqual(file_modes.get(rel_exec), "-rwxr-xr-x")

      expected_0644 = (
          "usr/share/ibus/component/mozkey.xml",
          "usr/share/ibus-mozkey/product_icon.png",
          "usr/share/icons/mozkey/mozc.png",
          "usr/share/applications/mozkey-config.desktop",
          "usr/share/applications/mozkey-dictionary-tool.desktop",
          "usr/share/applications/ibus-setup-mozkey-jp.desktop",
          "usr/share/applications/ibus-setup-mozkey-on.desktop",
          "usr/share/applications/ibus-setup-mozkey-off.desktop",
          "usr/share/doc/mozkey/copyright",
          "usr/share/doc/mozkey/LICENSE",
          "usr/share/doc/mozkey/THIRD_PARTY_NOTICES.md",
          "usr/share/doc/mozkey/DICTIONARY_NOTICES.md",
          "usr/share/doc/mozkey/SudachiDict-LEGAL.txt",
      )
      for rel_file in expected_0644:
        self.assertEqual(
            file_modes.get(rel_file),
            "-rw-r--r--",
            f"Missing or wrong mode for {rel_file}",
        )

      extract_dir = tmp_path / "extracted"
      subprocess.run(
          ["dpkg-deb", "-x", str(deb_path), str(extract_dir)], check=True
      )
      for desktop_name in build_deb.IBUS_SETUP_DESKTOP_FILES:
        desktop_text = (
            extract_dir / "usr/share/applications" / desktop_name
        ).read_text(encoding="utf-8")
        self.assertIn(
            "Exec=/usr/lib/mozkey/mozc_tool --mode=config_dialog", desktop_text
        )
        self.assertIn("NoDisplay=true", desktop_text)
        self.assertIn("StartupNotify=true", desktop_text)

  def test_build_deb_with_zenz_runtime_verifies_paths_modes_and_licenses(
      self,
  ) -> None:
    with tempfile.TemporaryDirectory() as tmp:
      tmp_path = Path(tmp)
      zip_path = tmp_path / "mozc.zip"
      zenz_dir = tmp_path / "zenz_runtime"
      out_dir = tmp_path / "dist"
      _create_synthetic_mozc_zip(zip_path)
      _create_synthetic_zenz_runtime_dir(zenz_dir)

      deb_path, _ = build_deb.build_deb(
          mozc_zip=zip_path,
          output_dir=out_dir,
          arch="amd64",
          skip_shlibdeps=True,
          zenz_runtime_dir=zenz_dir,
          skip_zenz_model_hash=True,
          require_zenz=True,
      )

      contents_out = subprocess.run(
          ["dpkg-deb", "--contents", str(deb_path)],
          check=True,
          capture_output=True,
          text=True,
      ).stdout

      file_modes: dict[str, str] = {}
      for line in contents_out.splitlines():
        parts = line.split()
        mode, owner, path = parts[0], parts[1], parts[-1]
        self.assertEqual(owner, "root/root", f"Non-root owner in {line}")
        self.assertNotIn("s", mode.lower(), f"Unexpected SUID/SGID in {line}")
        file_modes[path.lstrip("./")] = mode

      for rel_exec in build_deb.ZENZ_EXECUTABLES:
        self.assertEqual(
            file_modes.get(rel_exec),
            "-rwxr-xr-x",
            f"Missing or wrong mode for {rel_exec}",
        )

      expected_zenz_0644 = (
          "usr/lib/mozkey/ZenzRuntime/models/zenz-v3.2-small-Q5_K_M.gguf",
          "usr/share/doc/mozkey/zenz/Apache-2.0.txt",
          "usr/share/doc/mozkey/zenz/llama.cpp-MIT.txt",
          "usr/share/doc/mozkey/zenz/zenz-v3.2-small-gguf.txt",
          "usr/share/doc/mozkey/zenz/THIRD_PARTY_NOTICES.md",
      )
      for rel_file in expected_zenz_0644:
        self.assertEqual(
            file_modes.get(rel_file),
            "-rw-r--r--",
            f"Missing or wrong mode for {rel_file}",
        )

      copyright_text = (DEBIAN13_DIR / "templates/copyright").read_text(
          encoding="utf-8"
      )
      self.assertIn("/usr/share/doc/mozkey/zenz/llama.cpp-MIT.txt", copyright_text)
      self.assertIn("/usr/share/doc/mozkey/zenz/Apache-2.0.txt", copyright_text)

  def test_build_deb_zenz_missing_file_rejected(self) -> None:
    for omitted in (
        "mozc_zenz_launcher",
        "mozc_zenz_scorer",
        "mozc_zenz_guard",
        "llama-server",
        "models/zenz-v3.2-small-Q5_K_M.gguf",
    ):
      with self.subTest(omitted=omitted):
        with tempfile.TemporaryDirectory() as tmp:
          tmp_path = Path(tmp)
          zip_path = tmp_path / "mozc.zip"
          zenz_dir = tmp_path / "zenz_runtime"
          _create_synthetic_mozc_zip(zip_path)
          _create_synthetic_zenz_runtime_dir(zenz_dir, omit={omitted})
          with self.assertRaises(ValueError):
            build_deb.build_deb(
                mozc_zip=zip_path,
                output_dir=tmp_path / "out",
                arch="amd64",
                skip_shlibdeps=True,
                zenz_runtime_dir=zenz_dir,
                skip_zenz_model_hash=True,
            )

  def test_build_deb_zenz_symlink_rejected(self) -> None:
    with tempfile.TemporaryDirectory() as tmp:
      tmp_path = Path(tmp)
      zip_path = tmp_path / "mozc.zip"
      zenz_dir = tmp_path / "zenz_runtime"
      _create_synthetic_mozc_zip(zip_path)
      _create_synthetic_zenz_runtime_dir(zenz_dir, omit={"llama-server"})
      (zenz_dir / "llama-server").symlink_to("/bin/sh")
      with self.assertRaises(ValueError):
        build_deb.build_deb(
            mozc_zip=zip_path,
            output_dir=tmp_path / "out",
            arch="amd64",
            skip_shlibdeps=True,
            zenz_runtime_dir=zenz_dir,
            skip_zenz_model_hash=True,
        )

  def test_build_deb_zenz_model_sha256_mismatch_rejected(self) -> None:
    with tempfile.TemporaryDirectory() as tmp:
      tmp_path = Path(tmp)
      zip_path = tmp_path / "mozc.zip"
      zenz_dir = tmp_path / "zenz_runtime"
      _create_synthetic_mozc_zip(zip_path)
      _create_synthetic_zenz_runtime_dir(zenz_dir)
      with self.assertRaisesRegex(ValueError, "SHA-256 mismatch"):
        build_deb.build_deb(
            mozc_zip=zip_path,
            output_dir=tmp_path / "out",
            arch="amd64",
            skip_shlibdeps=True,
            zenz_runtime_dir=zenz_dir,
            skip_zenz_model_hash=False,
        )

  def test_build_deb_require_zenz_without_dir_rejected(self) -> None:
    with tempfile.TemporaryDirectory() as tmp:
      tmp_path = Path(tmp)
      zip_path = tmp_path / "mozc.zip"
      _create_synthetic_mozc_zip(zip_path)
      with self.assertRaises(ValueError):
        build_deb.build_deb(
            mozc_zip=zip_path,
            output_dir=tmp_path / "out",
            arch="amd64",
            skip_shlibdeps=True,
            require_zenz=True,
        )

  def test_shell_scripts_syntax(self) -> None:
    subprocess.run(
        ["bash", "-n", str(DEBIAN13_DIR / "install.sh")], check=True
    )
    for script_name in ("postinst", "postrm"):
      subprocess.run(
          ["sh", "-n", str(DEBIAN13_DIR / "templates" / script_name)],
          check=True,
      )

  def test_install_sh_candidate_mode_check_and_help(self) -> None:
    install_sh = DEBIAN13_DIR / "install.sh"
    help_res = subprocess.run(
        [str(install_sh), "--help"], check=True, capture_output=True, text=True
    )
    self.assertIn("--candidate-mode", help_res.stdout)

    with tempfile.TemporaryDirectory() as rt_tmp:
      os.chmod(rt_tmp, 0o700)
      env = os.environ.copy()
      env["XDG_RUNTIME_DIR"] = rt_tmp
      check_res = subprocess.run(
          [str(install_sh), "--check"],
          env=env,
          check=True,
          capture_output=True,
          text=True,
      )
      self.assertIn("XDG_SESSION_TYPE:", check_res.stdout)
      self.assertIn("ZenzRuntime", check_res.stdout)
      self.assertIn("XDG_RUNTIME_DIR:", check_res.stdout)
      self.assertIn("mode=0700", check_res.stdout)

    with tempfile.TemporaryDirectory() as tmp:
      env = os.environ.copy()
      env["XDG_CONFIG_HOME"] = tmp
      config_file = Path(tmp) / "mozkey/ibus_config.textproto"

      subprocess.run(
          [str(install_sh), "--candidate-mode", "ibus"],
          env=env,
          check=True,
          capture_output=True,
          text=True,
      )
      text = config_file.read_text(encoding="utf-8")
      self.assertIn('name : "mozkey-jp"', text)
      self.assertIn("enabled : False", text)

      config_file.write_text(
          text + "\n# user-custom-marker\n", encoding="utf-8"
      )
      subprocess.run(
          [str(install_sh), "--candidate-mode", "auto"],
          env=env,
          check=True,
          capture_output=True,
          text=True,
      )
      updated = config_file.read_text(encoding="utf-8")
      self.assertIn("enabled : True", updated)
      self.assertIn("# user-custom-marker", updated)

      bad_res = subprocess.run(
          [str(install_sh), "--candidate-mode", "invalid"],
          env=env,
          capture_output=True,
          text=True,
      )
      self.assertNotEqual(bad_res.returncode, 0)


class TestBuildZenzRuntime(unittest.TestCase):

  def test_load_lockfile_and_verify_repo_patches(self) -> None:
    lock_data = build_zenz_runtime.load_lockfile(
        REPO_ROOT / "src/zenz_runtime/llama_runtime.lock.json"
    )
    self.assertEqual(
        lock_data["model"]["file"], "zenz-v3.2-small-Q5_K_M.gguf"
    )
    self.assertRegex(lock_data["model"]["sha256"], r"^[0-9A-Fa-f]{64}$")
    self.assertRegex(
        lock_data["macos"]["upstream"]["commit"], r"^[0-9a-f]{40}$"
    )

    tok, dual, linux_overlay = build_zenz_runtime.verify_repo_patches(
        lock_data, repo_root=REPO_ROOT
    )
    self.assertTrue(tok.is_file())
    self.assertTrue(dual.is_file())
    self.assertTrue(linux_overlay.is_file())
    self.assertEqual(
        linux_overlay.name, "llama-server-mozkey-linux-dual-liveness.patch"
    )

    url = build_zenz_runtime.build_model_download_url(lock_data)
    self.assertTrue(url.startswith("https://huggingface.co/"))
    self.assertTrue(url.endswith("?download=true"))

  def test_verify_file_sha256_mismatch_raises(self) -> None:
    with tempfile.TemporaryDirectory() as tmp:
      sample = Path(tmp) / "sample.patch"
      sample.write_bytes(b"tampered")
      with self.assertRaisesRegex(ValueError, "SHA-256 mismatch"):
        build_zenz_runtime.verify_file_sha256(sample, "0" * 64, "sample")

  def test_verify_cmake_cache(self) -> None:
    with tempfile.TemporaryDirectory() as tmp:
      cache = Path(tmp) / "CMakeCache.txt"
      cache.write_text(
          "LLAMA_BUILD_UI:BOOL=OFF\n"
          "LLAMA_USE_PREBUILT_UI:BOOL=OFF\n"
          "LLAMA_CURL:BOOL=OFF\n",
          encoding="utf-8",
      )
      build_zenz_runtime.verify_cmake_cache(cache)

      cache.write_text(
          "LLAMA_BUILD_UI:BOOL=ON\nLLAMA_USE_PREBUILT_UI:BOOL=OFF\n",
          encoding="utf-8",
      )
      with self.assertRaises(RuntimeError):
        build_zenz_runtime.verify_cmake_cache(cache)

      cache.write_text(
          "LLAMA_BUILD_UI:BOOL=OFF\n"
          "LLAMA_USE_PREBUILT_UI:BOOL=OFF\n"
          "LLAMA_CURL:BOOL=ON\n",
          encoding="utf-8",
      )
      with self.assertRaises(RuntimeError):
        build_zenz_runtime.verify_cmake_cache(cache)

  def test_verify_binary_markers(self) -> None:
    with tempfile.TemporaryDirectory() as tmp:
      bin_path = Path(tmp) / "llama-server"
      bin_path.write_bytes(
          b"\x7fELF...gpt2-small-japanese-char...--mozkey-zenz-dual-liveness-v1"
      )
      build_zenz_runtime.verify_binary_markers(bin_path)

      bin_path.write_bytes(b"\x7fELF...gpt2-small-japanese-char")
      with self.assertRaises(RuntimeError):
        build_zenz_runtime.verify_binary_markers(bin_path)

  def test_stage_model_local_source_verified_and_mismatch_rejected(self) -> None:
    with tempfile.TemporaryDirectory() as tmp:
      tmp_path = Path(tmp)
      payload = b"synthetic-gguf-model-bytes"
      expected_hex = hashlib.sha256(payload).hexdigest().upper()
      src_model = tmp_path / "cached.gguf"
      src_model.write_bytes(payload)

      lock_data = {
          "model": {
              "repository": "example/repo",
              "revision": "deadbeef",
              "remote_file": "model.gguf",
              "file": "zenz-v3.2-small-Q5_K_M.gguf",
              "sha256": expected_hex,
          }
      }
      out_dir = tmp_path / "out"
      staged = build_zenz_runtime.stage_model(
          lock_data=lock_data, output_dir=out_dir, model_source=src_model
      )
      self.assertEqual(staged, out_dir / "models/zenz-v3.2-small-Q5_K_M.gguf")
      self.assertEqual(stat.S_IMODE(staged.stat().st_mode), 0o644)

      bad_lock = {
          "model": {**lock_data["model"], "sha256": "f" * 64},
      }
      bad_out = tmp_path / "bad_out"
      with self.assertRaisesRegex(ValueError, "SHA-256 mismatch"):
        build_zenz_runtime.stage_model(
            lock_data=bad_lock, output_dir=bad_out, model_source=src_model
        )
      self.assertFalse(
          (bad_out / "models/zenz-v3.2-small-Q5_K_M.gguf").exists()
      )


if __name__ == "__main__":
  unittest.main()
