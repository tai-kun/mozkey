#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

usage() {
  cat <<'EOF'
使い方: install.sh [オプション]

Debian 13 (Wayland) 向け Mozkey インストーラー / ヘルパー

オプション:
  --install [PATH]           指定した .deb をインストールします（省略時は同ディレクトリの mozkey_*.deb を自動検出）
  --uninstall                mozkey パッケージをアンインストールします（設定ファイルは保持）
  --purge                    mozkey パッケージを完全削除します（apt-get purge）
  --candidate-mode <auto|ibus>
                             候補ウィンドウの表示方式を切り替えます
                             auto: デフォルト（GNOME Wayland では mozc_renderer を使用）
                             ibus: IBus ネイティブ候補ウィンドウを強制使用
  --check                    OS・セッション・IBus・Mozkey・Zenz ランタイムの状態を診断します（読み取り専用）
  -h, --help                 このヘルプを表示します
EOF
}

run_root() {
  if [[ "${EUID}" -eq 0 ]]; then
    "$@"
  else
    sudo "$@"
  fi
}

refresh_user_ibus_cache() {
  if [[ "${EUID}" -ne 0 ]] && command -v ibus >/dev/null 2>&1; then
    ibus write-cache >/dev/null 2>&1 || true
  fi
}

check_debian13_notice() {
  if [[ -r /etc/os-release ]]; then
    # shellcheck source=/dev/null
    . /etc/os-release
    if [[ "${ID:-}" != "debian" || "${VERSION_ID:-}" != "13" ]]; then
      echo "注意: 検出された OS は '${PRETTY_NAME:-unknown}' です。本パッケージは Debian 13 (trixie) 向けにビルドされています。" >&2
    fi
  fi
}

resolve_default_deb() {
  local matches=()
  shopt -s nullglob
  matches=("${SCRIPT_DIR}"/mozkey_*.deb)
  shopt -u nullglob

  if [[ "${#matches[@]}" -eq 0 ]]; then
    echo "エラー: ${SCRIPT_DIR} に mozkey_*.deb が見つかりません。--install <path/to/mozkey.deb> で指定してください。" >&2
    exit 1
  fi
  if [[ "${#matches[@]}" -gt 1 ]]; then
    echo "エラー: 複数の mozkey_*.deb が見つかりました。--install <path/to/mozkey.deb> で 1 つ指定してください。" >&2
    printf '  %s\n' "${matches[@]}" >&2
    exit 1
  fi
  printf '%s\n' "${matches[0]}"
}

do_install() {
  local deb_input="${1:-}"
  if [[ -z "${deb_input}" ]]; then
    deb_input="$(resolve_default_deb)"
  fi

  if [[ ! -f "${deb_input}" ]]; then
    echo "エラー: .deb ファイルが見つかりません: ${deb_input}" >&2
    exit 1
  fi

  if ! command -v apt-get >/dev/null 2>&1; then
    echo "エラー: apt-get が見つかりません。Debian 系環境で実行してください。" >&2
    exit 1
  fi

  check_debian13_notice

  local deb_abs
  deb_abs="$(realpath "${deb_input}")"
  local sha_file="${deb_abs}.sha256"

  if [[ -f "${sha_file}" ]]; then
    echo "SHA-256 チェックサムを検証しています..."
    local deb_dir
    deb_dir="$(dirname "${deb_abs}")"
    (cd "${deb_dir}" && sha256sum -c "$(basename "${sha_file}")")
  fi

  echo "Mozkey をインストールしています: ${deb_abs}"
  run_root apt-get update
  run_root apt-get install -y "${deb_abs}"

  refresh_user_ibus_cache

  cat <<'EOF'

Mozkey のインストールが完了しました。

[ローカル Zenz LLM 変換補正について]
- 本パッケージにはローカル Zenz LLM 変換補正ランタイムが含まれており、デフォルトで有効です。
- ログイン後の初回変換時はモデルの読み込み（ウォームアップ）のため数秒かかる場合があります。

[次の手順 (GNOME Wayland)]
1. IBus を再起動するか、一度ログアウトして再ログインしてください:
     ibus restart
2. GNOME の「設定」→「キーボード」→「入力ソース」→「+」→「日本語」→「Mozkey」を追加してください。
   コマンドで確認・設定する場合（既存の入力ソース一覧を確認してから追加）:
     gsettings get org.gnome.desktop.input-sources sources
   例: 既存ソースに ('ibus', 'mozkey-jp') を含めて設定してください。
3. Wayland 環境で候補ウィンドウの表示位置などに問題がある場合は、ネイティブ IBus 候補ウィンドウへ切り替えられます:
     ./install.sh --candidate-mode ibus
EOF
}

do_uninstall() {
  local purge_mode="${1:-false}"
  if ! command -v apt-get >/dev/null 2>&1; then
    echo "エラー: apt-get が見つかりません。" >&2
    exit 1
  fi

  if [[ "${purge_mode}" == "true" ]]; then
    run_root apt-get purge -y mozkey
  else
    run_root apt-get remove -y mozkey
  fi

  refresh_user_ibus_cache
  echo "Mozkey の削除が完了しました。必要に応じて 'ibus restart' または再ログインを行ってください。"
}

write_default_ibus_config() {
  local target_file="$1"
  local enabled_val="$2"
  cat >"${target_file}" <<EOF
engines {
  name : "mozkey-jp"
  longname : "Mozkey"
  layout : "default"
  layout_variant : ""
  layout_option : ""
  rank : 80
  symbol : "あ"
}
engines {
  name : "mozkey-on"
  longname : "Mozkey:あ"
  layout : "default"
  layout_variant : ""
  layout_option : ""
  rank : 99
  symbol : "あ"
  composition_mode : HIRAGANA
}
engines {
  name : "mozkey-off"
  longname : "Mozkey:A_"
  layout : "default"
  layout_variant : ""
  layout_option : ""
  rank : 99
  symbol : "A"
  composition_mode : DIRECT
}
active_on_launch: False
mozc_renderer {
  enabled : ${enabled_val}
  compatible_wayland_desktop_names : ["GNOME"]
}
EOF
}

do_candidate_mode() {
  local mode="${1:-}"
  local enabled_val
  case "${mode}" in
    auto) enabled_val="True" ;;
    ibus) enabled_val="False" ;;
    *)
      echo "エラー: --candidate-mode には 'auto' または 'ibus' を指定してください（指定値: '${mode}'）。" >&2
      exit 1
      ;;
  esac

  local config_root="${XDG_CONFIG_HOME:-${HOME}/.config}"
  local config_dir="${config_root}/mozkey"
  local config_file="${config_dir}/ibus_config.textproto"

  if [[ -L "${config_file}" || -d "${config_file}" ]]; then
    echo "エラー: 設定ファイルパスが通常のファイルではありません: ${config_file}" >&2
    exit 1
  fi

  mkdir -p "${config_dir}"

  local tmp_file
  tmp_file="$(mktemp "${config_dir}/.ibus_config.textproto.XXXXXX")"
  trap 'rm -f "${tmp_file:-}"' EXIT

  if [[ ! -e "${config_file}" ]]; then
    write_default_ibus_config "${tmp_file}" "${enabled_val}"
  else
    # Update only mozc_renderer.enabled while preserving all other user settings.
    awk -v val="${enabled_val}" '
      BEGIN { in_block = 0; found_block = 0; replaced = 0 }
      /^[[:space:]]*mozc_renderer[[:space:]]*\{/ {
        in_block = 1
        found_block = 1
        print
        next
      }
      in_block && /^[[:space:]]*enabled[[:space:]]*:/ {
        print "  enabled : " val
        replaced = 1
        next
      }
      in_block && /^[[:space:]]*\}/ {
        if (!replaced) {
          print "  enabled : " val
          replaced = 1
        }
        in_block = 0
        print
        next
      }
      { print }
      END {
        if (!found_block) {
          print ""
          print "mozc_renderer {"
          print "  enabled : " val
          print "  compatible_wayland_desktop_names : [\"GNOME\"]"
          print "}"
        }
      }
    ' "${config_file}" >"${tmp_file}"
  fi

  chmod 0644 "${tmp_file}"
  mv "${tmp_file}" "${config_file}"
  trap - EXIT

  refresh_user_ibus_cache
  echo "候補ウィンドウモードを '${mode}' (mozc_renderer.enabled = ${enabled_val}) に更新しました: ${config_file}"
  echo "反映するには 'ibus restart' を実行するか再ログインしてください。"
}

check_zenz_runtime_status() {
  echo ""
  echo "=== Zenz ランタイム状態 ==="
  local zenz_dir="/usr/lib/mozkey/ZenzRuntime"
  local zenz_files=(
    "mozc_zenz_launcher"
    "mozc_zenz_scorer"
    "mozc_zenz_guard"
    "llama-server"
    "models/zenz-v3.2-small-Q5_K_M.gguf"
  )

  if [[ -d "${zenz_dir}" ]]; then
    echo "ZenzRuntime ディレクトリ: 存在 (${zenz_dir})"
    local missing_count=0
    local rel
    for rel in "${zenz_files[@]}"; do
      if [[ -f "${zenz_dir}/${rel}" && ! -L "${zenz_dir}/${rel}" ]]; then
        echo "  [OK] ${rel}"
      else
        echo "  [不足] ${rel}"
        missing_count=$((missing_count + 1))
      fi
    done
    if [[ "${missing_count}" -eq 0 ]]; then
      echo "ZenzRuntime ファイル構成: 正常 (全 5 ファイル確認済み)"
    else
      echo "ZenzRuntime ファイル構成: 不完全 (${missing_count} 件不足)"
    fi
  else
    echo "ZenzRuntime ディレクトリ: 未検出 (${zenz_dir})"
  fi

  local runtime_dir="${XDG_RUNTIME_DIR:-}"
  if [[ -z "${runtime_dir}" ]]; then
    echo "XDG_RUNTIME_DIR: <未設定> (警告: mozc_zenz_scorer には mode 0700・自ユーザー所有の XDG_RUNTIME_DIR が必要です)"
  elif [[ -L "${runtime_dir}" || ! -d "${runtime_dir}" ]]; then
    echo "XDG_RUNTIME_DIR: ${runtime_dir} (異常: 通常のディレクトリではありません)"
  else
    local mode owner current_uid
    mode="$(stat -c '%a' "${runtime_dir}" 2>/dev/null || echo 'unknown')"
    owner="$(stat -c '%u' "${runtime_dir}" 2>/dev/null || echo 'unknown')"
    current_uid="$(id -u)"
    if [[ "${mode}" == "700" && "${owner}" == "${current_uid}" ]]; then
      echo "XDG_RUNTIME_DIR: ${runtime_dir} (OK: mode=0700, uid=${owner})"
    else
      echo "XDG_RUNTIME_DIR: ${runtime_dir} (警告: mode=${mode}, uid=${owner}, 期待値: mode=700, uid=${current_uid} — mozc_zenz_scorer に必要です)"
    fi
  fi
}

do_check() {
  echo "=== OS / セッション情報 ==="
  if [[ -r /etc/os-release ]]; then
    # shellcheck source=/dev/null
    . /etc/os-release
    echo "OS: ${PRETTY_NAME:-unknown} (ID=${ID:-unknown}, VERSION_ID=${VERSION_ID:-unknown}, CODENAME=${VERSION_CODENAME:-unknown})"
  else
    echo "OS: /etc/os-release が見つかりません"
  fi
  echo "XDG_SESSION_TYPE: ${XDG_SESSION_TYPE:-<未設定>}"
  echo "XDG_CURRENT_DESKTOP: ${XDG_CURRENT_DESKTOP:-<未設定>}"

  echo ""
  echo "=== パッケージ状態 ==="
  if command -v dpkg-query >/dev/null 2>&1; then
    if dpkg-query -W -f='${Status} (${Version})\n' mozkey 2>/dev/null; then
      :
    else
      echo "mozkey: 未インストール"
    fi
  else
    echo "dpkg-query が見つかりません"
  fi

  echo ""
  echo "=== IBus 状態 ==="
  if command -v ibus >/dev/null 2>&1; then
    echo "ibus: $(ibus version 2>/dev/null || echo 'installed')"
    if pgrep -u "${USER:-$(id -un)}" -x ibus-daemon >/dev/null 2>&1; then
      echo "ibus-daemon: 実行中"
    else
      echo "ibus-daemon: 停止中または未検出"
    fi
    local engines
    engines="$(ibus list-engine 2>/dev/null | grep -i mozkey || true)"
    if [[ -n "${engines}" ]]; then
      echo "登録済み Mozkey エンジン:"
      printf '%s\n' "${engines}"
    else
      echo "登録済み Mozkey エンジン: 未検出（ibus write-cache / ibus restart を試してください）"
    fi
  else
    echo "ibus: 未インストール"
  fi

  check_zenz_runtime_status

  echo ""
  echo "=== ユーザー設定 ==="
  local config_file="${XDG_CONFIG_HOME:-${HOME}/.config}/mozkey/ibus_config.textproto"
  if [[ -f "${config_file}" ]]; then
    echo "設定ファイル: ${config_file}"
    grep -E 'enabled[[:space:]]*:' "${config_file}" || true
  else
    echo "設定ファイル: 未作成（デフォルト設定を使用中）"
  fi
}

main() {
  if [[ "$#" -eq 0 ]]; then
    do_install ""
    exit 0
  fi

  case "$1" in
    --install)
      if [[ "$#" -gt 2 ]]; then
        echo "エラー: --install の引数が多すぎます。" >&2
        exit 1
      fi
      do_install "${2:-}"
      ;;
    --uninstall)
      if [[ "$#" -ne 1 ]]; then
        echo "エラー: --uninstall は追加引数を取りません。" >&2
        exit 1
      fi
      do_uninstall "false"
      ;;
    --purge)
      if [[ "$#" -ne 1 ]]; then
        echo "エラー: --purge は追加引数を取りません。" >&2
        exit 1
      fi
      do_uninstall "true"
      ;;
    --candidate-mode)
      if [[ "$#" -ne 2 ]]; then
        echo "エラー: --candidate-mode には 'auto' または 'ibus' を 1 つ指定してください。" >&2
        exit 1
      fi
      do_candidate_mode "$2"
      ;;
    --check)
      if [[ "$#" -ne 1 ]]; then
        echo "エラー: --check は追加引数を取りません。" >&2
        exit 1
      fi
      do_check
      ;;
    -h|--help)
      usage
      ;;
    *)
      echo "エラー: 不明なオプションです: $1" >&2
      usage >&2
      exit 1
      ;;
  esac
}

main "$@"
