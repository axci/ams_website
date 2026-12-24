#!/bin/sh
# Full 1C (УНФ) document sync — opens ONE SSH tunnel to the VPS Postgres and runs
# every document feed in turn, then recomputes the FIFO reports. This is the
# one-command "sync everything" wrapper; the per-feed sync_*_cron.sh scripts stay
# for the scheduled, staggered routine runs. Modeled on deploy/sync_erp_cron.sh
# (which already runs two commands under one tunnel).
#
# Runs, in order (each a full refresh unless noted):
#   sync_openingbalance  Ввод начальных остатков
#   sync_receipts        Приходные накладные
#   sync_addexpenses     Дополнительные расходы
#   sync_stock           Оприходование / Списание
#   sync_transfer        Перемещение / Списание на расходы
#   sync_receiptcorr     Корректировки поступления
#   sync_sales           Расходные накладные (продажи)  — LAST 60 DAYS by default
#   sync_salescorr       Корректировки реализации
#   sync_commissionreport Отчёты комиссионера
#   sync_kitting         Комплектация запасов
#   sync_cashflow        Денежный поток
#   compute_cogs         rebuild ProfitEntry + summary + KittingLotCost +
#                        InventoryMovement + ExtraCostInCogs
#
# Must run on a machine that can reach the 1C service: the office LAN
# (http://192.168.0.10) by default, or anywhere via the public address by setting
# ONEC_HOST (keeps each feed's path — see ams/onec.py):
#   ONEC_HOST=http://46.181.248.12:60497 ./deploy/sync_all_cron.sh
#
# Reuses the same per-schedule config as the other wrappers — deploy/sync_erp.env
# (gitignored): the SSH tunnel to the VPS Postgres, DATABASE_URL (pointed at the
# tunnel) and the 1C credentials. Leave ERP_DB_TUNNEL unset (or 0) there to sync the
# LOCAL database instead.
#
# Toggles (env vars):
#   SALES_ARGS   args passed to sync_sales; default "--days 60". For a full sales
#                rebuild set a wide window, e.g. SALES_ARGS="--from 2023-01-01", or
#                SALES_ARGS="" for the whole feed (~227 MB).
#   SKIP_COMPUTE=1  skip the final compute_cogs (just sync, don't recompute).
#   INCLUDE_ERP=1   also run sync_erp + sync_debts (the продукты/долги reference
#                   sync — not documents; normally on its own schedule).
#
# One combined log at logs/sync_all.log. Each step runs even if an earlier one
# fails; the script exits non-zero if any step failed (and names them).
#
# Run it ad hoc, not on a tight cron — it is a long, full refresh:
#   ./deploy/sync_all_cron.sh

PROJECT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
cd "$PROJECT_DIR" || exit 1

# Optional per-schedule environment (production DATABASE_URL, 1C creds, tunnel).
[ -f "$PROJECT_DIR/deploy/sync_erp.env" ] && . "$PROJECT_DIR/deploy/sync_erp.env"

LOG_DIR="$PROJECT_DIR/logs"
mkdir -p "$LOG_DIR"
LOG="$LOG_DIR/sync_all.log"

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
    TUNNEL_CTL="$(mktemp -u "${TMPDIR:-/tmp}/sync_all_tunnel.XXXXXX")"
    # Use an explicit key when given: schedulers (launchd/cron) run without the
    # ssh-agent the interactive shell relies on. IdentitiesOnly avoids offering
    # agent keys. Word-splitting is intended (path must have no spaces).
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

OVERALL=0
FAILED=""

# Run `manage.py <args...>` as one named step: log a header, keep going on error,
# and record failures for the final summary.
run_step() {
    name="$1"
    shift
    echo "----- $(stamp) $name -----" >> "$LOG"
    "$PROJECT_DIR/venv/bin/python" manage.py "$@" >> "$LOG" 2>&1
    rc=$?
    if [ "$rc" -ne 0 ]; then
        echo "$(stamp) $name FAILED (rc=$rc)" >> "$LOG"
        FAILED="$FAILED $name"
        OVERALL=1
    fi
    return "$rc"
}

run_step sync_openingbalance   sync_openingbalance
run_step sync_receipts         sync_receipts
run_step sync_addexpenses      sync_addexpenses
run_step sync_stock            sync_stock
run_step sync_transfer         sync_transfer
run_step sync_receiptcorr      sync_receiptcorr
# Unquoted expansion is intentional: SALES_ARGS word-splits into separate flags.
run_step sync_sales            sync_sales ${SALES_ARGS---days 60}
run_step sync_salescorr        sync_salescorr
run_step sync_commissionreport sync_commissionreport
run_step sync_kitting          sync_kitting
run_step sync_cashflow         sync_cashflow

if [ "${INCLUDE_ERP:-0}" = "1" ]; then
    run_step sync_erp   sync_erp
    run_step sync_debts sync_debts
fi

if [ "${SKIP_COMPUTE:-0}" = "1" ]; then
    echo "$(stamp) compute_cogs skipped (SKIP_COMPUTE=1)" >> "$LOG"
else
    run_step compute_cogs compute_cogs
fi

if [ "$OVERALL" -eq 0 ]; then
    echo "===== $(stamp) end (all OK) =====" >> "$LOG"
else
    echo "===== $(stamp) end (FAILED:${FAILED}) =====" >> "$LOG"
fi
exit "$OVERALL"
