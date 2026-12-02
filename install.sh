#!/usr/bin/env bash
# =============================================================================
#  Telegram leech bot - one-command installer
#
#    bash <(curl -Ls https://raw.githubusercontent.com/davidbr5264/leechbot/main/install.sh)
#
#  Options:
#    --api-id ID --api-hash HASH --bot-token TOKEN --owner-id ID
#    --detect-owner       Find your user ID by tapping a link in Telegram
#    --dir PATH           Install location (default: /opt/leechbot)
#    --user NAME          Service user (default: leechbot)
#    --swap-size MB       Swap file size if created (default: 1024)
#    --no-swap | --no-zram | --no-earlyoom | --no-tune | --no-quickjs | --no-systemd
#    --skip-token-check | -y/--yes | --update | --uninstall [--purge]
# =============================================================================
set -Eeuo pipefail

ORIG_ARGS=("$@")
FWD_ARGS=(); for _a in "$@"; do [[ "$_a" == --update ]] || FWD_ARGS+=("$_a"); done
SELF="${BASH_SOURCE[0]:-}"
if [[ -f "$SELF" && "$SELF" != /dev/* && "$SELF" != /proc/* ]]; then SRC_DIR="$(cd "$(dirname "$SELF")" && pwd)"; else SRC_DIR=""; fi

REPO="${LEECHBOT_REPO:-davidbr5264/leechbot}" REF="${LEECHBOT_REF:-main}" SOURCE_URL="${LEECHBOT_URL:-}"
BIN_DIR="${LEECHBOT_BIN_DIR:-/usr/local/bin}" UNIT_DIR="${LEECHBOT_UNIT_DIR:-/etc/systemd/system}"
TG_API="${LEECHBOT_TG_API:-https://api.telegram.org}"
INSTALL_DIR="/opt/leechbot" SVC_USER="leechbot" SWAP_MB=1024
APT=(apt-get -o DPkg::Lock::Timeout=300 -o Acquire::Retries=3)
PIP_OPTS=(--no-cache-dir -q --default-timeout 60 --retries 5)
DO_SWAP=1 DO_JS=1 DO_SYSTEMD=1 DO_TOKEN_CHECK=1 DO_ZRAM=1 DO_EARLYOOM=1 DO_TUNE=1
ASSUME_YES=0 UNINSTALL=0 PURGE=0 FORCE_DOWNLOAD=0 TOKEN_DEFERRED=0 DETECT_OWNER=0
API_ID="${API_ID:-}" API_HASH="${API_HASH:-}" BOT_TOKEN="${BOT_TOKEN:-}" OWNER_ID="${OWNER_ID:-}" BOT_USERNAME=""
RE_ID='^[0-9]{1,15}$' RE_HASH='^[0-9a-fA-F]{32}$' RE_TOKEN='^[0-9]{5,}:[A-Za-z0-9_-]{30,}$'

if [[ -t 1 ]]; then B=$'\e[1m' G=$'\e[32m' Y=$'\e[33m' R=$'\e[31m' Z=$'\e[0m'; else B="" G="" Y="" R="" Z=""; fi
step() { printf '\n%s==> %s%s\n' "$B" "$*" "$Z"; }
info() { printf '    %s\n' "$*"; }
ok()   { printf '    %s✔%s %s\n' "$G" "$Z" "$*"; }
warn() { printf '    %s!%s %s\n' "$Y" "$Z" "$*" >&2; }
die()  { printf '\n%sERROR:%s %s\n' "$R" "$Z" "$*" >&2; exit 1; }

LOG="$(mktemp /tmp/leechbot-install.XXXXXX.log)"
trap 'printf "\n%sInstall failed at line %s (%s).\nDetails: %s%s\n" "$R" "$LINENO" "$BASH_COMMAND" "$LOG" "$Z" >&2' ERR
run()     { "$@" >>"$LOG" 2>&1 || { tail -n 25 "$LOG" >&2; die "Command failed: $*"; }; }
run_try() { "$@" >>"$LOG" 2>&1; }

need_val() { [[ $# -ge 2 && -n "${2:-}" ]] || die "Option $1 needs a value."; }
while [[ $# -gt 0 ]]; do
  case "$1" in
    --api-id)      need_val "$@"; API_ID="$2"; shift 2 ;;
    --api-hash)    need_val "$@"; API_HASH="$2"; shift 2 ;;
    --bot-token)   need_val "$@"; BOT_TOKEN="$2"; shift 2 ;;
    --owner-id)    need_val "$@"; OWNER_ID="$2"; shift 2 ;;
    --detect-owner) DETECT_OWNER=1; shift ;;
    --dir)         need_val "$@"; INSTALL_DIR="$2"; shift 2 ;;
    --user)        need_val "$@"; SVC_USER="$2"; shift 2 ;;
    --swap-size)   need_val "$@"; SWAP_MB="$2"; shift 2 ;;
    --no-swap)     DO_SWAP=0; shift ;;
    --no-zram)     DO_ZRAM=0; shift ;;
    --no-earlyoom) DO_EARLYOOM=0; shift ;;
    --no-tune)     DO_TUNE=0; shift ;;
    --no-quickjs|--no-deno) DO_JS=0; shift ;;
    --no-systemd)  DO_SYSTEMD=0; shift ;;
    --skip-token-check) DO_TOKEN_CHECK=0; shift ;;
    -y|--yes)      ASSUME_YES=1; shift ;;
    --update)      FORCE_DOWNLOAD=1; shift ;;
    --uninstall)   UNINSTALL=1; shift ;;
    --purge)       PURGE=1; shift ;;
    -h|--help)     sed -n '2,15p' "$0" 2>/dev/null | sed 's/^# \{0,1\}//'; exit 0 ;;
    *)             die "Unknown option: $1 (see --help)" ;;
  esac
done

[[ "$SWAP_MB" =~ ^[0-9]+$ ]] || die "--swap-size must be a number of MB."
[[ "$INSTALL_DIR" =~ ^/[A-Za-z0-9._/-]+$ ]] || die "--dir must be an absolute path of letters, digits and . _ - /"
case "${INSTALL_DIR%/}" in
  ""|/bin|/boot|/dev|/etc|/home|/lib*|/mnt|/opt|/proc|/root|/run|/sbin|/srv|/sys|/tmp|/usr|/var)
    die "Refusing to use '$INSTALL_DIR' as the install dir." ;;
esac
[[ "$SVC_USER" =~ ^[a-z_][a-z0-9_-]{0,31}$ && "$SVC_USER" != root ]] || die "Invalid or unsafe --user '$SVC_USER'."
ENV_FILE="$INSTALL_DIR/.env" VENV="$INSTALL_DIR/venv"

INTERACTIVE=0
setup_tty() {
  if [[ ! -t 0 && $ASSUME_YES -eq 0 ]] && { : </dev/tty; } 2>/dev/null; then exec </dev/tty; fi
  if [[ -t 0 && -t 1 && $ASSUME_YES -eq 0 ]]; then INTERACTIVE=1; fi
}

if [[ $EUID -ne 0 ]]; then
  if [[ -f "$SELF" && "$SELF" != /dev/* && "$SELF" != /proc/* ]] && command -v sudo >/dev/null 2>&1; then
    exec sudo -E bash "$SELF" "${ORIG_ARGS[@]+"${ORIG_ARGS[@]}"}"
  fi
  die "Please run as root, e.g.:  sudo bash <(curl -Ls <install.sh URL>)"
fi

MEM_MB="${LEECHBOT_MEM_MB:-$(awk '/^MemTotal:/{printf "%d", $2/1024}' /proc/meminfo)}"
have_systemd() { [[ -d /run/systemd/system ]]; }

do_uninstall() {
  step "Uninstalling leech bot"
  have_systemd && systemctl disable --now leechbot.service leechbot-ytdlp-update.timer >>"$LOG" 2>&1 || true
  rm -f "$UNIT_DIR/leechbot.service" "$UNIT_DIR/leechbot-ytdlp-update.service" "$UNIT_DIR/leechbot-ytdlp-update.timer" \
        "$BIN_DIR/leechbot" /etc/sysctl.d/98-leechbot-io.conf /etc/systemd/journald.conf.d/leechbot.conf
  have_systemd && systemctl daemon-reload || true
  ok "Service and timer removed"
  if (( PURGE )); then
    if (( ! ASSUME_YES )); then
      (( INTERACTIVE )) || die "--purge in non-interactive mode needs -y."
      read -rp "    Delete $INSTALL_DIR (config, session, venv) and user '$SVC_USER'? [y/N] " a
      [[ "$a" =~ ^[Yy]$ ]] || { info "Kept your data."; exit 0; }
    fi
    rm -rf "$INSTALL_DIR"
    local home; home="$(getent passwd "$SVC_USER" | cut -d: -f6 || true)"
    if [[ -n "$home" && "$home" == "$INSTALL_DIR" ]]; then userdel "$SVC_USER" || true; ok "Removed $INSTALL_DIR and user $SVC_USER"
    else ok "Removed $INSTALL_DIR"; fi
  else
    info "Kept $INSTALL_DIR (config, session). Use --purge to delete it."
  fi
  exit 0
}

env_get() {
  local v=""; [[ -f "$ENV_FILE" ]] && v="$(sed -n "s/^$1=//p" "$ENV_FILE" 2>/dev/null | tail -n1)"
  case "$v" in
    your_api_hash|*your-bot-token*|*your_bot_token*) v="" ;;
    123456|123456789) grep -qE 'your_api_hash|your-bot-token' "$ENV_FILE" 2>/dev/null && v="" ;;
  esac
  printf '%s' "$v"
}

sanitize() {
  local v="$1" esc=$'\e'
  v="${v//${esc}\[200~/}"; v="${v//${esc}\[201~/}"; v="${v//\[200~/}"; v="${v//\[201~/}"
  v="${v//$esc/}"; v="${v//[[:space:]]/}"; v="${v#[\"\']}"; v="${v%[\"\']}"
  printf '%s' "$v"
}

check_token() {
  (( DO_TOKEN_CHECK )) || return 0
  local body code; body="$(mktemp)"
  code="$(printf 'url = "%s/bot%s/getMe"\n' "$TG_API" "$BOT_TOKEN" | curl -K - -sS --max-time 15 -o "$body" -w '%{http_code}' 2>/dev/null)" || code=000
  case "$code" in
    200) BOT_USERNAME="$(sed -n 's/.*"username" *: *"\([^"]*\)".*/\1/p' "$body")"; ok "Bot token is valid${BOT_USERNAME:+ (@$BOT_USERNAME)}" ;;
    401|404) rm -f "$body"; die "Telegram rejected the bot token. Double-check it with @BotFather." ;;
    *) warn "Couldn't reach api.telegram.org (HTTP $code); skipping token validation." ;;
  esac
  rm -f "$body"
}

resolve() {
  local var=$1 re=$2 val
  val="$(sanitize "${!var:-}")"
  [[ -n "$val" ]] || val="$(env_get "$var")"
  [[ "$var" == API_HASH ]] && val="${val,,}"
  [[ -z "$val" || "$val" =~ $re ]] || die "$var has an invalid format."
  printf -v "$var" '%s' "$val"
}

missing_settings() { local k out=(); for k in API_ID API_HASH BOT_TOKEN OWNER_ID; do [[ -n "$(env_get "$k")" ]] || out+=("$k"); done; printf '%s' "${out[*]}"; }

set_env() {
  K="$1" V="$2" awk 'BEGIN{FS=OFS="="; k=ENVIRON["K"]; v=ENVIRON["V"]} $1==k {print k "=" v; d=1; next} {print} END {if (!d) print k "=" v}' \
    "$ENV_FILE" > "$ENV_FILE.tmp"
  mv "$ENV_FILE.tmp" "$ENV_FILE"; chmod 600 "$ENV_FILE"
}

detect_pm() {
  if command -v apt-get >/dev/null 2>&1; then PM=apt
  elif command -v dnf >/dev/null 2>&1; then PM=dnf
  elif command -v yum >/dev/null 2>&1; then PM=yum
  else die "Unsupported distribution: need apt, dnf or yum."; fi
}

fetch() {
  if command -v curl >/dev/null 2>&1; then curl -fsSL --retry 3 --connect-timeout 20 -o "$2" "$1"
  elif command -v wget >/dev/null 2>&1; then wget -q -T 30 -t 3 -O "$2" "$1"
  else return 1; fi
}

bootstrap() {
  (( ! FORCE_DOWNLOAD )) && [[ -n "$SRC_DIR" && -f "$SRC_DIR/bot/main.py" ]] && return 0
  local url="$SOURCE_URL"
  [[ -z "$url" && -f "$INSTALL_DIR/.source" ]] && url="$(sed -n 's/^LEECHBOT_URL=//p' "$INSTALL_DIR/.source" | tail -n1)"
  [[ -n "$url" ]] || url="https://raw.githubusercontent.com/${REPO}/${REF}/leechbot.zip"

  step "Downloading the leech bot"
  if ! command -v curl >/dev/null 2>&1 && ! command -v wget >/dev/null 2>&1; then
    case "$PM" in
      apt) export DEBIAN_FRONTEND=noninteractive; run "${APT[@]}" update -qq; run "${APT[@]}" install -y -qq curl ca-certificates ;;
      dnf|yum) run "$PM" install -y -q curl ca-certificates ;;
    esac
  fi
  local tmp; tmp="$(mktemp -d /tmp/leechbot-src.XXXXXX)"
  trap 'rm -rf "$tmp"' EXIT; trap 'rm -rf "$tmp"; exit 130' INT; trap 'rm -rf "$tmp"; exit 143' TERM
  fetch "$url" "$tmp/pkg" || die "Download failed: $url"
  if [[ -n "${LEECHBOT_SHA256:-}" ]]; then
    [[ "$(sha256sum "$tmp/pkg" | cut -d' ' -f1)" == "${LEECHBOT_SHA256,,}" ]] || die "Checksum mismatch. Refusing to install."
    ok "Checksum verified"
  fi
  if [[ "$(head -c 2 "$tmp/pkg")" == "PK" ]]; then
    if ! command -v unzip >/dev/null 2>&1 && ! command -v python3 >/dev/null 2>&1; then
      case "$PM" in apt) run "${APT[@]}" update -qq; run "${APT[@]}" install -y -qq unzip ;; dnf|yum) run "$PM" install -y -q unzip ;; esac
    fi
    { command -v unzip >/dev/null 2>&1 && unzip -q -o "$tmp/pkg" -d "$tmp/src" || python3 -m zipfile -e "$tmp/pkg" "$tmp/src"; } >>"$LOG" 2>&1 || die "Invalid zip: $url"
  else
    mkdir -p "$tmp/src" && tar -xzf "$tmp/pkg" -C "$tmp/src" >>"$LOG" 2>&1 || die "Invalid tar.gz: $url"
  fi
  local root="$tmp/src" sub
  if [[ ! -f "$root/install.sh" ]]; then
    sub="$(find "$root" -mindepth 2 -maxdepth 2 -name install.sh -print -quit 2>/dev/null || true)"
    [[ -n "$sub" ]] && root="$(dirname "$sub")"
  fi
  [[ -f "$root/install.sh" && -f "$root/bot/main.py" ]] || die "Archive doesn't look like leechbot: $url"
  ok "Downloaded $(du -h "$tmp/pkg" | cut -f1)"
  local rc=0; LEECHBOT_URL="$url" bash "$root/install.sh" "${FWD_ARGS[@]+"${FWD_ARGS[@]}"}" || rc=$?
  exit "$rc"
}

detect_owner_id() {
  step "Linking your Telegram account"
  command -v python3 >/dev/null 2>&1 || die "python3 is required for --detect-owner."
  local code out rc=0 oid oname ouser
  code="leech-$(python3 -c 'import secrets; print(secrets.token_hex(3).upper())')"
  out="$(TG_API="$TG_API" BOT_TOKEN="$BOT_TOKEN" CODE="$code" python3 - <<'PY'
import json, os, sys, time, urllib.error, urllib.parse, urllib.request
api, token, code = os.environ["TG_API"].rstrip("/"), os.environ["BOT_TOKEN"], os.environ["CODE"]
deadline = time.time() + float(os.environ.get("LEECHBOT_DETECT_TIMEOUT", "600"))
def call(method, **params):
    req = urllib.request.Request(f"{api}/bot{token}/{method}", data=urllib.parse.urlencode(params).encode())
    try:
        with urllib.request.urlopen(req, timeout=45) as r: return json.load(r)
    except urllib.error.HTTPError as e:
        try: body = json.load(e)
        except Exception: body = {}
        body.update(ok=False, _status=e.code); return body
    except (urllib.error.URLError, OSError) as e:
        return {"ok": False, "description": str(e), "_status": 0}
me = call("getMe")
if not me.get("ok"):
    print(f"Telegram error: {me.get('description')}", file=sys.stderr); sys.exit(3)
username = me["result"].get("username", "YOUR_BOT")
print(f"\n    Open and tap START:  https://t.me/{username}?start={code}\n    Waiting...", file=sys.stderr, flush=True)
offset, cleared = 0, False
while time.time() < deadline:
    res = call("getUpdates", offset=offset, timeout=20, allowed_updates=json.dumps(["message"]))
    if not res.get("ok"):
        if res.get("_status") == 409 and not cleared: call("deleteWebhook"); cleared = True; continue
        if res.get("_status") == 0: time.sleep(3); continue
        sys.exit(3)
    for upd in res["result"]:
        offset = upd["update_id"] + 1
        msg = upd.get("message") or {}
        if msg.get("chat", {}).get("type") == "private" and code.lower() in (msg.get("text") or "").lower():
            u = msg.get("from") or {}
            call("getUpdates", offset=offset, timeout=0)
            call("sendMessage", chat_id=msg["chat"]["id"], text="✅ Linked! Finishing installation…")
            print(f"{u['id']}|{u.get('first_name', '').replace('|', ' ')}|{u.get('username', '')}")
            sys.exit(0)
sys.exit(2)
PY
)" || rc=$?
  (( rc == 0 )) || die "Couldn't link Telegram account (exit $rc). Pass --owner-id instead."
  IFS='|' read -r oid oname ouser <<<"$out"
  [[ "$oid" =~ $RE_ID ]] || die "Invalid owner ID returned."
  OWNER_ID="$oid"; set_env OWNER_ID "$OWNER_ID"
  ok "Linked to ${oname:-account}${ouser:+ (@$ouser)}, user ID $OWNER_ID"
}

main() {
  setup_tty
  printf '%sTelegram leech bot installer%s\n' "$B" "$Z"
  detect_pm
  (( UNINSTALL )) && do_uninstall
  bootstrap

  step "Configuration"
  resolve API_ID "$RE_ID"; resolve API_HASH "$RE_HASH"; resolve BOT_TOKEN "$RE_TOKEN"; resolve OWNER_ID "$RE_ID"
  [[ -n "$OWNER_ID" ]] && DETECT_OWNER=0
  if [[ -n "$BOT_TOKEN" ]]; then
    command -v curl >/dev/null 2>&1 && check_token || TOKEN_DEFERRED=1
  elif (( DETECT_OWNER )); then
    die "--detect-owner needs --bot-token."
  fi

  step "Installing system packages"
  mkdir -p "$INSTALL_DIR"
  case "$PM" in
    apt) export DEBIAN_FRONTEND=noninteractive; run "${APT[@]}" update -qq
         run "${APT[@]}" install -y -qq --no-install-recommends python3 python3-venv python3-pip ffmpeg curl ca-certificates unzip ;;
    dnf|yum) run "$PM" install -y -q python3 python3-pip ca-certificates unzip
             command -v curl >/dev/null 2>&1 || run "$PM" install -y -q curl
             run_try "$PM" install -y -q ffmpeg-free || run_try "$PM" install -y -q ffmpeg || warn "ffmpeg missing" ;;
  esac
  PY="$(command -v python3)" || die "python3 not found."
  "$PY" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' || die "Python 3.10+ required."
  (( TOKEN_DEFERRED )) && check_token

  step "Service user and files"
  id -u "$SVC_USER" >/dev/null 2>&1 || run useradd --system --no-create-home --home-dir "$INSTALL_DIR" --shell "$(command -v nologin || echo /usr/sbin/nologin)" "$SVC_USER"
  if [[ "$(realpath "$SRC_DIR")" != "$(realpath "$INSTALL_DIR")" ]]; then
    rm -rf "$INSTALL_DIR/bot" "$INSTALL_DIR/deploy"
    tar -C "$SRC_DIR" --exclude='__pycache__' --exclude='*.pyc' -cf - bot deploy requirements.txt .env.example install.sh | tar -C "$INSTALL_DIR" -xf -
  fi
  [[ -f "$ENV_FILE" ]] || ( umask 077; cp "$INSTALL_DIR/.env.example" "$ENV_FILE" )
  for k in API_ID API_HASH BOT_TOKEN; do
    old="$(env_get "$k")"; new="${!k}"
    if [[ -n "$old" && -n "$new" && "$old" != "$new" ]]; then rm -f "$INSTALL_DIR"/leechbot*.session*; break; fi
  done
  rm -f "$INSTALL_DIR"/leechbot.session*
  [[ -z "$SOURCE_URL" ]] || printf 'LEECHBOT_URL=%s\n' "$SOURCE_URL" > "$INSTALL_DIR/.source"
  for k in API_ID API_HASH BOT_TOKEN OWNER_ID; do [[ -z "${!k}" ]] || set_env "$k" "${!k}"; done
  mkdir -p "$BIN_DIR"
  sed -e "s|__INSTALL_DIR__|$INSTALL_DIR|g" -e "s|__SVC_USER__|$SVC_USER|g" "$INSTALL_DIR/deploy/leechbot.sh" > "$BIN_DIR/leechbot"
  chmod 755 "$BIN_DIR/leechbot"

  step "Python environment"
  [[ -x "$VENV/bin/python" ]] || run "$PY" -m venv "$VENV"
  run "$VENV/bin/python" -m pip install "${PIP_OPTS[@]}" --upgrade pip wheel
  req="$(mktemp)"; grep -v -i -E '^[[:space:]]*(cryptg|curl_cffi|#|$)' "$INSTALL_DIR/requirements.txt" | sed 's/[[:space:]]*#.*//' > "$req"
  run "$VENV/bin/python" -m pip install "${PIP_OPTS[@]}" -r "$req"; rm -f "$req"
  run_try "$VENV/bin/python" -m pip install "${PIP_OPTS[@]}" cryptg || warn "cryptg unavailable"
  run_try "$VENV/bin/python" -m pip install "${PIP_OPTS[@]}" curl_cffi || warn "curl_cffi unavailable"
  run_try "$VENV/bin/python" "$INSTALL_DIR/deploy/update_ytdlp.py" --no-upgrade || warn "lazy extractors unavailable"

  if (( DO_JS )); then
    step "QuickJS-ng runtime"
    bin=/usr/local/bin/qjs
    if [[ ! -x "$bin" || "$("$bin" --help 2>&1 || true)" != *[Qq]uick[Jj][Ss]-ng* ]]; then
      case "$(uname -m)" in x86_64|amd64) arch=x86_64 ;; aarch64|arm64) arch=aarch64 ;; *) arch="" ;; esac
      tmp="$(mktemp)"
      if [[ -n "$arch" ]] && run_try curl -fsSL --retry 3 -o "$tmp" "https://github.com/quickjs-ng/quickjs/releases/latest/download/qjs-linux-${arch}" \
         && chmod 755 "$tmp" && [[ "$("$tmp" --help 2>&1 || true)" == *[Qq]uick[Jj][Ss]-ng* ]]; then mv "$tmp" "$bin"; ok "Installed QuickJS-ng"
      else rm -f "$tmp"; warn "QuickJS install skipped"; fi
    fi
  fi

  if (( DO_SWAP && MEM_MB < 1536 )) && [[ -z "$(swapon --show=NAME --noheadings 2>/dev/null | grep -v zram || true)" && ! -e /swapfile ]]; then
    if (( $(df -Pm / | awk 'NR==2{print $4}') >= SWAP_MB + 1024 )); then
      if { run_try fallocate -l "${SWAP_MB}M" /swapfile || run_try dd if=/dev/zero of=/swapfile bs=1M count="$SWAP_MB" status=none; } \
         && chmod 600 /swapfile && run_try mkswap /swapfile && run_try swapon /swapfile; then
        grep -qs '^/swapfile ' /etc/fstab || echo '/swapfile none swap sw 0 0' >> /etc/fstab
        ok "Swap enabled (${SWAP_MB} MB)"
      else rm -f /swapfile; fi
    fi
  fi

  if (( DO_ZRAM && MEM_MB < 3072 )) && [[ "$PM" == apt && "$(swapon --show=NAME --noheadings 2>/dev/null || true)" != *zram* ]]; then
    if run_try modprobe zram && run_try "${APT[@]}" install -y -qq --no-install-recommends zram-tools; then
      printf 'ALGO=zstd\nPERCENT=50\nPRIORITY=100\n' > /etc/default/zramswap
      printf 'vm.swappiness=100\nvm.page-cluster=0\n' > /etc/sysctl.d/99-leechbot.conf
      run_try sysctl -q -p /etc/sysctl.d/99-leechbot.conf || true
      have_systemd && run_try systemctl enable --now zramswap.service || true
    fi
  fi

  if (( DO_EARLYOOM )); then
    case "$PM" in apt) run_try "${APT[@]}" install -y -qq earlyoom ;; *) run_try "$PM" install -y -q earlyoom ;; esac
    have_systemd && run_try systemctl enable --now earlyoom.service || true
  fi

  if (( DO_TUNE )); then
    if (( MEM_MB < 3072 )); then
      printf 'vm.dirty_background_bytes=16777216\nvm.dirty_bytes=67108864\nvm.vfs_cache_pressure=200\n' > /etc/sysctl.d/98-leechbot-io.conf
      run_try sysctl -q -p /etc/sysctl.d/98-leechbot-io.conf || true
    fi
    if have_systemd; then
      mkdir -p /etc/systemd/journald.conf.d
      printf '[Journal]\nSystemMaxUse=50M\nRuntimeMaxUse=30M\n' > /etc/systemd/journald.conf.d/leechbot.conf
      run_try systemctl restart systemd-journald || true
    fi
    case "$PM" in apt) run_try apt-get clean || true ;; *) run_try "$PM" clean all || true ;; esac
  fi

  (( DETECT_OWNER )) && detect_owner_id
  chown -R "$SVC_USER":"$SVC_USER" "$INSTALL_DIR"

  if (( DO_SYSTEMD )) && have_systemd; then
    mkdir -p "$UNIT_DIR"
    max=600; (( MEM_MB * 70 / 100 < max )) && max=$(( MEM_MB * 70 / 100 )); high=$(( max * 75 / 100 ))
    sed -e "s|^User=.*|User=$SVC_USER|" -e "s|/opt/leechbot|$INSTALL_DIR|g" -e "s|^MemoryHigh=.*|MemoryHigh=${high}M|" \
        -e "s|^MemoryMax=.*|MemoryMax=${max}M|" "$INSTALL_DIR/deploy/leechbot.service" > "$UNIT_DIR/leechbot.service"
    cat > "$UNIT_DIR/leechbot-ytdlp-update.service" <<EOF
[Unit]
Description=Update yt-dlp for the Telegram leech bot
Wants=network-online.target
After=network-online.target
[Service]
Type=oneshot
User=$SVC_USER
ExecStart=$VENV/bin/python $INSTALL_DIR/deploy/update_ytdlp.py
SuccessExitStatus=3
EOF
    cat > "$UNIT_DIR/leechbot-ytdlp-update.timer" <<EOF
[Unit]
Description=Weekly yt-dlp update
[Timer]
OnCalendar=weekly
RandomizedDelaySec=1h
Persistent=true
[Install]
WantedBy=timers.target
EOF
    run systemctl daemon-reload
    run systemctl enable --now leechbot-ytdlp-update.timer
    missing="$(missing_settings)"
    if [[ -n "$missing" ]]; then
      run_try systemctl disable leechbot.service; : > "$INSTALL_DIR/.first-run"
      info "Bot not started yet. Still to set: $missing"
    else
      rm -f "$INSTALL_DIR/.first-run"
      run systemctl enable leechbot.service
      since="$(date '+%Y-%m-%d %H:%M:%S')"; run systemctl restart leechbot.service
      for _ in $(seq 1 40); do
        [[ "$(journalctl -u leechbot --since "$since" --no-pager 2>/dev/null || true)" == *"Bot started"* ]] && { ok "Bot is running"; break; }
        systemctl is-failed --quiet leechbot.service && break
        sleep 1
      done
    fi
  fi
  rm -f "$LOG"
  printf '\n%s✔ Installed!%s Manage with: leechbot\n' "$G" "$Z"
}

if [[ -z "${BASH_SOURCE[0]:-}" || "${BASH_SOURCE[0]}" == "$0" ]]; then main; exit $?; fi
