#!/usr/bin/env python3
"""Build llama-server and stage the pinned Zenz GGUF model for Debian 13."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from typing import Any
import urllib.request

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_LOCK_FILE = REPO_ROOT / "src/zenz_runtime/llama_runtime.lock.json"
LINUX_DUAL_LIVENESS_PATCH_REL = (
    "src/unix/zenz_runtime/patches/llama-server-mozkey-linux-dual-liveness.patch"
)

REQUIRED_BINARY_MARKERS = (
    b"gpt2-small-japanese-char",
    b"--mozkey-zenz-dual-liveness-v1",
)

CMAKE_FLAGS = (
    "-DCMAKE_BUILD_TYPE=Release",
    "-DBUILD_SHARED_LIBS=OFF",
    "-DGGML_BLAS=OFF",
    "-DGGML_CCACHE=OFF",
    "-DGGML_CPU_KLEIDIAI=OFF",
    "-DGGML_NATIVE=OFF",
    "-DGGML_OPENMP=OFF",
    "-DGGML_METAL=OFF",
    "-DGGML_ACCELERATE=OFF",
    "-DLLAMA_BUILD_COMMON=ON",
    "-DLLAMA_BUILD_EXAMPLES=OFF",
    "-DLLAMA_BUILD_MTMD=OFF",
    "-DLLAMA_BUILD_SERVER=ON",
    "-DLLAMA_BUILD_TESTS=OFF",
    "-DLLAMA_BUILD_TOOLS=ON",
    "-DLLAMA_BUILD_UI=OFF",
    "-DLLAMA_CURL=OFF",
    "-DLLAMA_LLGUIDANCE=OFF",
    "-DLLAMA_OPENSSL=OFF",
    "-DLLAMA_SUBPROCESS=ON",
    "-DLLAMA_USE_PREBUILT_UI=OFF",
    "-DLLAMA_USE_SYSTEM_GGML=OFF",
)


def sha256_file(path: Path) -> str:
  digest = hashlib.sha256()
  with open(path, "rb") as f:
    for chunk in iter(lambda: f.read(1024 * 1024), b""):
      digest.update(chunk)
  return digest.hexdigest()


def verify_file_sha256(path: Path, expected_hex: str, label: str) -> str:
  actual = sha256_file(path)
  if actual.lower() != expected_hex.strip().lower():
    raise ValueError(
        f"SHA-256 mismatch for {label} ({path}): "
        f"expected {expected_hex.strip().lower()}, got {actual.lower()}"
    )
  return actual


def load_lockfile(lock_path: Path = DEFAULT_LOCK_FILE) -> dict[str, Any]:
  if not lock_path.is_file():
    raise FileNotFoundError(f"Lock file not found: {lock_path}")
  data = json.loads(lock_path.read_text(encoding="utf-8"))

  for section in ("model", "patches", "macos"):
    if not isinstance(data.get(section), dict):
      raise ValueError(f"Missing or invalid '{section}' section in {lock_path}")

  model = data["model"]
  for key in ("repository", "revision", "remote_file", "file", "sha256"):
    if not isinstance(model.get(key), str) or not model[key].strip():
      raise ValueError(f"Missing or invalid 'model.{key}' in {lock_path}")

  patches = data["patches"]
  for patch_name in ("tokenizer", "dual_liveness"):
    entry = patches.get(patch_name)
    if not isinstance(entry, dict):
      raise ValueError(f"Missing 'patches.{patch_name}' in {lock_path}")
    for key in ("file", "sha256"):
      if not isinstance(entry.get(key), str) or not entry[key].strip():
        raise ValueError(
            f"Missing or invalid 'patches.{patch_name}.{key}' in {lock_path}"
        )

  upstream = data["macos"].get("upstream")
  if not isinstance(upstream, dict):
    raise ValueError(f"Missing 'macos.upstream' in {lock_path}")
  for key in ("repository", "commit"):
    if not isinstance(upstream.get(key), str) or not upstream[key].strip():
      raise ValueError(f"Missing or invalid 'macos.upstream.{key}' in {lock_path}")

  return data


def verify_repo_patches(
    lock_data: dict[str, Any], repo_root: Path = REPO_ROOT
) -> tuple[Path, Path, Path]:
  patches = lock_data["patches"]

  tokenizer_path = repo_root / patches["tokenizer"]["file"]
  if not tokenizer_path.is_file() or tokenizer_path.is_symlink():
    raise FileNotFoundError(f"Tokenizer patch not found: {tokenizer_path}")
  verify_file_sha256(
      tokenizer_path, patches["tokenizer"]["sha256"], "patches.tokenizer"
  )

  dual_liveness_path = repo_root / patches["dual_liveness"]["file"]
  if not dual_liveness_path.is_file() or dual_liveness_path.is_symlink():
    raise FileNotFoundError(
        f"Dual liveness patch not found: {dual_liveness_path}"
    )
  verify_file_sha256(
      dual_liveness_path,
      patches["dual_liveness"]["sha256"],
      "patches.dual_liveness",
  )

  linux_overlay_path = repo_root / LINUX_DUAL_LIVENESS_PATCH_REL
  if not linux_overlay_path.is_file() or linux_overlay_path.is_symlink():
    raise FileNotFoundError(
        f"Linux dual liveness overlay patch not found: {linux_overlay_path}"
    )

  return tokenizer_path, dual_liveness_path, linux_overlay_path


def verify_cmake_cache(cache_path: Path) -> None:
  if not cache_path.is_file():
    raise FileNotFoundError(f"CMakeCache.txt not found: {cache_path}")
  lines = {
      line.strip()
      for line in cache_path.read_text(encoding="utf-8", errors="replace").splitlines()
      if line.strip() and not line.lstrip().startswith(("#", "//"))
  }

  for required in ("LLAMA_BUILD_UI:BOOL=OFF", "LLAMA_USE_PREBUILT_UI:BOOL=OFF"):
    if required not in lines:
      raise RuntimeError(
          f"CMakeCache.txt verification failed: missing {required!r}"
      )

  curl_lines = [line for line in lines if line.startswith("LLAMA_CURL:BOOL=")]
  if curl_lines and "LLAMA_CURL:BOOL=OFF" not in curl_lines:
    raise RuntimeError(
        f"CMakeCache.txt verification failed: expected LLAMA_CURL:BOOL=OFF, got {curl_lines}"
    )


def verify_binary_markers(binary_path: Path) -> None:
  if not binary_path.is_file():
    raise FileNotFoundError(f"Built llama-server binary not found: {binary_path}")
  data = binary_path.read_bytes()
  missing = [m.decode("ascii") for m in REQUIRED_BINARY_MARKERS if m not in data]
  if missing:
    raise RuntimeError(
        "Built llama-server is missing required Mozkey patch markers: "
        + ", ".join(missing)
    )


def _run(cmd: list[str], cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
  return subprocess.run(cmd, cwd=cwd, check=True, text=True)


def build_llama_server(
    lock_data: dict[str, Any],
    output_dir: Path,
    work_dir: Path,
    jobs: int,
    repo_root: Path = REPO_ROOT,
) -> Path:
  tokenizer_patch, dual_liveness_patch, linux_overlay_patch = (
      verify_repo_patches(lock_data, repo_root=repo_root)
  )

  upstream = lock_data["macos"]["upstream"]
  repo_url = upstream["repository"]
  pinned_commit = upstream["commit"].strip()

  work_dir.mkdir(parents=True, exist_ok=True)
  src_dir = work_dir / "llama.cpp"
  build_dir = work_dir / "build"

  if src_dir.exists():
    shutil.rmtree(src_dir)
  if build_dir.exists():
    shutil.rmtree(build_dir)

  src_dir.mkdir(parents=True, exist_ok=True)
  _run(["git", "init"], cwd=src_dir)
  _run(["git", "remote", "add", "origin", repo_url], cwd=src_dir)
  _run(["git", "fetch", "--depth", "1", "origin", pinned_commit], cwd=src_dir)
  _run(["git", "checkout", "--detach", "FETCH_HEAD"], cwd=src_dir)

  actual_head = subprocess.run(
      ["git", "rev-parse", "HEAD"],
      cwd=src_dir,
      check=True,
      capture_output=True,
      text=True,
  ).stdout.strip()
  if actual_head.lower() != pinned_commit.lower():
    raise RuntimeError(
        f"Checked-out llama.cpp commit mismatch: expected {pinned_commit}, got {actual_head}"
    )

  # Apply patches in exact required order.
  _run(["git", "apply", str(tokenizer_patch)], cwd=src_dir)
  _run(["git", "apply", str(dual_liveness_patch)], cwd=src_dir)
  _run(["git", "apply", "--unidiff-zero", str(linux_overlay_patch)], cwd=src_dir)

  generator = "Ninja" if shutil.which("ninja") else "Unix Makefiles"
  cmake_cmd = [
      "cmake",
      "-S",
      str(src_dir),
      "-B",
      str(build_dir),
      "-G",
      generator,
      *CMAKE_FLAGS,
  ]
  _run(cmake_cmd)

  verify_cmake_cache(build_dir / "CMakeCache.txt")

  _run([
      "cmake",
      "--build",
      str(build_dir),
      "--target",
      "llama-server",
      "--parallel",
      str(jobs),
  ])

  built_bin = build_dir / "bin" / "llama-server"
  verify_binary_markers(built_bin)

  output_dir.mkdir(parents=True, exist_ok=True)
  staged_bin = output_dir / "llama-server"
  shutil.copyfile(built_bin, staged_bin)
  os.chmod(staged_bin, 0o755)
  return staged_bin


def build_model_download_url(lock_data: dict[str, Any]) -> str:
  model = lock_data["model"]
  return (
      f"https://huggingface.co/{model['repository']}/resolve/"
      f"{model['revision']}/{model['remote_file']}?download=true"
  )


def _download_file(url: str, dest: Path) -> None:
  if shutil.which("curl"):
    _run(["curl", "-fsSL", "--retry", "3", "--output", str(dest), url])
    return

  req = urllib.request.Request(
      url,
      headers={"User-Agent": "mozkey-debian13-zenz-builder/1.0"},
  )
  with urllib.request.urlopen(req) as resp, open(dest, "wb") as out:
    shutil.copyfileobj(resp, out)


def stage_model(
    lock_data: dict[str, Any],
    output_dir: Path,
    model_source: Path | None = None,
) -> Path:
  if model_source is None:
    env_source = os.environ.get("MOZKEY_ZENZ_MODEL_SOURCE", "").strip()
    if env_source:
      model_source = Path(env_source)

  model = lock_data["model"]
  model_filename = model["file"]
  expected_sha256 = model["sha256"]

  models_dir = output_dir / "models"
  models_dir.mkdir(parents=True, exist_ok=True)
  os.chmod(models_dir, 0o755)

  dst_path = models_dir / model_filename
  tmp_path = models_dir / f".{model_filename}.tmp.{os.getpid()}"

  try:
    if model_source is not None:
      if not model_source.is_file():
        raise FileNotFoundError(f"Model source file not found: {model_source}")
      shutil.copyfile(model_source, tmp_path)
    else:
      url = build_model_download_url(lock_data)
      _download_file(url, tmp_path)

    verify_file_sha256(tmp_path, expected_sha256, f"model ({model_filename})")
    os.chmod(tmp_path, 0o644)
    os.replace(tmp_path, dst_path)
  finally:
    if tmp_path.exists():
      tmp_path.unlink()

  return dst_path


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
  parser = argparse.ArgumentParser(
      description=(
          "Build patched llama-server and stage the pinned Zenz GGUF model "
          "for Debian 13 Mozkey packaging."
      )
  )
  parser.add_argument(
      "--output-dir",
      type=Path,
      required=True,
      help="Directory to stage llama-server (0755) and models/<gguf> (0644).",
  )
  parser.add_argument(
      "--work-dir",
      type=Path,
      default=None,
      help="Working directory for cloning and building llama.cpp (default: temp dir).",
  )
  parser.add_argument(
      "--model-source",
      type=Path,
      default=None,
      help=(
          "Local cached GGUF model file to copy instead of downloading from "
          "Hugging Face (also checks MOZKEY_ZENZ_MODEL_SOURCE; SHA-256 is always verified)."
      ),
  )
  parser.add_argument(
      "--skip-model",
      action="store_true",
      help="Skip downloading/staging the GGUF model.",
  )
  parser.add_argument(
      "--skip-llama-build",
      action="store_true",
      help="Skip building llama-server.",
  )
  parser.add_argument(
      "--jobs",
      type=int,
      default=os.cpu_count() or 2,
      help="Parallel build jobs for CMake/Ninja/Make (default: CPU count or 2).",
  )
  parser.add_argument(
      "--lock-file",
      type=Path,
      default=DEFAULT_LOCK_FILE,
      help="Path to llama_runtime.lock.json (default: src/zenz_runtime/llama_runtime.lock.json).",
  )
  return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
  args = parse_args(argv)
  if args.jobs < 1:
    raise ValueError(f"--jobs must be >= 1, got {args.jobs}")

  lock_data = load_lockfile(args.lock_file)
  args.output_dir.mkdir(parents=True, exist_ok=True)

  if not args.skip_llama_build:
    if args.work_dir is not None:
      staged_bin = build_llama_server(
          lock_data=lock_data,
          output_dir=args.output_dir,
          work_dir=args.work_dir,
          jobs=args.jobs,
      )
    else:
      with tempfile.TemporaryDirectory(prefix="mozkey-zenz-build-") as tmp:
        staged_bin = build_llama_server(
            lock_data=lock_data,
            output_dir=args.output_dir,
            work_dir=Path(tmp),
            jobs=args.jobs,
        )
    print(f"Staged llama-server: {staged_bin}")

  if not args.skip_model:
    staged_model = stage_model(
        lock_data=lock_data,
        output_dir=args.output_dir,
        model_source=args.model_source,
    )
    print(f"Staged model: {staged_model}")

  return 0


if __name__ == "__main__":
  sys.exit(main())
