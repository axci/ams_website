#!/bin/sh
# Recompute the AVERAGE-COST profit report (reports.AvgProfitEntry) from the
# already-synced cost/revenue mirrors — the moving (perpetual) weighted-average twin of
# compute_cogs_cron.sh. This is a DB-only step — it reads NO 1C feed — so unlike the
# sync_*_cron.sh scripts it needs only the database, not the office LAN. It MUST run
# AFTER the data syncs (receipts / addexpenses / stock / transfer / receiptcorr /
# kitting / sales / commissionreport) have populated the target database, because the
# average-cost engine replays every movement — same prerequisite as compute_cogs.
#
# It reuses the same per-schedule config as the ERP sync — deploy/sync_erp.env
# (gitignored) — for the SSH tunnel to the VPS Postgres and DATABASE_URL (pointed at
# the tunnel). No 1C credentials are used here (ONEC_HOST is not needed). Leave
# ERP_DB_TUNNEL unset (or 0) in sync_erp.env to recompute the LOCAL database instead.
#
# Schedule it a little AFTER compute_cogs (e.g. 10:21 / 16:21) via launchd
# (ru.asibir.computeavgcogs) or cron — and off the other tunnel times (shared local port).

PROJECT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
cd "$PROJECT_DIR" || exit 1

# Reuse the ERP sync's config (production DATABASE_URL, tunnel).
[ -f "$PROJECT_DIR/deploy/sync_erp.env" ] && . "$PROJECT_DIR/deploy/sync_erp.env"

LOG_DIR="$PROJECT_DIR/logs"
mkdir -p "$LOG_DIR"
LOG="$LOG_DIR/compute_avg_cogs.log"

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
    TUNNEL_CTL="$(mktemp -u "${TMPDIR:-/tmp}/avgcogs_tunnel.XXXXXX")"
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

"$PROJECT_DIR/venv/bin/python" manage.py compute_avg_cogs "$@" >> "$LOG" 2>&1
status=$?
echo "===== $(stamp) end (compute_avg_cogs=$status) =====" >> "$LOG"
exit $status
