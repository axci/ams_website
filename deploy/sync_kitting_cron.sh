#!/bin/sh
# Scheduled stock-kitting sync — «Комплектация запасов» (сборка/разборка) from 1С.
# Each document builds or breaks a *kit* product out of its components; the feed has
# no values, so the kit's cost is the FIFO cost of the consumed components, computed
# later by compute_cogs. Fetches from the 1C (УНФ) HTTP service and loads it into the
# target database (reports.Kitting / reports.KittingLine) with a full refresh.
#
# Small feed (~0.08 MB); a daily run is cheap. It MUST run BEFORE compute_cogs (which
# reads these rows to cost assembled kits and consume their components).
#
# Like the other sync_*_cron.sh it must run on a machine on the office LAN (the one
# that can reach the 1C service). It reuses the SAME per-schedule config as the ERP
# sync — deploy/sync_erp.env (gitignored) — for the SSH tunnel to the VPS Postgres,
# DATABASE_URL (pointed at the tunnel), and the 1C credentials (KITTING_1C falls back
# to ERP_USER/ERP_PASSWORD). The 1C URL (KITTING_1C_URL) is read from .env by Django.
#
# Schedule it off the other sync times (same local tunnel port) but BEFORE
# compute_cogs, e.g. 10:17 / 16:17 via launchd (ru.asibir.synckitting) or cron.
#
# Leave ERP_DB_TUNNEL unset (or 0) in sync_erp.env to sync the LOCAL database.

PROJECT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
cd "$PROJECT_DIR" || exit 1

# Reuse the ERP sync's config (production DATABASE_URL, 1C creds, tunnel).
[ -f "$PROJECT_DIR/deploy/sync_erp.env" ] && . "$PROJECT_DIR/deploy/sync_erp.env"

LOG_DIR="$PROJECT_DIR/logs"
mkdir -p "$LOG_DIR"
LOG="$LOG_DIR/sync_kitting.log"

stamp() { date '+%Y-%m-%d %H:%M:%S %z'; }

TUNNEL_CTL=""
cleanup() {
    if [ -n "$TUNNEL_CTL" ]; then
        ssh -S "$TUNNEL_CTL" -O exit "${ERP_SSH_HOST:-}" 2>/dev/null
        TUNNEL_CTL=""
    fi
}
trap cleanup EXIT INT TERM

echo "===== $(stamp) start =====" >> "$LOG"

# Open the SSH tunnel to the VPS Postgres (loopback -> container) if requested.
if [ "${ERP_DB_TUNNEL:-0}" = "1" ]; then
    if [ -z "${ERP_SSH_HOST:-}" ]; then
        echo "$(stamp) ERROR: ERP_DB_TUNNEL=1 but ERP_SSH_HOST is not set" >> "$LOG"
        echo "===== $(stamp) end (tunnel misconfigured) =====" >> "$LOG"
        exit 1
    fi
    LP="${ERP_TUNNEL_LOCAL_PORT:-15432}"
    RH="${ERP_TUNNEL_REMOTE_HOSTPORT:-127.0.0.1:5432}"
    TUNNEL_CTL="$(mktemp -u "${TMPDIR:-/tmp}/kitting_tunnel.XXXXXX")"
    KEY_OPT=""
    [ -n "${ERP_SSH_KEY:-}" ] && KEY_OPT="-o IdentitiesOnly=yes -i ${ERP_SSH_KEY}"
    if ssh -M -S "$TUNNEL_CTL" -f -N $KEY_OPT \
            -o BatchMode=yes -o ExitOnForwardFailure=yes -o ConnectTimeout=15 \
            -o ServerAliveInterval=15 -o ServerAliveCountMax=3 \
            -L "127.0.0.1:${LP}:${RH}" "$ERP_SSH_HOST" >> "$LOG" 2>&1; then
        echo "$(stamp) SSH tunnel up: 127.0.0.1:${LP} -> ${RH} via ${ERP_SSH_HOST}" >> "$LOG"
    else
        TUNNEL_CTL=""
        echo "$(stamp) ERROR: could not open SSH tunnel to ${ERP_SSH_HOST}" >> "$LOG"
        echo "===== $(stamp) end (tunnel failed) =====" >> "$LOG"
        exit 1
    fi
fi

"$PROJECT_DIR/venv/bin/python" manage.py sync_kitting "$@" >> "$LOG" 2>&1
status=$?
echo "===== $(stamp) end (sync_kitting=$status) =====" >> "$LOG"
exit $status
