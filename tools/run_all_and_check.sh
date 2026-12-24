#!/bin/bash
# Full check of the pipeline, from scratch: runs every stage on the April and May footage into empty results
# folders, then the self test, the stress test, and joins the April and May NCL readings. Meant to run overnight.
#
#     bash tools/run_all_and_check.sh FINAL_FOLDER
#
# FINAL_FOLDER gets results_april/, results_may/, ncl_combined/ and report/ (logs and reports to send back).
# Edit the footage paths below if they are different on this computer. The Mac is kept awake while it runs.

set -u
APRIL_FOOTAGE=("$HOME/lamont/data/CH4IMNY_Camera" "$HOME/lamont/data/CH4IMNY_Camera_2")
MAY_FOOTAGE=(/Volumes/RC_Other/2026-05-0*.tar)
WORKERS=8

if [ $# -lt 1 ]; then echo "usage: bash tools/run_all_and_check.sh FINAL_FOLDER"; exit 1; fi
FINAL="$1"
CODE="$(cd "$(dirname "$0")/.." && pwd)"
mkdir -p "$FINAL/report"
REPORT="$FINAL/report"
PY=python3

if [ -d "$FINAL/results_april" ] || [ -d "$FINAL/results_may" ]; then
  echo "$FINAL already has results folders. Use a new, empty folder for a run from scratch."; exit 1
fi
FREE_GB=$(df -g "$FINAL" | awk 'NR==2 {print $4}')
echo "Free space where the results go: ${FREE_GB} GB (about 15 GB is needed)"
if [ "${FREE_GB:-0}" -lt 15 ]; then echo "Not enough free space. Choose a folder on a drive with more room."; exit 1; fi

# keep the Mac awake until this script ends
caffeinate -dimsu -w $$ &

start=$(date +%s)
step() { echo; echo "######## $1   ($(date '+%H:%M'))"; }

step "1/5 April footage, all stages, from scratch"
$PY "$CODE/run_pipeline.py" "${APRIL_FOOTAGE[@]}" --out "$FINAL/results_april" \
    --settings "$CODE/settings_april2026.json" --workers $WORKERS > "$REPORT/april_run_log.txt" 2>&1
echo "exit code $?"; tail -5 "$REPORT/april_run_log.txt"

step "2/5 May footage (hard drive archives), all stages, from scratch"
$PY "$CODE/run_pipeline.py" "${MAY_FOOTAGE[@]}" --out "$FINAL/results_may" \
    --settings "$CODE/settings_may2026.json" --workers $WORKERS > "$REPORT/may_run_log.txt" 2>&1
echo "exit code $?"; tail -5 "$REPORT/may_run_log.txt"

step "3/5 self test"
$PY "$CODE/tools/self_test.py" --results "$FINAL/results_april" --settings "$CODE/settings_april2026.json" \
    --results "$FINAL/results_may" --settings "$CODE/settings_may2026.json" --workers $WORKERS \
    > "$REPORT/self_test.txt" 2>&1
cat "$REPORT/self_test.txt"

step "4/5 stress test"
$PY "$CODE/tools/stress_test.py" --results "$FINAL/results_april" --settings "$CODE/settings_april2026.json" \
    --results "$FINAL/results_may" --settings "$CODE/settings_may2026.json" --workers $WORKERS \
    > "$REPORT/stress_test.txt" 2>&1
cat "$REPORT/stress_test.txt"

step "5/5 April and May NCL readings joined"
$PY "$CODE/tools/combine_readings.py" ncl "$FINAL/results_april" "$FINAL/results_may" --out "$FINAL/ncl_combined" \
    > "$REPORT/combine.txt" 2>&1
cat "$REPORT/combine.txt"

for r in results_april results_may; do
  for m in shipping ncl; do
    f="$FINAL/$r/deliverables/$m/${m}_summary.txt"; [ -f "$f" ] && cp "$f" "$REPORT/${r}_${m}_summary.txt"
    f="$FINAL/$r/deliverables/$m/qc_counter.jpg"; [ -f "$f" ] && cp "$f" "$REPORT/${r}_qc_counter.jpg"
    f="$FINAL/$r/deliverables/$m/qc_pointer.jpg"; [ -f "$f" ] && cp "$f" "$REPORT/${r}_qc_pointer.jpg"
  done
  f="$FINAL/$r/deliverables/read_problems.csv"; [ -f "$f" ] && cp "$f" "$REPORT/${r}_read_problems.csv"
done
echo
echo "Finished in $(( ($(date +%s) - start) / 60 )) min. Send the folder $REPORT (zipped)."
