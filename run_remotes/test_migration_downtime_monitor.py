"""Drive the real shell downtime guard through disk, RAM and terminal phases."""
import json
from pathlib import Path
import re
import shlex
import subprocess
import tempfile
import time
import unittest

SCRIPT = Path(__file__).resolve().parents[1] / 'scripts/migrate_vm.sh'
TEXT = SCRIPT.read_text()


def func(name):
    return re.search(r'(?ms)^( *)%s\(\) \{[^\n]*\n.*?^\1\}' % name, TEXT).group()


KILL = func('_descendants') + '\n' + func('_kill_job')
HELPER = '\n'.join(map(func, ('_hmp', '_migrate_status', '_proc_start', '_migrate_total', '_downtime_guard')))


def old(status):
    """QEMU <= 10."""
    return f'Migration status: {status}\ntotal time: 1000 ms\ntransferred ram: 100 kbytes\ndirty sync count: 3\n'


def new(status):
    """QEMU 11, copied from a real node (11.1.3, 2026-12-14)."""
    return (f'Status: \t\t{status}\r\nTime (ms): \t\ttotal=170607, setup=9, exp_down=75836\r\n'
            'Remaining: \t\t4.93 GiB\r\nRAM info:\r\n  Throughput (Mbps): \t932.81\r\n'
            '  Transfers: \t\ttransferred=18.4 GiB, remain=4.93 GiB\r\n  Others: \t\tdirty_syncs=2\r\n')


FORMATS = {'qemu10': old, 'qemu11': new}

MOCK = r'''#!/usr/bin/env python3
import json,os,pathlib,re,sys
p=pathlib.Path(os.environ['STATE']); s=json.loads((p/'plan').read_text())
c=sys.argv[1]
assert 'pvesh create' in c and '--output-format json' in c and '/nodes/source/qemu/123/monitor' in c
hmp=re.search(r"--command '([^']*)'",c)[1]
now=int((p/'clock').read_text())
with (p/'calls').open('a') as f: f.write(f'{now} {hmp}\n')
def at(serie):
 v=None
 for t,x in serie:
  if now>=t: v=x
 return v
if hmp=='info migrate':
 print(json.dumps(s['cancelled'] if (p/'cancelled').exists() else at(s['migrate'])))
elif hmp=='info migrate_parameters':
 ms=at(s['limit']); print(json.dumps('announce-initial: 50 ms\r\n'+('' if ms is None else f'downtime-limit: {ms} ms\r\n')))
elif hmp=='info status': print(json.dumps(f"VM status: {s['vm']}\r\n"))
elif hmp=='migrate_cancel':
 if s['cancel_works']: (p/'cancelled').touch()
 print(json.dumps(''))
else: sys.exit('unexpected '+hmp)
'''

# What Proxmox really wrote for a VM that never converged (VM log, 2026-12-14).
DOUBLING = [[0, 1000], [100, 2000], [130, 4000], [160, 8000], [190, 16000], [220, 32000], [250, 64000], [280, 128000]]


class DowntimeGuardTests(unittest.TestCase):
    def run_guard(self, migrate, limit=((0, 1000),), *, ceiling=30, initial=1, vm='running',
                  cancelled=None, cancel_works=True):
        """Time-driven: `migrate` and `limit` are [second, value] steps; sleep moves the clock."""
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            (path / 'plan').write_text(json.dumps({
                'migrate': migrate, 'limit': list(limit), 'vm': vm,
                'cancelled': cancelled or new('cancelled'), 'cancel_works': cancel_works}))
            (path / 'clock').write_text('0')
            mock = path / 'ssh'
            mock.write_text(MOCK)
            mock.chmod(0o700)
            body = f'''set -euo pipefail
{HELPER}
export STATE={shlex.quote(temp)}
VMID=123 SRC_NODE=source MIGRATE_DOWNTIME_INITIAL={initial} MIGRATE_DOWNTIME={ceiling}
DOWNTIME_GUARD_POLL_S=10 DOWNTIME_GUARD_RAM_POLL_S=2 DOWNTIME_GUARD_HOLD_S=15 _DT_STATE="$STATE/result"
: > "$_DT_STATE"
src_ssh() {{ {shlex.quote(str(mock))} "$@"; }}
sleep() {{ echo $(( $(cat "$STATE/clock") + $1 )) > "$STATE/clock"; }}
date() {{ cat "$STATE/clock"; }}
_info() {{ echo "info $*"; }}
_warn() {{ echo "warn $*"; }}
_downtime_guard
'''
            r = subprocess.run(['bash', '-c', body], capture_output=True, text=True, timeout=60)
            self.assertEqual(r.returncode, 0, r.stderr)
            calls = [(int(a), b) for a, b in (x.split(' ', 1) for x in (path / 'calls').read_text().splitlines())]
            self.assertFalse([c for _, c in calls if 'set_parameter' in c])
            return r.stdout, [t for t, c in calls if c == 'migrate_cancel'], (path / 'result').read_text().strip(), calls

    def test_both_formats_cancel_before_the_doubling_that_breaks_the_ceiling(self):
        for name, fmt in FORMATS.items():
            for ceiling, seen, broken in ((30, 190, 220), (90, 250, 280)):
                with self.subTest(fmt=name, ceiling=ceiling):
                    out, cancels, result, _ = self.run_guard([[0, fmt('active')]], DOUBLING, ceiling=ceiling,
                                                             cancelled=fmt('cancelled'))
                    self.assertEqual(len(cancels), 1)
                    self.assertGreaterEqual(cancels[0], seen + 15)
                    self.assertLess(cancels[0], broken - 5)
                    self.assertTrue(result.startswith('cancel no converge'), result)
                    self.assertIn('cancelo la migración de la VM 123', out)

    def test_status_is_read_in_both_formats(self):
        for name, fmt in FORMATS.items():
            for status in ('active', 'completed', 'cancelled', 'failed', 'pre-switchover'):
                with self.subTest(fmt=name, status=status):
                    r = subprocess.run(['bash', '-c', HELPER + '\n_migrate_status'], input=fmt(status),
                                       capture_output=True, text=True)
                    self.assertEqual(r.stdout.strip(), status)

    def test_converging_guest_is_left_alone(self):
        for name, fmt in FORMATS.items():
            with self.subTest(fmt=name):
                _, cancels, result, _ = self.run_guard([[0, ''], [60, fmt('active')], [175, fmt('completed')]], DOUBLING)
                self.assertEqual((cancels, result), ([], 'ram'))

    def test_last_allowed_limit_gets_its_time_to_cut_over(self):
        _, cancels, result, _ = self.run_guard([[0, new('active')], [202, new('completed')]], DOUBLING)
        self.assertEqual((cancels, result), ([], 'ram'))

    def test_disk_phase_and_previous_terminal_status_do_not_disarm(self):
        _, cancels, _, _ = self.run_guard([[0, new('cancelled')], [40, ''], [80, new('active')]], DOUBLING)
        self.assertEqual(len(cancels), 1)

    def test_limit_already_over_the_ceiling_cancels_at_once(self):
        _, cancels, result, _ = self.run_guard([[0, new('active')]], [[0, 1000], [50, 64000]])
        self.assertLessEqual(cancels[0], 54)
        self.assertIn('por encima del techo', result)

    def test_initial_limit_near_the_ceiling_is_not_a_doubling(self):
        _, cancels, _, _ = self.run_guard([[0, new('active')], [200, new('completed')]], [[0, 20000]], initial=20)
        self.assertEqual(cancels, [])

    def test_initial_limit_below_one_second_keeps_the_guard_alive(self):
        _, cancels, result, _ = self.run_guard([[0, new('active')]], [[0, 100], [30, 8000]], initial=0.1, ceiling=10)
        self.assertEqual(len(cancels), 1)
        self.assertIn('no converge con 8000 ms', result)

    def test_never_cancels_once_the_guest_is_stopped_for_the_cutover(self):
        out, cancels, result, _ = self.run_guard([[0, new('active')], [215, new('completed')]], DOUBLING,
                                                 vm='paused (finish-migrate)')
        self.assertEqual((cancels, result), ([], 'ram'))
        self.assertIn('el corte ya está en curso', out)

    def test_failed_cancel_is_retried(self):
        _, cancels, _, _ = self.run_guard([[0, new('active')], [215, new('completed')]], DOUBLING, cancel_works=False)
        self.assertGreater(len(cancels), 1)

    def test_another_migration_of_the_same_vm_is_not_cancelled(self):
        # `total` goes back: what QEMU is running now is not the migration this guard was started for.
        for name, (a, b) in {'qemu10': (old('active').replace('1000 ms', '90000 ms'), old('active')),
                             'qemu11': (new('active'), new('active').replace('total=170607', 'total=5000'))}.items():
            with self.subTest(fmt=name):
                _, cancels, result, _ = self.run_guard([[0, a], [100, b]], DOUBLING)
                self.assertEqual((cancels, result), ([], 'ram'))

    def test_orphan_guard_dies_with_its_parent(self):
        # Codex, 2026-12-14: kill -9 to migrate_vm.sh before the guard saw RAM → it cancelled the NEXT migration.
        self._orphan(reap=True)

    def test_orphan_guard_dies_even_if_its_parent_stays_a_zombie(self):
        # nvx-aliviar waits on the pipes the guard holds open, so the dead script is never reaped: same PID, same start.
        self._orphan(reap=False)

    def _orphan(self, reap):
        with tempfile.TemporaryDirectory() as temp:
            t = shlex.quote(temp)
            p = subprocess.Popen(['bash', '-c', f'''{HELPER}
VMID=1 SRC_NODE=s MIGRATE_DOWNTIME_INITIAL=1 MIGRATE_DOWNTIME=30 DOWNTIME_GUARD_POLL_S=0.2 DOWNTIME_GUARD_RAM_POLL_S=0.1 DOWNTIME_GUARD_HOLD_S=0 _DT_STATE={t}/result
src_ssh() {{ echo "$1" >> {t}/calls; [ -e {t}/ram ] || {{ echo '""'; return; }}
  case "$1" in *parameters*) echo '"downtime-limit: 64000 ms"';; *"info status"*) echo '"VM status: running"';; *) echo '"Status: active\\r\\nTime (ms): total=5, setup=1"';; esac; }}
_info() {{ :; }}; _warn() {{ :; }}
_downtime_guard & echo $! > {t}/pid; sleep 60'''], stderr=subprocess.DEVNULL)
            time.sleep(1)
            guard = int((Path(temp) / 'pid').read_text())
            p.kill()
            if reap:
                p.wait()
            else:
                self.addCleanup(p.wait)
                time.sleep(.1)
                self.assertIn(') Z ', Path(f'/proc/{p.pid}/stat').read_text())
            (Path(temp) / 'ram').touch()                 # the next migration reaches RAM
            time.sleep(1.5)
            self.assertNotIn('migrate_cancel', (Path(temp) / 'calls').read_text())
            self.assertFalse(Path(f'/proc/{guard}').exists())

    def test_unknown_format_warns_once_and_leaves_no_trace_of_ram(self):
        out, cancels, result, _ = self.run_guard([[0, 'Estado de migración = activo\n'], [300, new('active')],
                                                  [320, new('completed')]])
        self.assertEqual(out.count('no entiendo la salida'), 1)
        self.assertEqual((cancels, result), ([], 'ram'))

    def test_parent_warns_when_the_guard_never_saw_ram(self):
        block = TEXT[TEXT.index('  _dt_result=""\n'):TEXT.index('  _cutover_settle\n')]
        for state, rc, warns in (('', 0, True), ('ram', 0, False), ('', 1, False)):
            with self.subTest(state=state, rc=rc), tempfile.TemporaryDirectory() as temp:
                f = Path(temp) / 's'
                f.write_text(state)
                r = subprocess.run(['bash', '-c', f'set -euo pipefail\n{KILL}\n_warn() {{ echo "$*"; }}\nsleep 60 & _DT_PID=$!\n'
                                    f'_DT_STATE={f}\n_migrate_rc={rc}\n{block}'], capture_output=True, text=True, timeout=10)
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertEqual('no llegó a ver la fase de RAM' in r.stdout, warns)
                self.assertFalse(f.exists())

    def test_failed_migration_leaves_nobody_holding_the_vm_lock(self):
        # The Firestore writer waits up to 4 h for a cutover that never came.
        with tempfile.TemporaryDirectory() as temp:
            lock = shlex.quote(temp + '/lock')
            r = subprocess.run(['bash', '-c', f'''set -euo pipefail
{KILL}
{func("_cutover_cleanup")}
exec 9>{lock}; flock -n 9
writer() {{ python3 - <<'PY'
import time
time.sleep(30)
PY
}}
CUT_DIR={shlex.quote(temp)} _CUT_LOOP_PID="" _CUT_WATCH_PID=""
writer >/dev/null 2>&1 & _CUT_FS_PID=$!
sleep 0.5
_cutover_cleanup
'''], capture_output=True, text=True, timeout=20)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(subprocess.run(['flock', '-n', temp + '/lock', 'true']).returncode, 0)


if __name__ == '__main__':
    unittest.main()
