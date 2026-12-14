"""migrate_vm.sh: never act on «the VM is not there» without proof, and never call a long cutover a clean success."""
from pathlib import Path
import re
import shlex
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
TEXT = (ROOT / 'scripts/migrate_vm.sh').read_text()
BATCH = (ROOT / 'scripts/migrate_vms_batch.sh').read_text()


def func(name):
    return re.search(r'(?ms)^( *)%s\(\) \{[^\n]*\n.*?^\1\}' % name, TEXT).group()


def between(a, b, text=TEXT):
    i = text.index(a)
    return text[i:text.index(b, i)]


CONSTS = '\n'.join(re.findall(r'^EXIT_\w+=\d+', TEXT, re.M))
FUNCS = '\n'.join(map(func, ('_vm_probe', '_vm_probe_sure', '_migration_verdict', '_cut_started', '_uncertain', '_eqdst_prove', '_cut_problem',
                             '_descendants', '_kill_job', '_rollback')))
AFTER = between('  _migrate_log="$SSH_CTL_DIR', '  # Corte temprano de respaldo')
BEFORE = between('_pre_src=$(_vm_probe_sure src_ssh)', '# ----- Migration phase')
END = between('if [[ -n "$CUT_PROBLEM" ]]; then', '\n_ok "Migration complete')
SPEED = '2026-12-14 06:08:27 average migration speed: 68.4 MiB/s - downtime %d ms'


class Shell(unittest.TestCase):
    def sh(self, body, timeout=30):
        with tempfile.TemporaryDirectory() as t:
            self.tmp = Path(t)
            r = subprocess.run(['bash', '-c', f'''set -euo pipefail
T={shlex.quote(t)}; SSH_CTL_DIR=$T; CUT_DIR=$T; VMID=857 SRC_NODE=ORIGEN DST_NODE=DESTINO HOOKSCRIPT=h
{CONSTS}
VM_PROBE_TRIES=2 VM_PROBE_WAIT_S=0 MIGRATE_DOWNTIME=30 MIGRATE_DOWNTIME_INITIAL=1 ONLINE_FLAG=--online NAT_OK=1 FS_OK=1 DST_STATUS=running
MIGRATION_DONE=0 MIGRATION_UNCERTAIN=0 CUT_PROBLEM="" HOOKSCRIPT_DETACHED=1 TOKEN_CREATED=1 SYNC_BASE_NAT=$T/nat
printf '#!/bin/sh\\necho NAT "$@" >> %s/did\\n' "$T" > $T/nat; chmod +x $T/nat; : > $T/did
_log_to_file() {{ :; }}; _die() {{ echo "DIE $*"; exit 1; }}; _warn() {{ echo "WARN $*"; }}; _info() {{ :; }}; _ok() {{ echo "OK $*"; }}
_cutover_cleanup() {{ :; }}; _cutover_settle() {{ :; }}; _bbr_route_disarm() {{ :; }}; _ssh_close() {{ :; }}; _token_cleanup() {{ echo TOKEN >> $T/did; }}
{FUNCS}
sleep() {{ command sleep 0; }}
{body}'''], capture_output=True, text=True, timeout=timeout)
            self.did = (self.tmp / 'did').read_text()
            return r


class ProbeTests(Shell):
    """The real remote snippet, run against a fake /etc/pve, qm and pgrep."""

    def probe(self, setup):
        return self.sh(f'''mkdir -p $T/bin $T/pve/qemu-server; : > $T/pve/.version; export PATH=$T/bin:$PATH
printf '#!/bin/sh\\nexit 1\\n' > $T/bin/pgrep
printf '#!/bin/sh\\necho "cpus: 4"; echo "qmpstatus: running"; echo "status: running"\\n' > $T/bin/qm; chmod +x $T/bin/*
src_ssh() {{ bash -c "${{1//\\/etc\\/pve/$T/pve}}"; }}
{setup}
_vm_probe src_ssh''').stdout.strip()

    def test_states(self):
        conf = ': > $T/pve/qemu-server/857.conf'
        for setup, want in (
                ('', 'ABSENT'),
                (conf, 'PRESENT running -'),
                ('printf "lock: migrate\\nname: x\\n[snap]\\nlock: otro\\n" > $T/pve/qemu-server/857.conf', 'PRESENT running migrate'),
                ('printf "name: x\\n[snap]\\nlock: otro\\n" > $T/pve/qemu-server/857.conf', 'PRESENT running -'),
                ("printf '#!/bin/sh\\nexit 0\\n' > $T/bin/pgrep", 'ORPHAN'),
                ("printf '#!/bin/sh\\nexit 3\\n' > $T/bin/pgrep", 'UNREADABLE'),                   # pgrep itself failed: proves nothing
                ("printf '#!/bin/sh\\nexit 2\\n' > $T/bin/pgrep", 'UNREADABLE'),
                ('rm $T/pve/.version', 'UNREADABLE'),                                       # pmxcfs down: no config is not «absent»
                (conf + "; printf '#!/bin/sh\\nexit 255\\n' > $T/bin/qm", 'UNREADABLE'),
                ('src_ssh() { return 255; }', 'UNREADABLE'),
                ('src_ssh() { echo "banner"; return 0; }', 'UNREADABLE')):
            with self.subTest(setup=setup):
                self.assertEqual(self.probe(setup), want)


class VerdictTests(Shell):
    def verdict(self, src, dst, cancelled, online='--online'):
        return self.sh(f'''ONLINE_FLAG={online}; _vm_probe() {{ if [[ $1 == src_ssh ]]; then echo "{src}"; else echo "{dst}"; fi; }}
_migration_verdict {cancelled}''').stdout.split()[0]

    def test_table(self):
        run, stop, lock = 'PRESENT running -', 'PRESENT stopped -', 'PRESENT stopped migrate'
        for src, dst, plain, cancelled in (
                ('ABSENT', run, 'moved', 'moved'),
                ('ABSENT', stop, 'moved', 'uncertain'),                # offline move; after cancelling it has to be seen running
                ('ABSENT', 'PRESENT inmigrate migrate', 'moved', 'uncertain'),
                ('ABSENT', lock, 'uncertain', 'uncertain'),
                ('UNREADABLE', lock, 'uncertain', 'uncertain'),
                ('UNREADABLE', run, 'uncertain', 'uncertain'),
                ('ORPHAN', run, 'uncertain', 'uncertain'),
                ('ABSENT', 'UNREADABLE', 'uncertain', 'uncertain'),
                ('ABSENT', 'ABSENT', 'uncertain', 'uncertain'),
                (run, 'ABSENT', 'kept', 'kept'),
                (run, lock, 'kept', 'kept'),
                (run, 'UNREADABLE', 'uncertain', 'uncertain'),          # both nodes have to agree
                (run, 'ORPHAN', 'uncertain', 'uncertain'),
                (run, stop, 'kept', 'kept'),
                (stop, 'UNREADABLE', 'uncertain', 'uncertain'),
                (stop, stop, 'uncertain', 'uncertain'),
                (run, run, 'uncertain', 'uncertain'),
                (stop, run, 'uncertain', 'uncertain'),
                (stop, 'ABSENT', 'kept', 'uncertain'),
                ('PRESENT running migrate', lock, 'uncertain', 'uncertain')):
            with self.subTest(src=src, dst=dst):
                self.assertEqual((self.verdict(src, dst, 0), self.verdict(src, dst, 1)), (plain, cancelled))

    def test_offline_move_that_failed_stays_on_source(self):
        self.assertEqual(self.verdict('PRESENT stopped -', 'PRESENT stopped migrate', 0, '""'), 'kept')
        self.assertEqual(self.verdict('PRESENT stopped -', 'UNREADABLE', 0, '""'), 'uncertain')

    def test_a_step_in_between_is_given_time(self):
        r = self.sh('''_vm_probe() { if [[ $1 == dst_ssh ]]; then echo "PRESENT stopped migrate"; return; fi
echo x >> $T/n; if (( $(wc -l < $T/n) < 4 )); then echo "PRESENT running migrate"; else echo "PRESENT running -"; fi; }
_migration_verdict 1''')
        self.assertTrue(r.stdout.startswith('kept '), r.stdout)


class AfterMigrateTests(Shell):
    """The real block that runs after remote_migrate, with the real EXIT trap."""

    def after(self, src, dst, *, cancelled, pvesh_rc=0, log=SPEED % 2362):
        return self.sh(f'''trap _rollback EXIT
_vm_probe() {{ if [[ $1 == src_ssh ]]; then echo "{src}"; else echo "{dst}"; fi; }}
src_ssh() {{ case "$1" in *remote_migrate*) echo "{log}"; return {pvesh_rc};; *) echo "SRC $1" >> $T/did;; esac; }}
dst_ssh() {{ echo "DST $1" >> $T/did; }}
TOKEN_NAME=a TOKEN_SECRET=b TARGET_HOST=c FINGERPRINT=d TARGET_STORAGE=e
echo "{'cancel x' if cancelled else 'ram'}" > $T/state; _DT_STATE=$T/state; command sleep 30 & _DT_PID=$!
{AFTER}
echo "DONE=$MIGRATION_DONE CUT=$CUT_PROBLEM"; trap - EXIT''')

    def test_cancelled_with_source_unreachable_touches_nothing(self):
        # Codex, 2026-12-14: pvesh 0, leftover on dest, ssh to source 255 → used to commit to dest.
        for rc in (0, 255):
            with self.subTest(rc=rc):
                r = self.after('UNREADABLE', 'PRESENT stopped migrate', cancelled=True, pvesh_rc=rc)
                self.assertEqual(r.returncode, 88, r.stdout + r.stderr)
                self.assertNotIn('DONE', r.stdout)
                self.assertEqual(self.did.split(), ['TOKEN'])
                self.assertIn('NO reintentar ni arrancar nada', r.stderr)

    def test_cancelled_and_kept_rolls_back_as_always(self):
        r = self.after('PRESENT running -', 'PRESENT stopped migrate', cancelled=True)
        self.assertEqual(r.returncode, 1)
        self.assertIn('was kept on source', r.stdout)
        self.assertIn('--hookscript', self.did)
        self.assertIn('NAT sync 857', self.did)
        self.assertNotIn('DST', self.did)

    def test_pvesh_failure_on_source_still_dies(self):
        r = self.after('PRESENT running -', 'ABSENT', cancelled=False, pvesh_rc=255)
        self.assertEqual(r.returncode, 1)
        self.assertIn('pvesh remote_migrate failed', r.stdout)

    def test_moved(self):
        for rc in (0, 255):
            r = self.after('ABSENT', 'PRESENT running -', cancelled=False, pvesh_rc=rc)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertIn('DONE=1 CUT=\n', r.stdout)
            self.assertEqual('devolvió 255' in r.stdout, rc == 255)

    def test_long_or_unmeasured_cut_is_carried_to_the_end(self):
        for log, want in ((SPEED % 64000, '64000 ms'), ('migration finished', 'no dice cuánto')):
            r = self.after('ABSENT', 'PRESENT running -', cancelled=False, log=log)
            self.assertEqual(r.returncode, 0)
            self.assertRegex(r.stdout, 'DONE=1 CUT=.*' + want)


class BeforeMigrateTests(Shell):
    def before(self, src, dst):
        return self.sh(f'''trap _rollback EXIT
_vm_probe() {{ if [[ $1 == src_ssh ]]; then echo "{src}"; else echo "{dst}"; fi; }}
{BEFORE}
echo "on_src=$_vm_on_src on_dst=$_vm_on_dst"; trap - EXIT''')

    def test_retry(self):
        for src, dst, rc, out in (
                ('PRESENT running -', 'ABSENT', 0, 'on_src=1 on_dst=0'),
                ('ABSENT', 'PRESENT running -', 0, 'on_src=0 on_dst=1'),
                ('ABSENT', 'PRESENT stopped -', 0, 'on_src=0 on_dst=1'),
                ('UNREADABLE', 'PRESENT stopped migrate', 88, ''),
                ('UNREADABLE', 'PRESENT running -', 88, ''),
                ('PRESENT running -', 'UNREADABLE', 88, ''),
                ('ORPHAN', 'PRESENT stopped -', 88, ''),
                ('ABSENT', 'PRESENT stopped migrate', 88, ''),
                ('PRESENT running -', 'PRESENT stopped migrate', 88, ''),
                ('ABSENT', 'ABSENT', 1, 'not found')):
            with self.subTest(src=src, dst=dst):
                r = self.before(src, dst)
                self.assertEqual(r.returncode, rc, r.stdout + r.stderr)
                self.assertIn(out, r.stdout)
                if rc == 88:
                    self.assertEqual(self.did.split(), ['TOKEN'])


class CutTests(Shell):
    def test_cut_problem(self):
        for line, want in ((SPEED % 2362, ''), (SPEED % 30000, ''), (SPEED % 30001, '30001 ms'), ('', 'no dice cuánto'),
                           ('auto-increased downtime to continue migration: 64000 ms', 'no dice cuánto')):
            r = self.sh(f'echo "{line}" > $T/l; _cut_problem $T/l')
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn(want, r.stdout) if want else self.assertEqual(r.stdout, '')

    def test_87_needs_a_confirmed_reconciliation(self):
        run = '_vm_probe() { echo "PRESENT running -"; }; '
        self.assertEqual(self.sh(f'CUT_PROBLEM=x; {run}\n{END}').returncode, 87)
        # Codex, 2026-12-14: QEMU died after the Firestore write; the earlier reading still said «running»
        for broken in (run + 'NAT_OK=0', run + 'FS_OK=0', '_vm_probe() { echo "PRESENT stopped -"; }', '_vm_probe() { echo UNREADABLE; }'):
            r = self.sh(f'CUT_PROBLEM="el corte duró 64000 ms"; DST_STATUS=running; {broken}\n{END}')
            self.assertEqual(r.returncode, 88, broken)
            self.assertIn('64000 ms', r.stderr)
            self.assertIn('NO está confirmada', r.stderr)
            self.assertNotIn('al día. NO reintentar ni devolverla', r.stderr)
        self.assertRegex(TEXT, r'if _firestore_update_servers "\$\{fs_args\[@\]\}"; then\n +_ok "Firestore updated."\n +FS_OK=1\n')

    def test_88_says_whether_the_early_cutover_had_started(self):
        for touch, want in ((':', 'no'), (': > $T/fs.go', 'si'), ('echo "rarp 12:00" > $T/commit.done', 'si')):
            r = self.sh(f'_log_to_file() {{ echo "LOG $*"; }}; {touch}; _uncertain x')
            self.assertEqual(r.returncode, 88)
            self.assertIn(f'vm=857 corte_iniciado={want}', r.stdout)
            self.assertIn(f'MIGRATION_UNCERTAIN vm=857 corte_iniciado={want}', r.stderr)
            self.assertEqual('YA apuntan' in r.stderr, want == 'si')

    def test_88_after_the_final_nat_says_started_without_early_cutover(self):
        r = self.sh('CUT_DIR=""; ROUTES_TOUCHED=1; _uncertain x')
        self.assertIn('corte_iniciado=si', r.stderr)
        self.assertLess(TEXT.index('\nROUTES_TOUCHED=1\n'), TEXT.index('"$SYNC_BASE_NAT" sync "$VMID" "$EXPECTED_VM_IPV6" "node=${DST_NODE}" >/dev/null 2>&1 || _nat_rc'))

    def test_exit_code_and_position(self):
        self.assertEqual(self.sh(f'{END}\necho ok').stdout, 'ok\n')
        # after Firestore, NAT and the reboot check; before the clean-success line
        self.assertLess(TEXT.index('exit "$EXIT_GUEST_REBOOTED"'), TEXT.index('exit "$EXIT_CUT_OVER"'))

    def test_batch_does_not_count_it_as_success(self):
        block = 'EXCLUDE_FILE=/dev/null\n' + between('    if (( jrc == 0 )); then\n      ok_count', '      {\n        echo\n', BATCH) + '\n    fi'
        for rc, note in ((0, None), (1, ''), (86, 'guest-rebooted-vm-on-dest'), (87, 'cut-over-ceiling-vm-on-dest'), (88, 'uncertain-do-not-touch')):
            r = subprocess.run(['bash', '-c', f'set -eu\nlog() {{ echo "$*"; }}\nok_count=0 fail_count=0 jrc={rc} jvmid=1 jsrc=a jdst=b jlog=c\n{block}\necho "$ok_count $fail_count"'],
                               capture_output=True, text=True)
            self.assertTrue(r.stdout.endswith('1 0\n' if rc == 0 else '0 1\n'), r.stdout + r.stderr)
            if note:
                self.assertIn('note=' + note, r.stdout)


class AlreadyThereTests(Shell):
    """state.json says «already on dest»: the real branch, with a fake Firestore."""
    FAKE = '''import os,sys
class _D:
    def __init__(s,n): s.n=n
    def to_dict(s): return {"nodeId": s.n}
class _Q:
    def collection(s,*a): return s
    def where(s,**k): return s
    def stream(s): return [_D(x) for x in os.environ["FSNODE"].split()]
def client(): return _Q()
def FieldFilter(*a): return a
'''

    def branch(self, dst, src='ABSENT', fs='0000001-A', fsfail=False, node=2, write=':'):
        block = between('if (( SRC_EQ_DST == 1 )); then', '\n# Corte medido por Proxmox')
        return self.sh(f'''mkdir -p $T/py/firebase_admin; export PYTHONPATH=$T/py FSNODE="{fs}"
cat > $T/py/firebase_admin/__init__.py <<'P'
def initialize_app(*a): {'raise SystemExit(1)' if fsfail else 'pass'}
P
echo 'def Certificate(*a): pass' > $T/py/firebase_admin/credentials.py
cat > $T/py/firebase_admin/firestore.py <<'P'
{self.FAKE}P
echo '{{"0000001-A":"2a01:4f9:1:1::2","0000002-B":"2a01:4f9:2:2::2"}}' > $T/nodes.json
SRC_EQ_DST=1 NEW_NODE_NUM={node} PVE_NODES_FILE=$T/nodes.json BALLOON_PENDING_DIR=$T/bp
unset SRC_IPV6 DST_IPV6 CUT_DIR SRC_NODE DST_NODE
_vm_probe() {{ if [[ $1 == src_ssh ]]; then echo "PROBE $SRC_IPV6" >> $T/did; echo "{src}"; else echo "PROBE $DST_IPV6" >> $T/did; echo "{dst}"; fi; }}
_firestore_update_servers() {{ echo "FS $*" >> $T/did; {write}; }}
{block}''')

    def test_writes_node_only_with_live_proof(self):
        run = 'PRESENT running -'
        for dst, src, fs, rc, writes in (
                (run, 'ABSENT', '0000001-A', 0, True),
                (run, 'never', '0000002-B', 0, True),                        # Firestore already right: no other node to look at
                ('PRESENT stopped -', 'ABSENT', '0000001-A', 0, True),
                ('UNREADABLE', 'UNREADABLE', '0000001-A', 88, False),       # Codex, 2026-12-14: both ssh dead → used to write and exit 0
                ('UNREADABLE', 'never', '0000002-B', 88, False),
                ('ABSENT', run, '0000001-A', 88, False),                     # stale state.json
                (run, 'UNREADABLE', '0000001-A', 88, False),
                (run, run, '0000001-A', 88, False),
                ('PRESENT stopped migrate', 'ABSENT', '0000001-A', 88, False),
                (run, 'ABSENT', '0000099-X', 0, True)):
            with self.subTest(dst=dst, src=src, fs=fs):
                r = self.branch(dst, src, fs)
                self.assertEqual(r.returncode, rc, r.stdout + r.stderr)
                self.assertEqual('FS --vmid 857 --node-id 0000002-B' in self.did, writes)
                self.assertEqual('2a01:4f9:2:2::2' in self.did, True)

    def test_never_0_without_knowing_which_node_to_check(self):
        for kw in ({'fsfail': True}, {'fs': ''}, {'fs': '0000001-A 0000002-B'}, {'fs': '-'}):        # '-' = document without nodeId
            r = self.branch('PRESENT running -', **kw)
            self.assertEqual(r.returncode, 88, r.stderr)
            self.assertEqual(self.did, '')
            self.assertIn('no se sabe qué otro nodo comprobar', r.stderr)
        r = self.branch('PRESENT running -', node=7)
        self.assertEqual((r.returncode, self.did), (88, ''), r.stderr)
        r = self.branch('PRESENT running -', write='return 1')
        self.assertEqual(r.returncode, 88)
        self.assertIn('no se ha podido escribir', r.stderr)



class BatchTests(unittest.TestCase):
    """The real batch with a fake migrator."""

    def batch(self, pairs, rc, cut='no', exclude=None):
        with tempfile.TemporaryDirectory() as t:
            T = Path(t)
            (T / 'nodes.json').write_text('{"0000001-A":"2a01:4f9:1:1::2","0000002-B":"2a01:4f9:2:2::2","0000003-C":"2a01:4f9:3:3::2"}')
            (T / 'state.json').write_text('{}')
            (T / 'mig').write_text(f'#!/bin/bash\necho "$1 $2 excl=$(tr "\\n" "," < {t}/excl 2>/dev/null)" >> {t}/runs\n'
                                   f'if [ "$1" = 857 ]; then echo "❌ MIGRATION_UNCERTAIN vm=857 corte_iniciado={cut}: x" >&2; exit {rc}; fi\n')
            (T / 'mig').chmod(0o755)
            (T / 'pairs').write_text(pairs)
            code = re.sub(r'(?ms)^_resolve_pair\(\) \{.*?^\}', '_resolve_pair() { echo "0000001-A 000000$2-X"; }', BATCH)
            (T / 'batch.sh').write_text(code)
            env = {'PATH': '/usr/bin:/bin', 'HOME': t, 'MIGRATE_SCRIPT': f'{t}/mig', 'PVE_NODES_FILE': f'{t}/nodes.json', 'STATE_FILE': f'{t}/state.json',
                   'SKIP_NODE_APT_UPGRADE': '1', 'EXCLUDE_FILE': exclude or f'{t}/excl'}
            r = subprocess.run(['bash', f'{t}/batch.sh', '-f', f'{t}/pairs', '-c', '1', '-m', '1', '-l', f'{t}/log'],
                               capture_output=True, text=True, env=env, timeout=60)
            read = lambda n: (T / n).read_text() if (T / n).exists() else ''
            return r, read('runs'), read('excl')

    def test_repeated_vmid_is_rejected_before_anything_starts(self):
        for rc in (87, 88, 0):
            r, runs, _ = self.batch('5 2\n857 2\n857 3\n', rc)
            self.assertEqual((r.returncode, runs), (2, ''), r.stdout + r.stderr)
            self.assertIn('repetido en la entrada: 857', r.stdout)

    def test_87_and_88_are_excluded_before_the_next_vm(self):
        for rc in (87, 88):
            r, runs, excl = self.batch('857 2\n5 2\n', rc)
            self.assertEqual(excl, '857\n', r.stdout + r.stderr)
            self.assertEqual(runs, '857 2 excl=\n5 2 excl=857,\n')
            self.assertEqual(r.returncode, 1)

    def test_other_results_are_not_excluded_here(self):
        for rc in (0, 1, 86):
            self.assertEqual(self.batch('857 2\n5 2\n', rc)[2], '')

    def test_note_says_if_the_cutover_had_started(self):
        for cut, note in (('no', 'note=uncertain-do-not-touch\n'), ('si', 'note=uncertain-do-not-touch-cut-started\n')):
            self.assertIn(note, self.batch('857 2\n', 88, cut)[0].stdout)

    def test_unwritable_exclusion_is_loud(self):
        self.assertIn('ALERTA: no se pudo apuntar vmid=857', self.batch('857 2\n', 88, exclude='/no/existe')[0].stdout)

    def test_the_defrag_shares_its_skip_list(self):
        d = (ROOT / 'run_remotes/neuravps-defrag.py').read_text()
        self.assertIn('"EXCLUDE_FILE": SKIP_FILE', d)
        self.assertIn(re.search(r'SKIP_FILE = "([^"]+)"', d)[1], BATCH)


class KillJobTests(Shell):
    def test_reaches_a_grandchild_inside_a_pipeline(self):
        r = self.sh('''unset -f sleep; exec 9>$T/lock; flock -n 9
job() { echo x | { cat >/dev/null; T=$T bash -c 'sleep 61 & echo $! > $T/nieto; wait; :' | cat; }; :; }
job >/dev/null 2>&1 & p=$!
sleep 0.5; _kill_job $p; exec 9>&-; sleep 0.2
flock -n $T/lock echo libre; kill -0 "$(cat $T/nieto)" 2>/dev/null || echo nadie''')
        self.assertEqual(r.stdout.split(), ['libre', 'nadie'], r.stderr)

    def test_background_jobs_do_not_inherit_the_lock(self):
        for job in ('_downtime_guard', '_cutover_loop'):
            self.assertRegex(TEXT, rf'(?m)^ +{job} 9>&- &$')
        self.assertEqual(len(re.findall(r'2>&1 9>&- &$', TEXT, re.M)), 2)


if __name__ == '__main__':
    unittest.main()
