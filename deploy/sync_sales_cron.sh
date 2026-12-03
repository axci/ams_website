#!/bin/sh
# Scheduled sales sync — the revenue side of the profit report. Fetches sales
# from the 1C (УНФ) HTTP service and loads them into the PRODUCTION database
# (reports.Sale / reports.SaleLine). The full feed is large (~227 MB), so routine
# runs refresh only a rolling date window (see the default below); a full rebuild
# is `manage.py sync_sales` with no window.
#
# Like deploy/sync_cashflow_cron.sh this must run on a machine on the office LAN
# (the one that can reach the 1C service); the cloud cannot. It reuses the SAME
# per-schedule config as the ERP sync — deploy/sync_erp.env (gitignored) — for the
# SSH tunnel to the VPS Postgres, DATABASE_URL (pointed at the tunnel), and the 1C
# credentials (SALES_1C falls back to ERP_USER/ERP_PASSWORD). The 1C URL
# (SALES_1C_URL) is read from .env by Django.
#
# Schedule it a little OFF the other sync times (they open a tunnel on the same
# local port), e.g. 10:10 / 16:10 via launchd (ru.asibir.syncsales) or cron.
#
# Leave ERP_DB_TUNNEL unset (or 0) in sync_erp.env to sync the LOCAL database.

PROJECT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
cd "$PROJECT_DIR" || exit 1

# Reuse the ERP sync's config (production DATABASE_URL, 1C creds, tunnel).
[ -f "$PROJECT_DIR/deploy/sync_erp.env" ] && . "$PROJECT_DIR/deploy/sync_erp.env"

LOG_DIR="$PROJECT_DIR/logs"
mkdir -p "$LOG_DIR"
LOG="$LOG_DIR/sync_sales.log"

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
    TUNNEL_CTL="$(mktemp -u "${TMPDIR:-/tmp}/sales_tunnel.XXXXXX")"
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

# Routine runs refresh a rolling window (the full feed is ~227 MB). With no
# arguments default to the last 60 days; pass --from/--to/--days to override, or
# run `manage.py sync_sales` directly (no window) for a full rebuild.
[ $# -eq 0 ] && set -- --days 60

"$PROJECT_DIR/venv/bin/python" manage.py sync_sales "$@" >> "$LOG" 2>&1
status=$?
echo "===== $(stamp) end (sync_sales=$status) =====" >> "$LOG"
exit $status
