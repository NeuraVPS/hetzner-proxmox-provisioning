#!/bin/bash
# neuravps-balloon-reconciler — "RAM follows activity" for over-committed SQX
# (AX162) nodes. PVE's autoballooning distributes RAM by shares, BLIND to guest
# distress: a guest squeezed below its working set pages to its OWN pagefile
# (zvol I/O — invisible to host PSI/swap; the pressure behind the VM 201
# 0x1A reset, 2026-07-11). This closes the loop:
#   * every run (1-min systemd timer) sample each ballooning VM's virtio-balloon
#     major_page_faults counter -> SUSTAINED faults/s since the previous run
#   * guest thrashing  -> RAISE its balloon floor (qm set --balloon) in +4G
#     steps up to its configured max — IF the node has budget:
#       sum(all floors)+step <= 60% node RAM  AND  MemAvailable >= 12G margin
#   * guest calm -> LEAKY idle credit: +1 per calm run, -1 per mildly-busy
#     run, hard reset to 0 ONLY on a thrashing (>= RAISE) run. At >= 30
#     credit, lower the floor -4G toward its ORIGINAL (plan) floor, never
#     below, then hold LOWER_COOLDOWN_RUNS calm runs before the next step.
#
#     v5 (2026-07-18) made that credit leaky. v4 required 30 CONSECUTIVE calm
#     runs and reset to 0 on ANY run >= IDLE_FAULTS_PS (5/s -- barely above
#     noise), so floors only ever ratcheted UP. Measured fleet-wide before the
#     change: 92 VMs still pinned above their original floor holding 976 GB,
#     20 of them at their configured max; those raised VMs run >= 5 faults/s
#     in 21.8% of minutes (vs 4.1% fleet-wide -- the reconciler raises exactly
#     the busy ones), so P(30 consecutive calm) = 0.06% per attempt. They
#     could never give the memory back. Raising the threshold alone does not
#     fix it (10/s -> 1.05%, 25/s -> 2.53%); dropping the "consecutive"
#     requirement does: at 21.8% busy the credit drifts +0.56/run, reaching 30
#     in ~53 min. Same leak the `blocked` counter got in v4, same reason.
#     Walk-back is deliberately PACED (cooldown) rather than 4G every calm
#     run: a guest that just went quiet may still have a large working set
#     (SQX between backtests), so we probe downward slowly and let the raise
#     path -- which reacts in ~1 min -- veto. Slow-decrease/fast-increase.
#
#     v6 (2026-07-19) TURNED THE WALK-BACK OFF. 24h on a 4-node canary: it does
#     not work, and the premise behind it was wrong.
#       * It did not converge. LOWER 216 vs RAISE 223 over 24h, 21 VMs both
#         lowered AND raised (vm 1347: 28/25, vm 219: 28/27). Net floors HELD
#         went UP, 183 -> 198 GB. A treadmill, not a give-back.
#       * The premise was wrong. The 976 GB above "original" is not memory the
#         reconciler forgot to return -- it is a LEARNED working set. Those
#         floors were raised because the plan floor was already proven too
#         small. `orig` is therefore the one level we know is inadequate, and
#         it is exactly where the walk-back aims. v4's ratchet was not purely
#         a bug: it was accumulating a measurement.
#       * And it is not symmetric, which is what makes it unsafe. Lowering is
#         unconditional; RAISING NEEDS FLOOR BUDGET. On a floor-starved node
#         there is none, so the walk-back can strip memory it can never give
#         back. Observed on 0000053: vm 1347 walked 23.5 -> 9.5 GB in 4 steps
#         over 17 min, then thrashed at 129-2824 faults/s with "NO BUDGET",
#         blocked level climbing to 4. The guest was left in distress by the
#         mechanism that was supposed to be free. 7 VMs, 45.3 GB stripped.
#     Anything that revisits this needs a per-VM floor-of-the-floor that
#     REMEMBERS a bounce and backs off (exponentially), not a fixed cooldown --
#     and it must refuse to lower at all on a node without the budget to undo
#     it. The real win stays what phase 1.5/relief already do: move VMs off
#     starved nodes. Packing was never the bottleneck; see the memory note.
#
#     v7 (2026-08-16) IS that revisit, built exactly on the v6 autopsy. Three
#     changes, each answering one failure mode:
#       * FLOOR-OF-THE-FLOOR: the walk-back no longer aims at `orig` (the plan
#         ram_min at creation -- the one level PROVEN inadequate). It aims at
#         the plan's measured young-settle floor (pricingPlans
#         ram_min_observed, the same number placement reserves): a 19 GB
#         vps-a decays to 9.7 GB, not 5.7; a 48 GB vps-e to 46 -- barely any
#         decay, correct, they use it. Mapped from the VM's configured max.
#       * BOUNCE MEMORY: a RAISE landing within REBOUND_WINDOW_S of our own
#         LOWER on that VM is a bounce -- we probed below its real working
#         set. Bounces are counted per VM and block further lowering for
#         BACKOFF_BASE_S * 2^(bounces-1), capped. vm 1347 (28 lowers / 25
#         raises in 24h under v5) becomes: one bounce, 48h hands-off.
#       * BUDGET-GATED: never START a lower on a node that could not give the
#         step back (budget headroom < STEP_MB or host below HOST_FREE_MIN).
#         The 0.80 sales gate vs 0.90 reconciler ceiling band means released
#         budget can be resold only down to 0.80 -- the last 0.10 stays
#         reconciler-only, so the give-back path structurally exists.
#     Timing also reshaped for the SQX-between-backtests gap that burned v5:
#     first step needs 12h of NET idle credit (leaky, was 30 min) and steps
#     pace 1h apart -- a vacation VM fully decays in ~15h, a backtest pause
#     of 2-4h never earns the credit. The return path is no longer pain-
#     driven either: the welcome-boost daemon restores the plan floor on RDP
#     login (~30 s) and the boot RAM guard covers restarts, so decay's cost
#     when we get it wrong is minutes of sluggishness, self-corrected by the
#     ~1-min RAISE path plus a bounce block.
#
#     v8 (2026-08-17) after one day of v7 canary. v7 was correct but it only
#     REACHED 7 of 86 AX162, and it left the ratchet's source untouched:
#       * RUNS EVERYWHERE NOW. The old blanket early exit ended the run on any
#         node with committed <= 1.05x RAM — 68 of 86 — so their floors could
#         only ever go up. Those are the SAFEST nodes to walk back: an
#         unsqueezed guest sits at actual==max whatever its floor says, because
#         a floor is a minimum, not an allocation. Measured on 0000015 (oc 0.79,
#         all six guests at actual==max): 189 GB of floors, four guests pinned
#         at 100 % of RAM, ~67 GB of sales budget recoverable there without
#         taking a byte from anyone. Over-commitment now only decides whether
#         the RAISE path can mean anything, which it does on its own.
#       * RAISE ONLY WHAT IS SQUEEZED. A guest already holding ~all its RAM and
#         still faulting is paging INSIDE itself (-Xmx over plan, oversized
#         databank); a bigger floor cannot give it anything. Raising anyway is
#         precisely how floors reached 100 % on nodes that were never
#         over-committed. Now gated on actual < 98 % of max, which also aligns
#         the mechanism with the entitlement policy support already applies.
#       * Bounce accounting fixed: ONE bounce per lower->raise episode. Each
#         +4G recovery step used to re-count, so vm 1502's single bad probe
#         scored four bounces and a 336h block instead of 48h.
#       * First-lower credit 12h -> 24h: canary guests resumed 4.5-5.7 h after
#         being lowered, one at 1258 faults/s for a few minutes.
#
#     v11 (2026-11-27, approved by Ivan the same day) — ENTITLEMENT BAND.
#     Fleet audit (work/balloon-audit-20261127): in 7 days 16,698 VM-minutes of
#     "NO BUDGET" and EVERY ONE was the PAPER budget (sum of floors > 90 % of
#     RAM); MemAvailable never fell below 28 GB at those instants and the
#     physical guard (HOST_FREE_MIN_MB) never fired. Customer case: vm 2148
#     (vps-a 16G, -Xmx9g) squeezed to ~7 GB for days, 203 blocked minutes with
#     44-52 GB free on its host, until SQX died. So, below the guest's
#     ENTITLEMENT — canonical -Xmx + 4 GB = memory - 3 GB (60 GB vps-e:
#     -Xmx46 + 4 = 50 GB) — a RAISE blocked only by the paper budget may go
#     ahead, straight to the entitlement, when the host has at least
#     ENTITLE_AVAIL_MIN_MB really available (and still HOST_FREE_MIN_MB after
#     the grant). Above the entitlement nothing changes: the 90 % gate rules.
#     LOWER gets the mirror rule, or a node pushed over budget by entitled
#     raises could never decay again (LOWER needs budget headroom): a step
#     that stays inside the band may start when the host passes the same
#     physical check. Kill switch: ENTITLE_ENABLED=0 in
#     /etc/default/neuravps-balloon-reconciler (also read by
#     neuravps-ram-guard.py for welcome-boost/boot guard).
#
#     v13 (2027-01-01) — A COMPUTING GUEST IS NOT IDLE. "Calm" only ever meant
#     few page faults, so a guest running SQX flat out INSIDE its RAM earned
#     idle credit like a sleeping one. vm 1329 (vps-c, 6 of 8 cores busy for
#     days) was walked 28672->15872 MB in the night of 30-31/12 with a 24 GB
#     heap live; Windows ran out of commit for 36 h. Two changes:
#       * CPU counts: at >= BUSY_CPU_PCT % of its cores a run never lowers, and
#         it costs BUSY_CPU_COST credits (capped first at IDLE_RUNS_TO_LOWER,
#         so credit hoarded on holiday cannot fire in a gap between tasks).
#         Unknown CPU (first run, new pid) neither earns nor lowers.
#         Kill switch: BUSY_CPU_PCT=0.
#       * The entitlement raise was all-or-nothing against the absolute cap:
#         the node was 2.8 GB short of the full step, so the guest got NOTHING
#         with 50-68 GB free. It now gets what fits under the cap.
# Original floors persist in /var/lib/neuravps-balloon/floors.json. A VM that
# arrives already-bumped (migrated in) with no record: original is estimated as
# min(current_floor, 30% of max) — observed plan floors are ~30% of max.
# Per-run sustained rates are exported to /var/run/neuravps-balloon-rates.tsv
# for the node_health @@GUESTPAGING probe (sustained > point-sample).
# Per-run STATUS is exported to /var/run/neuravps-balloon-status.json for the
# fleet thrash-relief pass (defrag --relief on the base): floors/budget plus
# the VMs whose blocked LEAKY counter reached BLOCKED_RUNS_MIN: +1 per
# thrashing-with-NO-BUDGET run, -1 (decay, not reset) per calm run. This
# catches both SUSTAINED blockage (~10 min) and OSCILLATING thrashers (bursts
# every few minutes on a starved node — vm 808/1892 pattern, 2026-07-17 —
# which a consecutive counter never catches), while one-off blips (a
# neighbour's idle-lower about to free budget) decay away. Hard reset only on
# a successful raise / floor==max (local automation worked or is exhausted
# entitlement-side — only moving a VM off this node can help otherwise).
# Config knobs via /etc/default/neuravps-balloon-reconciler.
#NBRVER=12
set -u
# ON BY DEFAULT since 2026-08-19, after v8 ran the whole fleet clean.
# It was 0 through v7/v8's canary for the right reason — first_boot.sh curls
# THIS FILE from master onto every new node, so an unproven default would have
# shipped itself everywhere. That reason is now spent, and leaving it at 0 has
# the opposite failure: the 86 live nodes carry LOWER_ENABLED=1 in
# /etc/default, but a NEW node — or any node REINSTALLED, which wipes /etc —
# would come back silently never decaying, and nothing would report the
# difference. A fleet that only works because someone remembered a manual step
# drifts the moment nobody remembers.
# Evidence for flipping it: 48h two-node canary (17 lowers, 2 bounces, PSI 0),
# then 86/86 fleet-wide with 89 lowers / 4 raises / ZERO bounces and memory PSI
# max 0.01 in the first 40 minutes.
# Set LOWER_ENABLED=0 in /etc/default/neuravps-balloon-reconciler to disable on
# a node; that file still wins over this default.
LOWER_ENABLED=${LOWER_ENABLED:-1}
RAISE_FAULTS_PS=${RAISE_FAULTS_PS:-100}   # sustained faults/s to trigger a raise
IDLE_FAULTS_PS=${IDLE_FAULTS_PS:-5}       # below this counts as idle
IDLE_RUNS_TO_LOWER=${IDLE_RUNS_TO_LOWER:-1440}  # idle CREDIT (leaky) before the FIRST
# lower: 24h of NET idle. v5's 30 min was inside the normal gap between SQX
# backtests, so it kept probing working sets that were coming right back.
# 12h was still too short, measured on the canary 2026-08-17: three guests
# earned the full credit and then resumed 4.5-5.7 HOURS after being lowered
# (vm 1502 at 68 min, vm 1385 at 277, vm 1616 at 337) — one of them thrashing
# at 1258 faults/s for a few minutes before the raise path caught it, which is
# a customer feeling something. The population this exists for is idle for
# DAYS (the back-from-vacation guest), so 24h costs almost none of the prize
# and moves the probe clear of a working pause. Total decay of a fully idle
# guest is still ~1 day thanks to the 1h step pacing below.
BUSY_CPU_PCT=${BUSY_CPU_PCT:-20}      # v13: >= this % of the guest's cores = computing, not idle (0 = off)
BUSY_CPU_COST=${BUSY_CPU_COST:-10}    # v13: idle credits a computing run costs
LOWER_COOLDOWN_RUNS=${LOWER_COOLDOWN_RUNS:-60}  # calm runs to re-earn between -4G steps (1h)
# v9: seeding an original floor for a guest we never raised is now allowed on
# OVER-COMMITTED nodes too, where 70 guests / ~700 GB were stranded forever.
# It costs twice the idle credit there (48 h of quiet instead of 24) because
# that is the node where a lowered guest can actually be squeezed. Set
# SEED_OVERCOMMITTED=0 in /etc/default/neuravps-balloon-reconciler to go back
# to v8 behaviour on a single node without touching the fleet.
SEED_OVERCOMMITTED=${SEED_OVERCOMMITTED:-1}
SEED_IDLE_RUNS_OC=${SEED_IDLE_RUNS_OC:-2880}
REBOUND_WINDOW_S=${REBOUND_WINDOW_S:-86400}   # RAISE within this of our LOWER = bounce
BACKOFF_BASE_S=${BACKOFF_BASE_S:-172800}      # lower-block after 1st bounce (48h), x2 each
BACKOFF_MAX_S=${BACKOFF_MAX_S:-1209600}       # bounce-block cap (14d)
FLOOR_TARGET_FALLBACK_PCT=${FLOOR_TARGET_FALLBACK_PCT:-60}  # unknown plan size -> % of max
STEP_MB=${STEP_MB:-4096}
FLOOR_BUDGET_PCT=${FLOOR_BUDGET_PCT:-90}  # sum(floors) cap as % of node RAM
# 90 since 2026-08-16. The 07-29 note below called 80 "the last notch", but that
# was PAPER saturation, not physical: the 08-16 live sweep (86 AX162, 0 fails)
# measured 40% of physical RAM idle (8.6 TB avail, median 85 GB/node), KSM
# deduplicating 6.25 TB (~73 GB/node), zswap at 2.25x and memory PSI 0.00
# fleet-wide; nodes 186/190/193 have run for months at 1.31-1.39x floors over
# physical RAM without pressure. Floors are balloon targets, not consumption —
# the real guard is HOST_FREE_MIN_MB (unchanged). Rolled to all 86 AX162 via
# /etc/default on 2026-08-16, together with defrag FLOOR 0.90 and the sales
# gate capacityGates 0.80.
# History below kept for the shape of previous raises:
# 80 since 2026-07-29 (60 -> 70 on the 28th, 70 -> 80 the next day). At 60 the cap was refusing customers RAM they
# already pay for on nodes with ~50 GB of physically FREE memory: 5 of 56 SQX
# nodes were budget-blocked with 251 GB idle between them, and the hourly relief
# escalated "no destination" because every candidate node was equally capped
# (13 nodes >=95% of budget, 23 more at 85-95%). Guiding case: 0000056 vm1835, a
# vps-d pinned at 14,848 MB of its contracted 35,840 MB, thrashing while its host
# sat on 50 GB free.
# Safe because the REAL starvation guard is HOST_FREE_MIN_MB below (12 GB), which
# is unchanged and independent: the reconciler still refuses to raise a floor
# when the host is genuinely short. The 60% was a conservative proxy in front of
# a gate that already exists. Rolled out fleet-wide via
# /etc/default/neuravps-balloon-reconciler (sourced by v4/v5/v6 alike, so it did
# not require redeploying the script); after the change no node in the fleet has
# a blocked guest and floors sit at 81% of the new budget.
# 2026-07-29: the fleet absorbed the whole 60->70 raise in ONE DAY — 37 of 56
# nodes reached >=95% of the new ceiling and the best destination in the entire
# fleet fell 1.1 GB short of accepting the smallest plan that exists, so relief
# escalated "no destination" hourly with real customers thrashing (0000204
# vm1868 2h at up to 3023 faults/s, 0000056 vm1835 pinned at 41% of its
# contracted RAM, 0000054 vm492). Simulated before applying: if every floor grew
# to the new 80% ceiling — a worst case that cannot actually happen — only 3 of
# 56 nodes would approach HOST_FREE_MIN_MB, and that guard is what stops them.
# NOTE: this is NOT auto_provision's SQX_FLOOR_BUDGET_FACTOR (0.80 since
# 2026-08-16), which
# gates how many VMs are SOLD per node. Two knobs on purpose — raising the sales
# gate would spend this headroom on new VMs and bring the thrashing back.
# And defrag.py's FLOOR must move WITH this one: it measures destination room
# against the same ceiling, and leaving them out of step broke relief on the 28th.
HOST_FREE_MIN_MB=${HOST_FREE_MIN_MB:-12288}
# v11 entitlement band (see header). ON by default since 2026-11-28: the 24 h
# canary on 0000096 halved NO BUDGET (113 -> 60/24 h) with PSI 0 and >= 44 GB
# available, then it went to all 88 SQX nodes via /etc/default. Default 1 so a
# NEW or REINSTALLED node (first_boot.sh curls this file from master) does not
# come back silently without it. /etc/default still wins: ENTITLE_ENABLED=0.
ENTITLE_ENABLED=${ENTITLE_ENABLED:-1}
ENTITLE_AVAIL_MIN_MB=${ENTITLE_AVAIL_MIN_MB:-28672}  # real MemAvailable needed to exceed the paper budget
BLOCKED_RUNS_MIN=${BLOCKED_RUNS_MIN:-10}  # leaky blocked-counter level (+1 blocked/-1 calm run) that asks for relief
[ -f /etc/default/neuravps-balloon-reconciler ] && . /etc/default/neuravps-balloon-reconciler

STATE_DIR=/var/lib/neuravps-balloon
exec 9>/run/neuravps-ram.lock
flock -n 9 || exit 0  # shared with demand boosts; no overlapping writers
RUN_RATES=/var/run/neuravps-balloon-rates.tsv
RUN_STATUS=/var/run/neuravps-balloon-status.json
mkdir -p "$STATE_DIR"
FLOORS="$STATE_DIR/floors.json"; [ -f "$FLOORS" ] || echo '{}' > "$FLOORS"
# vmid<TAB>faults<TAB>epoch<TAB>idle_runs<TAB>blocked_runs<TAB>last_lower_epoch<TAB>bounces<TAB>lower_block_until
# (columns 6-8 are v7's bounce memory; a v6 file reads fine, they default 0)
SAMPLES="$STATE_DIR/samples.tsv"
touch "$SAMPLES"
# v13: vmid<TAB>qemu pid<TAB>cpu ticks<TAB>epoch. Own file: samples.tsv keeps its
# 8 columns, which ram-guard's migration state transfer also writes.
CPUST="$STATE_DIR/cpu.tsv"
touch "$CPUST"
CLK_TCK=$(getconf CLK_TCK 2>/dev/null || echo 100)

# v7: walk-back target for a VM — the plan's measured young-settle floor
# (pricingPlans ram_min_observed, the same number placement reserves), mapped
# from the configured max; never below the recorded original. `orig` (plan
# ram_min at creation) is the level PROVEN inadequate — see the v6 autopsy.
floor_target() {  # $1 = max MB, $2 = orig MB -> echoes target MB
  local mx=$1 orig=$2 t
  case "$mx" in
    16384) t=8397  ;;   # vps-a 16G  -> 8.2G (gen 2026-08-16)
    19456) t=9932  ;;   # vps-a 19G / vps-b 19G (gen 2026-08-16) -> 9.7G
    23552) t=12186 ;;   # vps-b 23G  -> 11.9G
    31744) t=15872 ;;   # vps-c 31G  -> 15.5G
    33792) t=24371 ;;   # vps-d 33G  -> 23.8G (gen 2026-08-16)
    35840) t=25805 ;;   # vps-d 35G  -> 25.2G
    46080) t=44134 ;;   # 45G: vps-e (gen 2026-08-17) -> 43.1G, AND the legacy
                        # 16c vps-d 45G whose measured mean is 40.6G. The
                        # lookup only sees the size, so take the HIGHER of the
                        # two: under-decaying a vps-d costs a little paper
                        # budget, over-decaying a vps-e is the v5 failure.
    32768) t=23654 ;;   # vps-d 32G  -> 23.1G (gen 2026-08-24)
    43008) t=41164 ;;   # vps-e 42G  -> 40.2G (gen 2026-08-24). SIN esta entrada
                        # el fallback del 60% le pondria 25.2G a un invitado
                        # que corre SQX con -Xmx 35G: exactamente el fallo de
                        # v5. Una talla nueva de plan SIEMPRE se anade aqui
                        # ANTES de que salga a la venta.
    49152) t=47104 ;;   # vps-e 48G  -> 46G
    61440) t=53453 ;;   # vps-e 60G  -> 52.2G (grandfathered gen)
    *)     t=$(( mx * FLOOR_TARGET_FALLBACK_PCT / 100 )) ;;
  esac
  [ "$t" -lt "$orig" ] && t=$orig
  echo "$t"
}

# v11: what the guest needs to run SQX at its canonical heap: -Xmx + 4 GB,
# -Xmx = RAM - 7 GB (neuravps-sqx-xmx-fixed-overhead) -> memory - 3 GB; the
# 60 GB grandfathered vps-e runs -Xmx46 -> 50 GB. Never above max.
entitle_mb() {  # $1 = max MB -> echoes entitlement MB
  local mx=$1 e
  if [ "$mx" -ge 61440 ]; then e=51200; else e=$(( mx - 3072 )); fi
  [ "$e" -gt "$mx" ] && e=$mx
  [ "$e" -lt 0 ] && e=0
  echo "$e"
}
entitle_raises=0; entitle_lowers=0

ram_mb=$(( $(awk '/MemTotal/{print $2}' /proc/meminfo) / 1024 ))
avail_mb=$(( $(awk '/MemAvailable/{print $2}' /proc/meminfo) / 1024 ))
pending_mb=$(python3 - <<'PY'
import json,time
from pathlib import Path
p=Path('/var/lib/neuravps-balloon/pending-boosts.json')
try:
    print(sum(v['mb'] for v in json.loads(p.read_text()).values() if v['until'] > time.time()) if p.exists() else 0)
except Exception:
    print(1 << 40)  # unreadable reservations cannot become free capacity
PY
)
granted_mb=0
now=$(date +%s)

# --- node-level REAL disk swap-in + IO pressure ----------------------------
# The per-VM `rate` below comes from major_page_faults, and that counter scores
# a zswap hit exactly like a disk read. This fleet runs zswap on purpose, so
# most "faults" are compressed RAM costing microseconds, not I/O.
#
# Measured 2026-07-29 across 40 SQX nodes: pswpin was 0 on 38 of them (max
# 12/s) while zswpin reached 2030/s on one node whose PSI io was 0.00. On
# 0000214 the same day a guest read 1216 faults/s with 0 pages/s from disk.
# That is enough to escalate a LIVE CUSTOMER MIGRATION (defrag thrash-relief)
# on a node doing no disk I/O at all — which is exactly what happened.
#
# So export the two signals that do separate harm from cheap paging. The floor
# RAISE path deliberately keeps using faults: raising a floor is harmless and
# self-correcting, and it is what actually helped the guest above. Only the
# escalation needs the stricter evidence.
SWAPST="$STATE_DIR/swapin.tsv"
pswpin_now=$(awk '/^pswpin/{print $2}' /proc/vmstat)
pswpin_ps=0
if [ -r "$SWAPST" ]; then
  read -r p_prev t_prev < "$SWAPST" 2>/dev/null || true
  if [ -n "${p_prev:-}" ] && [ -n "${t_prev:-}" ] && [ "$now" -gt "${t_prev:-0}" ] \
     && [ "${pswpin_now:-0}" -ge "${p_prev:-0}" ]; then
    pswpin_ps=$(( (pswpin_now - p_prev) / (now - t_prev) ))
  fi
fi
printf '%s %s\n' "${pswpin_now:-0}" "$now" > "$SWAPST" 2>/dev/null || true
psi_io_pct=$(awk -F'avg300=' '/^some/{split($2,x," ");print x[1];exit}' \
             /proc/pressure/io 2>/dev/null)
psi_io_pct=${psi_io_pct:-0}

write_status() {  # $1 = blocked-entries JSON fragment ("" when none)
  local tmp
  tmp=$(mktemp /var/run/.neuravps-balloon-status.XXXXXX) || return 0
  chmod 644 "$tmp"
  printf '{"ts":%s,"ram_mb":%s,"avail_mb":%s,"committed_mb":%s,"floors_sum_mb":%s,"budget_mb":%s,"pswpin_ps":%s,"psi_io_pct":%s,"overcommitted":%s,"entitle_enabled":%s,"entitle_raises":%s,"entitle_lowers":%s,"blocked":[%s]}\n' \
    "$now" "$ram_mb" "$avail_mb" "${committed:-0}" "${floors_sum:-0}" "${budget_mb:-0}" \
    "${pswpin_ps:-0}" "${psi_io_pct:-0}" "${overcommitted:-0}" "${ENTITLE_ENABLED:-0}" \
    "${entitle_raises:-0}" "${entitle_lowers:-0}" "$1" > "$tmp"
  mv "$tmp" "$RUN_STATUS"
}

# --- collect running ballooning VMs: vmid|floor|max ---
# The `=()` matters: `declare -A x` DECLARES without assigning, so on a node
# with no ballooning VMs `${#CUR_FLOOR[@]}` below trips `set -u` with
# "unbound variable" and the run dies at the very guard written to handle
# that case. Silent since forever on the empty SQX nodes — 8 of them were
# crashing every minute and never wrote a status file (found 2026-08-27
# while rolling v9; the fault predates it).
declare -A CUR_FLOOR=() CUR_MAX=() LOCKED_VMS=() CUR_CORES=() CUR_PID=()
committed=0; floors_sum=0
for pf in /var/run/qemu-server/*.pid; do
  [ -e "$pf" ] || continue
  v=$(basename "$pf" .pid); conf="/etc/pve/qemu-server/$v.conf"
  [ -f "$conf" ] || continue
  mx=$(awk -F': ' '/^memory:/{print $2;exit}' "$conf"); mx=${mx:-0}
  fl=$(awk -F': ' '/^balloon:/{print $2;exit}' "$conf"); fl=${fl:-0}
  committed=$(( committed + mx ))
  if [ "$fl" -le 0 ]; then
    floors_sum=$(( floors_sum + mx ))  # fixed guests also consume the budget
    continue
  fi
  floors_sum=$(( floors_sum + fl ))
  # A migrating/backup-locked guest still consumes capacity but is not ours
  # to tune. Preserve its history for the migration state transfer.
  if grep -q '^lock:' "$conf"; then
    LOCKED_VMS[$v]=1
    continue
  fi
  # NB: fl==mx stays managed (a VM we raised to max must lower again later);
  # deliberately-fixed VMs are protected by the floors.json-only LOWER rule.
  CUR_FLOOR[$v]=$fl; CUR_MAX[$v]=$mx
  CUR_CORES[$v]=$(awk -F': ' '/^\[/{exit} /^cores:/{c=$2} /^sockets:/{s=$2} END{print (c?c:1)*(s?s:1)}' "$conf")
  CUR_PID[$v]=$(cat "$pf" 2>/dev/null)
done
budget_mb=$(( ram_mb * FLOOR_BUDGET_PCT / 100 ))
if [ "${#CUR_FLOOR[@]}" -eq 0 ]; then
  : > "$RUN_RATES"; write_status ""; exit 0
fi
# Over-commitment decides whether a guest CAN be squeezed, and therefore
# whether the RAISE path means anything — but it must NOT gate the whole run.
#
# v7 (2026-08-17) removed the blanket early exit that used to end the run here
# on any node with committed <= 1.05x RAM. That exit froze the ratchet in place
# on 68 of 86 AX162: floors on those nodes can only ever have gone UP (they were
# raised while the node was busier, then VMs migrated away), and nothing could
# ever walk them back. Measured on 0000015 that day — oc 0.79, every guest at
# actual == max, so NOBODY was squeezed — yet floors summed to 189 GB with four
# of six guests pinned at 100 % of their RAM as floor. Walking those back to the
# measured targets releases ~67 GB of SALES budget on that one node while
# removing not a single MB from any guest: an unsqueezed guest keeps actual==max
# regardless of its floor, because the floor is a minimum, not an allocation.
# That is the bulk of the prize this whole mechanism exists for.
overcommitted=1
[ "$committed" -le $(( ram_mb * 105 / 100 )) ] && overcommitted=0

# --- previous samples ---
declare -A P_F P_T P_IDLE P_BLOCKED P_LLOW P_BNC P_BLKU
while IFS=$'\t' read -r v f t i b ll bo bu; do
  [ -n "${v:-}" ] || continue
  P_F[$v]=$f; P_T[$v]=$t; P_IDLE[$v]=${i:-0}; P_BLOCKED[$v]=${b:-0}
  P_LLOW[$v]=${ll:-0}; P_BNC[$v]=${bo:-0}; P_BLKU[$v]=${bu:-0}
done < "$SAMPLES"
declare -A P_CPID=() P_CTICK=() P_CT=()
while IFS=$'\t' read -r v p c t; do
  [ -n "${v:-}" ] || continue
  P_CPID[$v]=$p; P_CTICK[$v]=$c; P_CT[$v]=$t
done < "$CPUST"
tmp_cpu=$(mktemp "$STATE_DIR/.cpu.XXXXXX")
# temps in the SAME dir as their target: mv is then an atomic rename (a /tmp
# mktemp crosses filesystems -> copy+rm -> readers can catch a half/empty file)
tmp_samples=$(mktemp "$STATE_DIR/.samples.XXXXXX")
tmp_rates=$(mktemp /var/run/.neuravps-balloon-rates.XXXXXX)
chmod 644 "$tmp_rates"
blocked_json=""
for v in "${!LOCKED_VMS[@]}"; do
  [ -n "${P_F[$v]:-}" ] && printf '%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\n' "$v" "${P_F[$v]}" "${P_T[$v]}" "${P_IDLE[$v]:-0}" "${P_BLOCKED[$v]:-0}" "${P_LLOW[$v]:-0}" "${P_BNC[$v]:-0}" "${P_BLKU[$v]:-0}" >> "$tmp_samples"
done

for v in "${!CUR_FLOOR[@]}"; do
  # One monitor call, two facts: the fault counter AND how much RAM the guest
  # currently holds (`actual`). The second one is what tells a SQUEEZED guest
  # apart from one that is paging with everything we sold it.
  binfo=$(printf 'info balloon\n' | timeout 3 qm monitor "$v" 2>/dev/null | tr -d '\r')
  f1=$(printf '%s' "$binfo" | grep -oE 'major_page_faults=[0-9]+' | cut -d= -f2)
  actual=$(printf '%s' "$binfo" | grep -oE 'actual=[0-9]+' | cut -d= -f2)
  updated=$(printf '%s' "$binfo" | grep -oE 'last_update=[0-9]+' | cut -d= -f2)
  sample_now=$(date +%s)
  if [ -z "$f1" ] || [ -z "$updated" ] || [ -z "$actual" ] \
     || [ $(( sample_now - ${updated:-0} )) -gt 120 ] \
     || [ "${updated:-0}" -gt $(( sample_now + 5 )) ]; then
    # Missing/stale guest telemetry must not earn idle credit. Preserve backoff.
    [ -n "${P_F[$v]:-}" ] && printf '%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\n' "$v" "${P_F[$v]}" "${P_T[$v]}" "${P_IDLE[$v]:-0}" "${P_BLOCKED[$v]:-0}" "${P_LLOW[$v]:-0}" "${P_BNC[$v]:-0}" "${P_BLKU[$v]:-0}" >> "$tmp_samples"
    continue
  fi
  current_avail=$(( $(awk '/MemAvailable/{print $2}' /proc/meminfo) / 1024 ))
  conservative_avail=$(( avail_mb - granted_mb ))
  [ "$current_avail" -lt "$conservative_avail" ] && conservative_avail=$current_avail
  conservative_avail=$(( conservative_avail - pending_mb ))
  # v13: % of the guest's cores used since the previous run (-1 = unknown).
  cpu_pct=-1
  ticks=$(sed 's/.*) //' "/proc/${CUR_PID[$v]:-0}/stat" 2>/dev/null | awk '{print $12+$13}')
  if [ -n "$ticks" ]; then
    if [ "${P_CPID[$v]:-}" = "${CUR_PID[$v]}" ] && [ "$now" -gt "${P_CT[$v]:-$now}" ] \
       && [ $(( now - P_CT[$v] )) -le 180 ] && [ "$ticks" -ge "${P_CTICK[$v]}" ]; then
      cpu_pct=$(( (ticks - P_CTICK[$v]) * 100 / CLK_TCK / (now - P_CT[$v]) / ${CUR_CORES[$v]:-1} ))
    fi
    printf '%s\t%s\t%s\t%s\n' "$v" "${CUR_PID[$v]}" "$ticks" "$now" >> "$tmp_cpu"
  fi
  rate=-1
  if [ -n "${P_F[$v]:-}" ] && [ -n "${P_T[$v]:-}" ] && [ "$now" -gt "${P_T[$v]}" ] \
     && [ $(( now - P_T[$v] )) -le 180 ] && [ "$f1" -ge "${P_F[$v]}" ]; then
    rate=$(( (f1 - P_F[$v]) / (now - P_T[$v]) ))
  fi
  idle=${P_IDLE[$v]:-0}
  blocked=${P_BLOCKED[$v]:-0}
  last_lower=${P_LLOW[$v]:-0}
  bounces=${P_BNC[$v]:-0}
  block_until=${P_BLKU[$v]:-0}
  if [ "$rate" -ge 0 ]; then
    printf '%s\t%s\n' "$v" "$rate" >> "$tmp_rates"
    if [ "$rate" -ge "$RAISE_FAULTS_PS" ]; then
      idle=0   # genuine distress: hard reset is deliberate (only band that does)
      fl=${CUR_FLOOR[$v]}; mx=${CUR_MAX[$v]}
      new=$(( fl + STEP_MB )); [ "$new" -gt "$mx" ] && new=$mx
      # Only raise a guest the host is actually SQUEEZING. If it already holds
      # (almost) all of its configured RAM and is still faulting, the paging is
      # INSIDE the guest — an -Xmx above its plan, a 200 GB databank on a 33 GB
      # box — and a bigger floor cannot help: it has nothing more to be given.
      # Raising anyway is how floors reached 100 % of RAM on nodes that were
      # never even over-committed (measured on 0000015, 2026-08-17: 4 of 6
      # guests pinned at max with actual == max the whole time). This is the
      # ratchet's SOURCE, and it matches the entitlement policy support already
      # follows: a guest with all its RAM that pages is a plan conversation,
      # not an infrastructure fix.
      if [ -n "${actual:-}" ] && [ "$actual" -ge $(( mx * 98 / 100 )) ]; then
        blocked=0   # nothing placement or the floor can do for this guest
        new=$fl     # fall through to the sample write without touching it
      fi
      # v11 entitlement band: blocked ONLY by the paper budget, still below
      # memory - 3 GB, and the host has the RAM for real -> go straight to the
      # entitlement (not +4G a minute: the guest is already paging).
      ent_raise=0
      if [ "$new" -gt "$fl" ] && [ "$ENTITLE_ENABLED" = 1 ] \
         && [ $(( floors_sum + new - fl )) -gt "$budget_mb" ]; then
        ent=$(entitle_mb "$mx")
        # v13: partial grant when the whole step does not fit under the cap
        room=$(( fl + ram_mb - HOST_FREE_MIN_MB - floors_sum ))
        [ "$ent" -gt "$room" ] && [ "$room" -ge $(( fl + 1024 )) ] && ent=$room
        # absolute cap: guaranteed minimums never exceed RAM - HOST_FREE_MIN
        if [ "$fl" -lt "$ent" ] && [ "$conservative_avail" -ge "$ENTITLE_AVAIL_MIN_MB" ] \
           && [ "$conservative_avail" -ge $(( HOST_FREE_MIN_MB + ent - fl )) ] \
           && [ $(( floors_sum + ent - fl )) -le $(( ram_mb - HOST_FREE_MIN_MB )) ]; then
          new=$ent; ent_raise=1
        fi
      fi
      if [ "$new" -gt "$fl" ]; then
        if [ "$ent_raise" = 1 ] || { [ $(( floors_sum + new - fl )) -le "$budget_mb" ] \
           && [ "$conservative_avail" -ge $(( HOST_FREE_MIN_MB + new - fl )) ]; }; then
          # remember the ORIGINAL floor before our first touch
          python3 - "$FLOORS" "$v" "$fl" <<'PY'
import json,sys
p,v,fl=sys.argv[1],sys.argv[2],int(sys.argv[3])
d=json.load(open(p))
if v not in d: d[v]=fl; json.dump(d,open(p,"w"))
PY
          if qm set "$v" --balloon "$new" >/dev/null 2>&1; then
            # `qm set` only moves the MINIMUM. Above the host's ballooning
            # target pvestatd runs in SHRINK mode and never grows a guest that
            # sits below its new minimum (PVE::AutoBalloon: grow only when the
            # host goal is positive), so without this push the raise gave the
            # guest nothing — seen 2026-11-27 on 0000096 vm 430: floor
            # 15872->28672, actual stuck at 21731 until the HMP push, then
            # 28672 in 30 s. Never below what the guest has.
            if [ -n "${actual:-}" ] && [ "$actual" -lt "$new" ]; then
              printf 'balloon %s\n' "$new" | timeout 3 qm monitor "$v" >/dev/null 2>&1 \
                || logger -t neuravps-balloon " PUSH-FAIL vm $v live target ${new}MB (floor set; guest still at ${actual}MB)"
            fi
            granted_mb=$(( granted_mb + new - fl ))
            floors_sum=$(( floors_sum + new - fl ))
            blocked=0
            if [ "$ent_raise" = 1 ]; then
              entitle_raises=$(( entitle_raises + 1 ))
              # Reserve the grant for welcome-boost/boot guard (ram-guard reads
              # pending-boosts.json): QEMU has not consumed it yet, and a band
              # raise can be 20-30 GB, so MemAvailable alone would lend the
              # same pages twice.
              python3 - "$STATE_DIR/pending-boosts.json" "$v" "$(( new - fl ))" <<'PY' || true
import json,os,sys,time
p,v,mb=sys.argv[1],sys.argv[2],int(sys.argv[3])
try: d=json.load(open(p))
except Exception: d={}
now=time.time()
d={k:x for k,x in d.items() if x.get('until',0)>now}
d['rec-'+v]={'mb':mb,'until':now+120}
t=p+'.%d.tmp'%os.getpid(); json.dump(d,open(t,'w')); os.replace(t,p)
PY
              logger -t neuravps-balloon " RAISE vm $v floor ${fl}->${new}MB (thrash ${rate}/s; ENTITLEMENT over paper budget: floors_sum=${floors_sum}MB budget=${budget_mb}MB avail=${conservative_avail}MB)"
            else
              logger -t neuravps-balloon " RAISE vm $v floor ${fl}->${new}MB (thrash ${rate}/s; floors_sum=${floors_sum}MB budget=${budget_mb}MB)"
            fi
            # v7 bounce memory: a raise soon after OUR lower means we probed
            # below the real working set — back off exponentially.
            #
            # ONE bounce per lower->raise EPISODE, not per raise step. Clearing
            # last_lower is what enforces that, and it is load-bearing: a guest
            # that comes back hungry is walked up in +4G steps by the loop
            # above, and each of those steps used to re-enter this branch. Real
            # case that exposed it (canary 0000013, 2026-08-17): vm 1502 was
            # lowered ONCE, then raised four times over 40 min as it recovered,
            # and scored bounces #1-#4 — escalating its own lower-block from
            # 48h to 336h and making the fleet-enable bounce metric read 8
            # bounces on a node that had really had 3 bad probes. Safe in the
            # conservative direction, but wrong, and it hid the real rate.
            if [ "$last_lower" -gt 0 ] && [ $(( now - last_lower )) -le "$REBOUND_WINDOW_S" ]; then
              bounces=$(( bounces + 1 ))
              if [ "$bounces" -ge 8 ]; then
                backoff=$BACKOFF_MAX_S   # shift would overflow long before this
              else
                backoff=$(( BACKOFF_BASE_S << (bounces - 1) ))
                [ "$backoff" -gt "$BACKOFF_MAX_S" ] && backoff=$BACKOFF_MAX_S
              fi
              block_until=$(( now + backoff ))
              logger -t neuravps-balloon " BOUNCE vm $v (raise $(( (now - last_lower) / 60 ))min after lower; bounce #${bounces}) — lower blocked $(( backoff / 3600 ))h"
              last_lower=0   # episode closed: further raise steps are recovery
            fi
          fi
        else
          blocked=$(( blocked + 1 ))
          logger -t neuravps-balloon " vm $v thrashing ${rate}/s but NO BUDGET (floors_sum=${floors_sum}+${STEP_MB}>${budget_mb}MB or avail=${avail_mb}MB<${HOST_FREE_MIN_MB}; blocked level ${blocked}) — placement should relieve this node"
        fi
      else
        blocked=0   # floor already at max: nothing placement can add (entitlement case)
      fi
    elif [ "$BUSY_CPU_PCT" -gt 0 ] && [ "$cpu_pct" -ge "$BUSY_CPU_PCT" ]; then
      # v13: few faults but computing. Not idle: costs credit, never lowers.
      [ "$idle" -gt "$IDLE_RUNS_TO_LOWER" ] && idle=$IDLE_RUNS_TO_LOWER
      idle=$(( idle - BUSY_CPU_COST )); [ "$idle" -lt 0 ] && idle=0
      [ "$blocked" -gt 0 ] && blocked=$(( blocked - 1 ))
    elif [ "$BUSY_CPU_PCT" -gt 0 ] && [ "$cpu_pct" -lt 0 ] && [ "$rate" -lt "$IDLE_FAULTS_PS" ]; then
      # v13: CPU unknown (first run after deploy/boot): no evidence of idleness.
      [ "$blocked" -gt 0 ] && blocked=$(( blocked - 1 ))
    elif [ "$rate" -lt "$IDLE_FAULTS_PS" ]; then
      [ "$blocked" -gt 0 ] && blocked=$(( blocked - 1 ))   # decay, not reset (oscillators)
      idle=$(( idle + 1 ))
      if [ "$LOWER_ENABLED" = 1 ] && [ "$idle" -ge "$IDLE_RUNS_TO_LOWER" ] \
         && [ "$now" -ge "$block_until" ]; then
        # v7 budget gate: never START a lower this node could not undo — a
        # re-raise needs a step of budget headroom AND a healthy host. The
        # 0.80 sales gate under the 0.90 ceiling keeps the last band
        # reconciler-only, so released budget cannot ALL be resold.
        fl=${CUR_FLOOR[$v]}; mx=${CUR_MAX[$v]}
        # v11: over the paper budget a step may still start if giving it back
        # is possible through the entitlement band (floor within it and the
        # host passes the same physical check) — otherwise entitled raises
        # could never decay and the node would stay over budget for good.
        ent_lower=0
        lower_ok=0
        if [ $(( budget_mb - floors_sum )) -ge "$STEP_MB" ] \
           && [ "$conservative_avail" -ge $(( HOST_FREE_MIN_MB + STEP_MB )) ]; then
          lower_ok=1
        elif [ "$ENTITLE_ENABLED" = 1 ] \
           && [ "$(( fl - STEP_MB > $(floor_target "$mx" 0) ? fl - STEP_MB : $(floor_target "$mx" 0) ))" -le "$(entitle_mb "$mx")" ] \
           && [ "$conservative_avail" -ge $(( ENTITLE_AVAIL_MIN_MB + STEP_MB )) ]; then
          # the floor AFTER the step must sit inside the band (so the band can
          # give it back); a floor at max from an older boost qualifies once
          # one 4G step lands it under memory - 3 GB.
          lower_ok=1; ent_lower=1
        fi
        if [ "$lower_ok" = 1 ]; then
          orig=$(python3 - "$FLOORS" "$v" "$mx" "$fl" <<'PY'
import json,sys
d=json.load(open(sys.argv[1])); v=sys.argv[2]; mx=int(sys.argv[3]); fl=int(sys.argv[4])
print(d.get(v, ""))
PY
)
          # No floors.json record = we never raised this VM ourselves, so we do
          # not know its original floor. v4-v7 stopped here ("hands off"), and
          # that is why the canary on 0000238 did nothing at all: floors.json
          # was EMPTY while both guests sat pinned at 100 % of their RAM. The
          # record is lost routinely — a VM migrated in by defrag arrives
          # without one, and ~13-20 VMs move every day — so "only what we
          # raised" quietly excludes much of the fleet forever.
          #
          # v8 seeds the estimate the header has documented since v2 but nobody
          # implemented: min(current floor, 30 % of max), 30 % being the plan
          # baseline these floors started from. It is only a LOWER BOUND for
          # floor_target, which still refuses to go under the plan's measured
          # settle point, so seeding can never decay a guest below what its plan
          # is known to need.
          #
          # v8 gated this to UNDER-COMMITTED nodes: there a guest sits at
          # actual == max no matter what its floor says, so seeding + decaying
          # takes nothing from it today and is reversible with budget to spare.
          # On an over-committed node a lowered guest can be squeezed within
          # the minute, so the strict rule stayed: touch only what we raised.
          #
          # v9 opens that door, because the fleet sweep of 2026-08-27 showed
          # what it was costing. 163 guests across 61 of the 86 SQX nodes run
          # with balloon == memory, holding 4,517 GB immovably, median age 114
          # days. SEVENTY of them are on over-committed nodes with no
          # floors.json record — the exact intersection this gate excluded, so
          # they could never decay, ever. That is ~700 GB, about 53 sellable
          # VMs, on iron already paid for.
          #
          # What makes it safe is what was already required and stays required:
          # a full IDLE_RUNS_TO_LOWER of leaky idle credit (24 h of quiet, and
          # DOUBLE that here — see SEED_IDLE_RUNS_OC), budget headroom to undo
          # the step, HOST_FREE_MIN_MB of real free memory, and a floor_target
          # that never goes below the plan's MEASURED settle point. A guest
          # that starts faulting is raised back within the minute by the RAISE
          # branch above. An idle guest giving RAM back on a tight node is the
          # whole point of this daemon, not a hazard.
          seed_ok=0
          if [ "$overcommitted" = 0 ]; then
            seed_ok=1
          elif [ "$SEED_OVERCOMMITTED" = 1 ] && [ "$idle" -ge "$SEED_IDLE_RUNS_OC" ]; then
            seed_ok=1
          fi
          if [ -z "$orig" ] && [ "$seed_ok" = 1 ]; then
            est=$(( mx * 30 / 100 ))
            [ "$fl" -lt "$est" ] && est=$fl
            python3 - "$FLOORS" "$v" "$est" <<'PY'
import json,sys
p,v,est=sys.argv[1],sys.argv[2],int(sys.argv[3])
d=json.load(open(p))
if v not in d:
    d[v]=est
    json.dump(d,open(p,"w"))
PY
            orig=$est
            _why="nodo holgado"
            [ "$overcommitted" = 1 ] && _why="sobrecomprometido, credito ocioso ${idle}>=${SEED_IDLE_RUNS_OC}"
            logger -t neuravps-balloon " SEED vm $v original floor estimated ${est}MB (sin registro; ${_why}; guest at its max)"
          fi
          # v7: the target is the plan's measured settle floor, never `orig`.
          if [ -n "$orig" ]; then
            tgt=$(floor_target "$mx" "$orig")
            # >= 256 MB above target: a 1 MB rounding gap (9.7 GB = 9933 vs
            # 9932) must not cost a LOWER that arms bounce accounting.
            if [ "$fl" -ge $(( tgt + 256 )) ]; then
              new=$(( fl - STEP_MB )); [ "$new" -lt "$tgt" ] && new=$tgt
              if qm set "$v" --balloon "$new" >/dev/null 2>&1; then
                floors_sum=$(( floors_sum - fl + new ))
                last_lower=$now
                [ "$ent_lower" = 1 ] && entitle_lowers=$(( entitle_lowers + 1 ))
                logger -t neuravps-balloon " LOWER vm $v floor ${fl}->${new}MB (idle credit ${idle}; target=${tgt}MB bounces=${bounces}$([ "$ent_lower" = 1 ] && echo '; via entitlement band'))"
                # PACE the walk-back: spend the credit so the next -4G step
                # needs LOWER_COOLDOWN_RUNS more calm runs.
                idle=$(( IDLE_RUNS_TO_LOWER - LOWER_COOLDOWN_RUNS ))
                [ "$idle" -lt 0 ] && idle=0
              fi
            fi
          fi
        fi
      fi
    else
      # MIDDLE BAND (IDLE_FAULTS_PS <= rate < RAISE_FAULTS_PS): mild activity,
      # NOT distress. v4 hard-reset idle here; with IDLE_FAULTS_PS=5 (barely
      # above noise) that is what made floors a one-way ratchet -- a raised VM
      # sits in this band 22% of minutes, so 30 CONSECUTIVE calm runs never
      # happened (p=0.06%). Decay instead: a busy minute COSTS a calm minute,
      # it does not erase the credit earned so far.
      [ "$idle" -gt 0 ] && idle=$(( idle - 1 ))
      [ "$blocked" -gt 0 ] && blocked=$(( blocked - 1 ))   # decay, not reset (oscillators)
    fi
  fi
  # emit on LEVEL, not on this-run state: an oscillator at level >= MIN must be
  # visible to the hourly relief tick even if this exact minute was calm
  if [ "$blocked" -ge "$BLOCKED_RUNS_MIN" ]; then
    [ -n "$blocked_json" ] && blocked_json="${blocked_json},"
    blocked_json="${blocked_json}{\"vmid\":${v},\"rate\":${rate:--1},\"floor_mb\":${CUR_FLOOR[$v]},\"max_mb\":${CUR_MAX[$v]},\"blocked_runs\":${blocked}}"
  fi
  printf '%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\n' "$v" "$f1" "$now" "$idle" "$blocked" "$last_lower" "$bounces" "$block_until" >> "$tmp_samples"
done
mv "$tmp_samples" "$SAMPLES"
mv "$tmp_cpu" "$CPUST"
mv "$tmp_rates" "$RUN_RATES"
write_status "$blocked_json"
exit 0
