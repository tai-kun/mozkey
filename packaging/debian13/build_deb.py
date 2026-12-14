#!/usr/bin/env python3
"""Build a Debian 13 (.deb) package for Mozkey from Bazel's mozc.zip."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import zipfile

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT_DIR = Path(__file__).resolve().parent
TEMPLATES_DIR = SCRIPT_DIR / "templates"

REQUIRED_EXECUTABLES = (
    "usr/lib/mozkey/mozc_server",
    "usr/lib/mozkey/mozc_tool",
    "usr/lib/mozkey/mozc_renderer",
    "usr/lib/ibus-mozkey/ibus-engine-mozkey",
)

REQUIRED_DATA_FILES = (
    "usr/share/ibus/component/mozkey.xml",
    "usr/share/ibus-mozkey/product_icon.png",
)

IBUS_SETUP_DESKTOP_FILES = (
    "ibus-setup-mozkey-jp.desktop",
    "ibus-setup-mozkey-on.desktop",
    "ibus-setup-mozkey-off.desktop",
)

BUNDLED_LICENSE_DOCS = (
    ("LICENSE", "LICENSE"),
    ("THIRD_PARTY_NOTICES.md", "THIRD_PARTY_NOTICES.md"),
    ("src/data/installer/DICTIONARY_NOTICES.md", "DICTIONARY_NOTICES.md"),
    ("src/data/installer/SudachiDict-LEGAL.txt", "SudachiDict-LEGAL.txt"),
)

ZENZ_RUNTIME_STAGE_PREFIX = "usr/lib/mozkey/ZenzRuntime"
ZENZ_EXECUTABLE_NAMES = (
    "mozc_zenz_launcher",
    "mozc_zenz_scorer",
    "mozc_zenz_guard",
    "llama-server",
)
ZENZ_EXECUTABLES = tuple(
    f"{ZENZ_RUNTIME_STAGE_PREFIX}/{name}" for name in ZENZ_EXECUTABLE_NAMES
)
ZENZ_LICENSE_DOCS = (
    (
        "src/mac/installer/zenz_runtime/licenses/Apache-2.0.txt",
        "Apache-2.0.txt",
    ),
    (
        "src/mac/installer/zenz_runtime/licenses/llama.cpp-MIT.txt",
        "llama.cpp-MIT.txt",
    ),
    (
        "src/mac/installer/zenz_runtime/licenses/zenz-v3.2-small-gguf.txt",
        "zenz-v3.2-small-gguf.txt",
    ),
    (
        "src/mac/installer/zenz_runtime/licenses/THIRD_PARTY_NOTICES.md",
        "THIRD_PARTY_NOTICES.md",
    ),
)

BASE_DEPENDS = ("ibus", "qt6-wayland")

_DEBIAN_REVISION_RE = re.compile(r"^[0-9A-Za-z.+~]+$")
_DEBIAN_ARCH_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")


def sha256_file(path: Path) -> str:
  digest = hashlib.sha256()
  with open(path, "rb") as f:
    for chunk in iter(lambda: f.read(1024 * 1024), b""):
      digest.update(chunk)
  return digest.hexdigest()


def read_zenz_model_metadata(repo_root: Path) -> tuple[str, str]:
  lock_path = repo_root / "src/zenz_runtime/llama_runtime.lock.json"
  if not lock_path.is_file():
    raise FileNotFoundError(f"Zenz runtime lock file not found: {lock_path}")
  data = json.loads(lock_path.read_text(encoding="utf-8"))
  model = data.get("model")
  if not isinstance(model, dict):
    raise ValueError(f"Missing 'model' section in {lock_path}")
  model_file = model.get("file")
  model_sha256 = model.get("sha256")
  if not isinstance(model_file, str) or not model_file.strip():
    raise ValueError(f"Missing 'model.file' in {lock_path}")
  if not isinstance(model_sha256, str) or not model_sha256.strip():
    raise ValueError(f"Missing 'model.sha256' in {lock_path}")
  return model_file.strip(), model_sha256.strip()


def read_mozkey_version(version_bzl: Path) -> str:
  content = version_bzl.read_text(encoding="utf-8")
  parts: dict[str, str] = {}
  for key in (
      "MOZKEY_RELEASE_VERSION_MAJOR",
      "MOZKEY_RELEASE_VERSION_MINOR",
      "MOZKEY_RELEASE_VERSION_PATCH",
  ):
    match = re.search(rf"^\s*{key}\s*=\s*(\d+)\s*$", content, re.MULTILINE)
    if not match:
      raise ValueError(f"Could not find {key} in {version_bzl}")
    parts[key] = match.group(1)
  return (
      f"{parts['MOZKEY_RELEASE_VERSION_MAJOR']}."
      f"{parts['MOZKEY_RELEASE_VERSION_MINOR']}."
      f"{parts['MOZKEY_RELEASE_VERSION_PATCH']}"
  )


def detect_debian_arch() -> str:
  result = subprocess.run(
      ["dpkg", "--print-architecture"],
      check=True,
      capture_output=True,
      text=True,
  )
  arch = result.stdout.strip()
  if not _DEBIAN_ARCH_RE.fullmatch(arch):
    raise ValueError(f"Unexpected Debian architecture from dpkg: {arch!r}")
  return arch


def _validate_zip_member_path(name: str, dest_root: Path) -> Path:
  if "\x00" in name:
    raise ValueError(f"Zip entry contains NUL byte: {name!r}")
  if "\\" in name:
    raise ValueError(f"Zip entry contains backslash: {name!r}")
  if name.startswith("/"):
    raise ValueError(f"Zip entry uses absolute path: {name!r}")

  parts = [p for p in name.split("/") if p not in ("", ".")]
  if any(p == ".." for p in parts):
    raise ValueError(f"Zip entry attempts path traversal: {name!r}")
  if not parts:
    return dest_root

  candidate = dest_root.joinpath(*parts)
  resolved_root = dest_root.resolve()
  resolved_candidate = candidate.resolve(strict=False)
  try:
    resolved_candidate.relative_to(resolved_root)
  except ValueError as exc:
    raise ValueError(
        f"Zip entry escapes staging directory: {name!r}"
    ) from exc
  return candidate


def safe_extract_zip(zip_path: Path, stage_dir: Path) -> None:
  with zipfile.ZipFile(zip_path, "r") as zf:
    for info in zf.infolist():
      # Reject symlinks and special device/FIFO entries from archive metadata.
      unix_mode = info.external_attr >> 16
      file_type = stat.S_IFMT(unix_mode)
      if file_type not in (0, stat.S_IFREG, stat.S_IFDIR):
        raise ValueError(
            f"Unsupported zip entry type ({oct(file_type)}): {info.filename!r}"
        )

      target = _validate_zip_member_path(info.filename, stage_dir)
      if info.is_dir():
        target.mkdir(parents=True, exist_ok=True)
        continue

      target.parent.mkdir(parents=True, exist_ok=True)
      with zf.open(info, "r") as src, open(target, "wb") as dst:
        shutil.copyfileobj(src, dst)


def validate_and_normalize_payload(stage_dir: Path) -> None:
  missing: list[str] = []
  for rel in REQUIRED_EXECUTABLES + REQUIRED_DATA_FILES:
    path = stage_dir / rel
    if not path.is_file() or path.is_symlink():
      missing.append(rel)

  icons_dir = stage_dir / "usr/share/icons/mozkey"
  if not icons_dir.is_dir() or not any(
      p.is_file() for p in icons_dir.rglob("*")
  ):
    missing.append("usr/share/icons/mozkey/*")

  ibus_icons_dir = stage_dir / "usr/share/ibus-mozkey"
  if not ibus_icons_dir.is_dir() or not any(
      p.is_file() for p in ibus_icons_dir.glob("*.png")
  ):
    missing.append("usr/share/ibus-mozkey/*.png")

  if missing:
    raise ValueError(
        "Missing required Mozkey payload files in mozc.zip: "
        + ", ".join(missing)
    )

  exec_set = set(REQUIRED_EXECUTABLES)
  for root, dirs, files in os.walk(stage_dir):
    root_path = Path(root)
    os.chmod(root_path, 0o755)
    for d in dirs:
      os.chmod(root_path / d, 0o755)
    for f in files:
      fpath = root_path / f
      if fpath.is_symlink():
        raise ValueError(f"Unexpected symlink in payload: {fpath}")
      rel = fpath.relative_to(stage_dir).as_posix()
      os.chmod(fpath, 0o755 if rel in exec_set else 0o644)


def stage_zenz_runtime(
    stage_dir: Path,
    zenz_runtime_dir: Path,
    repo_root: Path,
    skip_model_hash: bool = False,
) -> None:
  if not zenz_runtime_dir.is_dir():
    raise FileNotFoundError(
        f"Zenz runtime directory not found: {zenz_runtime_dir}"
    )

  model_file, expected_model_sha256 = read_zenz_model_metadata(repo_root)
  model_rel = f"models/{model_file}"

  models_src_dir = zenz_runtime_dir / "models"
  if models_src_dir.is_symlink():
    raise ValueError(
        f"Unexpected symlink in Zenz runtime directory: {models_src_dir}"
    )

  missing: list[str] = []
  symlinks: list[str] = []
  for rel in (*ZENZ_EXECUTABLE_NAMES, model_rel):
    src_path = zenz_runtime_dir / rel
    if src_path.is_symlink():
      symlinks.append(rel)
    elif not src_path.is_file():
      missing.append(rel)

  if symlinks:
    raise ValueError(
        "Unexpected symlinks in --zenz-runtime-dir: " + ", ".join(symlinks)
    )
  if missing:
    raise ValueError(
        "Missing required Zenz runtime files in --zenz-runtime-dir: "
        + ", ".join(missing)
    )

  model_src = zenz_runtime_dir / model_rel
  if not skip_model_hash:
    actual_sha256 = sha256_file(model_src)
    if actual_sha256.lower() != expected_model_sha256.lower():
      raise ValueError(
          f"SHA-256 mismatch for Zenz model ({model_src}): "
          f"expected {expected_model_sha256.lower()}, got {actual_sha256.lower()}"
      )

  runtime_dst_dir = stage_dir / ZENZ_RUNTIME_STAGE_PREFIX
  models_dst_dir = runtime_dst_dir / "models"
  models_dst_dir.mkdir(parents=True, exist_ok=True)
  os.chmod(runtime_dst_dir, 0o755)
  os.chmod(models_dst_dir, 0o755)

  for name in ZENZ_EXECUTABLE_NAMES:
    dst = runtime_dst_dir / name
    shutil.copyfile(zenz_runtime_dir / name, dst)
    os.chmod(dst, 0o755)

  model_dst = models_dst_dir / model_file
  shutil.copyfile(model_src, model_dst)
  os.chmod(model_dst, 0o644)

  zenz_doc_dir = stage_dir / "usr/share/doc/mozkey/zenz"
  zenz_doc_dir.mkdir(parents=True, exist_ok=True)
  os.chmod(zenz_doc_dir, 0o755)
  for src_rel, dst_name in ZENZ_LICENSE_DOCS:
    src_path = repo_root / src_rel
    if not src_path.is_file():
      raise FileNotFoundError(
          f"Required Zenz license document not found: {src_path}"
      )
    dst_path = zenz_doc_dir / dst_name
    shutil.copyfile(src_path, dst_path)
    os.chmod(dst_path, 0o644)


def add_desktop_and_doc_files(stage_dir: Path, repo_root: Path) -> None:
  apps_dir = stage_dir / "usr/share/applications"
  apps_dir.mkdir(parents=True, exist_ok=True)
  os.chmod(apps_dir, 0o755)
  for desktop_name in (
      "mozkey-config.desktop",
      "mozkey-dictionary-tool.desktop",
  ):
    dst = apps_dir / desktop_name
    shutil.copyfile(TEMPLATES_DIR / desktop_name, dst)
    os.chmod(dst, 0o644)

  ibus_setup_template = TEMPLATES_DIR / "ibus-setup-mozkey.desktop"
  for desktop_name in IBUS_SETUP_DESKTOP_FILES:
    dst = apps_dir / desktop_name
    shutil.copyfile(ibus_setup_template, dst)
    os.chmod(dst, 0o644)

  doc_dir = stage_dir / "usr/share/doc/mozkey"
  doc_dir.mkdir(parents=True, exist_ok=True)
  os.chmod(doc_dir, 0o755)

  copyright_dst = doc_dir / "copyright"
  shutil.copyfile(TEMPLATES_DIR / "copyright", copyright_dst)
  os.chmod(copyright_dst, 0o644)

  for src_rel, dst_name in BUNDLED_LICENSE_DOCS:
    src_path = repo_root / src_rel
    if not src_path.is_file():
      raise FileNotFoundError(f"Required license document not found: {src_path}")
    dst_path = doc_dir / dst_name
    shutil.copyfile(src_path, dst_path)
    os.chmod(dst_path, 0o644)


def compute_shlibdeps(
    stage_dir: Path,
    arch: str,
    include_zenz: bool = False,
) -> list[str]:
  rel_binaries = list(REQUIRED_EXECUTABLES)
  if include_zenz:
    rel_binaries.extend(ZENZ_EXECUTABLES)
  binaries = [str(stage_dir / rel) for rel in rel_binaries]
  with tempfile.TemporaryDirectory(prefix="mozkey-shlibdeps-") as tmp:
    work_dir = Path(tmp)
    debian_dir = work_dir / "debian"
    debian_dir.mkdir(parents=True, exist_ok=True)
    # dpkg-shlibdeps requires a minimal debian/control in its working directory.
    (debian_dir / "control").write_text(
        f"Source: mozkey\n\nPackage: mozkey\nArchitecture: {arch}\n",
        encoding="utf-8",
    )
    result = subprocess.run(
        ["dpkg-shlibdeps", "-O", *binaries],
        cwd=work_dir,
        check=True,
        capture_output=True,
        text=True,
    )

  for line in result.stdout.splitlines():
    if line.startswith("shlibs:Depends="):
      raw = line.split("=", 1)[1].strip()
      if not raw:
        return []
      return [dep.strip() for dep in raw.split(",") if dep.strip()]
  raise RuntimeError(
      "dpkg-shlibdeps did not emit shlibs:Depends: "
      f"stdout={result.stdout!r}, stderr={result.stderr!r}"
  )


def compute_installed_size_kib(stage_dir: Path) -> int:
  total_kib = 0
  for root, _, files in os.walk(stage_dir):
    root_path = Path(root)
    rel_root = root_path.relative_to(stage_dir)
    if rel_root.parts and rel_root.parts[0] == "DEBIAN":
      continue
    for f in files:
      size = (root_path / f).stat().st_size
      total_kib += max(1, (size + 1023) // 1024)
  return max(1, total_kib)


def merge_depends(base: tuple[str, ...], shlibs: list[str]) -> str:
  seen: set[str] = set()
  ordered: list[str] = []
  for dep in [*base, *shlibs]:
    if dep not in seen:
      seen.add(dep)
      ordered.append(dep)
  return ", ".join(ordered)


def write_debian_metadata(
    stage_dir: Path,
    version: str,
    arch: str,
    depends: str,
    installed_size_kib: int,
) -> None:
  debian_dir = stage_dir / "DEBIAN"
  debian_dir.mkdir(parents=True, exist_ok=True)
  os.chmod(debian_dir, 0o755)

  template = (TEMPLATES_DIR / "control.in").read_text(encoding="utf-8")
  control_text = (
      template.replace("@VERSION@", version)
      .replace("@ARCH@", arch)
      .replace("@INSTALLED_SIZE@", str(installed_size_kib))
      .replace("@DEPENDS@", depends)
  )
  control_path = debian_dir / "control"
  control_path.write_text(control_text, encoding="utf-8")
  os.chmod(control_path, 0o644)

  for script_name in ("postinst", "postrm"):
    dst = debian_dir / script_name
    shutil.copyfile(TEMPLATES_DIR / script_name, dst)
    os.chmod(dst, 0o755)


def write_sha256_file(deb_path: Path) -> Path:
  digest = hashlib.sha256()
  with open(deb_path, "rb") as f:
    for chunk in iter(lambda: f.read(65536), b""):
      digest.update(chunk)
  sha_path = deb_path.with_name(deb_path.name + ".sha256")
  sha_path.write_text(f"{digest.hexdigest()}  {deb_path.name}\n", encoding="utf-8")
  return sha_path


def build_deb(
    mozc_zip: Path,
    output_dir: Path,
    package_revision: str = "1",
    arch: str | None = None,
    version_bzl: Path | None = None,
    repo_root: Path = REPO_ROOT,
    skip_shlibdeps: bool = False,
    zenz_runtime_dir: Path | None = None,
    skip_zenz_model_hash: bool = False,
    require_zenz: bool = False,
) -> tuple[Path, Path]:
  if not mozc_zip.is_file():
    raise FileNotFoundError(f"mozc.zip not found: {mozc_zip}")
  if require_zenz and zenz_runtime_dir is None:
    raise ValueError("--require-zenz was set, but --zenz-runtime-dir was not provided")
  if not _DEBIAN_REVISION_RE.fullmatch(package_revision):
    raise ValueError(f"Invalid --package-revision: {package_revision!r}")

  resolved_arch = arch if arch is not None else detect_debian_arch()
  if not _DEBIAN_ARCH_RE.fullmatch(resolved_arch):
    raise ValueError(f"Invalid --arch: {resolved_arch!r}")

  resolved_version_bzl = (
      version_bzl if version_bzl is not None else repo_root / "src/version.bzl"
  )
  release_version = read_mozkey_version(resolved_version_bzl)
  deb_version = f"{release_version}-{package_revision}~deb13u1"

  output_dir.mkdir(parents=True, exist_ok=True)
  deb_filename = f"mozkey_{deb_version}_{resolved_arch}.deb"
  deb_path = output_dir / deb_filename

  with tempfile.TemporaryDirectory(prefix="mozkey-deb-stage-") as tmp:
    stage_dir = Path(tmp) / "pkg"
    stage_dir.mkdir(mode=0o755)

    safe_extract_zip(mozc_zip, stage_dir)
    validate_and_normalize_payload(stage_dir)
    add_desktop_and_doc_files(stage_dir, repo_root)

    include_zenz = zenz_runtime_dir is not None
    if zenz_runtime_dir is not None:
      stage_zenz_runtime(
          stage_dir=stage_dir,
          zenz_runtime_dir=zenz_runtime_dir,
          repo_root=repo_root,
          skip_model_hash=skip_zenz_model_hash,
      )

    shlibs = (
        []
        if skip_shlibdeps
        else compute_shlibdeps(
            stage_dir, resolved_arch, include_zenz=include_zenz
        )
    )
    depends = merge_depends(BASE_DEPENDS, shlibs)
    installed_size_kib = compute_installed_size_kib(stage_dir)
    write_debian_metadata(
        stage_dir=stage_dir,
        version=deb_version,
        arch=resolved_arch,
        depends=depends,
        installed_size_kib=installed_size_kib,
    )

    subprocess.run(
        ["dpkg-deb", "--root-owner-group", "--build", str(stage_dir), str(deb_path)],
        check=True,
    )

  sha_path = write_sha256_file(deb_path)

  install_sh_src = SCRIPT_DIR / "install.sh"
  if install_sh_src.is_file():
    install_sh_dst = output_dir / "install.sh"
    shutil.copyfile(install_sh_src, install_sh_dst)
    os.chmod(install_sh_dst, 0o755)

  return deb_path, sha_path


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
  parser = argparse.ArgumentParser(
      description="Build a Debian 13 .deb package for Mozkey."
  )
  parser.add_argument(
      "--mozc-zip",
      type=Path,
      default=REPO_ROOT / "src/bazel-bin/unix/mozc.zip",
      help="Path to Bazel-built mozc.zip (default: src/bazel-bin/unix/mozc.zip)",
  )
  parser.add_argument(
      "--output-dir",
      type=Path,
      default=REPO_ROOT / "dist/debian13",
      help="Directory to write .deb, .sha256, and install.sh (default: dist/debian13)",
  )
  parser.add_argument(
      "--package-revision",
      default="1",
      help="Debian package revision number (default: 1)",
  )
  parser.add_argument(
      "--arch",
      default=None,
      help="Debian architecture override (default: dpkg --print-architecture)",
  )
  parser.add_argument(
      "--version-bzl",
      type=Path,
      default=None,
      help="Path to src/version.bzl (default: <repo>/src/version.bzl)",
  )
  parser.add_argument(
      "--zenz-runtime-dir",
      type=Path,
      default=None,
      help=(
          "Directory containing staged Zenz runtime assets "
          "(mozc_zenz_launcher, mozc_zenz_scorer, mozc_zenz_guard, "
          "llama-server, and models/zenz-v3.2-small-Q5_K_M.gguf)."
      ),
  )
  parser.add_argument(
      "--require-zenz",
      action="store_true",
      help="Fail if --zenz-runtime-dir is not provided.",
  )
  parser.add_argument(
      "--skip-zenz-model-hash",
      action="store_true",
      help="Skip Zenz GGUF model SHA-256 verification (strictly for unit tests).",
  )
  parser.add_argument(
      "--skip-shlibdeps",
      action="store_true",
      help="Skip dpkg-shlibdeps (strictly for unit tests with synthetic files)",
  )
  return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
  args = parse_args(argv)
  deb_path, sha_path = build_deb(
      mozc_zip=args.mozc_zip,
      output_dir=args.output_dir,
      package_revision=args.package_revision,
      arch=args.arch,
      version_bzl=args.version_bzl,
      skip_shlibdeps=args.skip_shlibdeps,
      zenz_runtime_dir=args.zenz_runtime_dir,
      skip_zenz_model_hash=args.skip_zenz_model_hash,
      require_zenz=args.require_zenz,
  )
  print(f"Built: {deb_path}")
  print(f"SHA256: {sha_path}")
  return 0


if __name__ == "__main__":
  sys.exit(main())
