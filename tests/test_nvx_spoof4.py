import contextlib
import importlib.util
import io
import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SNIP = ROOT / 'base/snippets'


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


mod = load('nvx_spoof4', SNIP / 'nvx-spoof4.py')
dep = load('despliega_spoof4', ROOT / 'scripts/despliega-spoof4.py')

FILES = [('nvx-spoof4.py', '/usr/local/sbin/nvx-spoof4.py'),
         ('nvx-spoof4.service', '/etc/systemd/system/nvx-spoof4.service'),
         ('nvx-spoof4.timer', '/etc/systemd/system/nvx-spoof4.timer')]


def heredoc(text, path):
    start = text.index(f"cat > /mnt{path} <<'NVXEOF'\n")
    start = text.index('\n', start) + 1
    return text[start:text.index('NVXEOF\n', start)]


class InstallCopyTests(unittest.TestCase):
    def test_install_sh_embeds_current_snippets(self):
        text = (ROOT / 'install.sh').read_text()
        for name, path in FILES:
            self.assertEqual(heredoc(text, path), (SNIP / name).read_text(), name)
        self.assertIn('systemctl enable nvx-spoof4.service nvx-spoof4.timer', text)

    def test_unit_shape_mirrors_node64(self):
        svc = (SNIP / 'nvx-spoof4.service').read_text()
        self.assertIn('ExecStart=/usr/bin/python3 /usr/local/sbin/nvx-spoof4.py --ensure', svc)
        self.assertIn('PartOf=nftables.service', svc)
        self.assertNotRegex(svc, r'(?m)^(Requires|Wants)=')
        self.assertIn('OnUnitActiveSec=5min', (SNIP / 'nvx-spoof4.timer').read_text())

    def test_adoptar_extracts_them(self):
        script = (ROOT / 'scripts/adoptar-nodo-externo.sh').read_text()
        for _, path in FILES:
            self.assertEqual(script.count(path), 2, path)  # put_heredoc + lista de check
        self.assertIn('systemctl enable nvx-spoof4.service nvx-spoof4.timer', script)
        # the same extractor adoptar embeds, run on the real install.sh
        m = re.search(r"python3 - \"\$1\" \"\$2\" <<'PY'\n(.*?)\nPY\n", script, re.S)
        for name, path in FILES:
            r = subprocess.run(['python3', '-c', m.group(1), str(ROOT / 'install.sh'), path],
                               capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(r.stdout.rstrip('\n'), (SNIP / name).read_text().rstrip('\n'), name)


class RenderTests(unittest.TestCase):
    def test_drop_only_in_drop_mode(self):
        def body(t):
            return re.sub(r'comment "[^"]*"', '', t)
        self.assertNotRegex(body(mod.render('x', 'count')), r'\bdrop\b')
        self.assertNotRegex(body(mod.render('x')), r'\bdrop\b')
        drop = mod.render('x', 'drop')
        self.assertEqual(len(re.findall(r'counter drop comment', drop)), 2)
        self.assertIn('modo=drop', drop)
        self.assertIn('modo=count', mod.render('x', 'count'))
        self.assertEqual(mod.current_mode(drop), 'drop')
        self.assertEqual(mod.current_mode(mod.render('x', 'count')), 'count')
        with self.assertRaises(ValueError):
            mod.render('x', 'nope')

    def test_total_rule_first(self):
        for mode in ('count', 'drop'):
            t = mod.render('x', mode)
            self.assertLess(t.index('nv-spoof4-total'), t.index('comment "nv-spoof4"'))
            self.assertLess(t.index('nv-spoof4-total'), t.index('nv-spoof4-arp'))
            self.assertEqual(mod.rules(mode)[0].count('drop'), 0)


class EnsureTests(unittest.TestCase):
    """--ensure decision logic with nft stubbed."""

    def run_ensure(self, mode, exists, live_mode=None):
        calls = []

        def fake_sh(*args, stdin=None):
            calls.append((args, stdin))
            out = mod.render('x', live_mode) if args[:3] == ('nft', 'list', 'table') else ''
            return subprocess.CompletedProcess(args, 0, out, '')
        env = {'NVX_SPOOF4_LOCK': os.path.join(tempfile.mkdtemp(), 'lock')}
        with mock.patch.object(mod, 'sh', fake_sh), \
                mock.patch.object(mod, 'table_exists', lambda: exists), \
                mock.patch.dict(os.environ, env), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            rc = mod.ensure(mode)
        return rc, calls

    def loads(self, calls):
        return [c for c in calls if c[0][:2] == ('nft', '-f') and c[1]]

    def test_absent_loads_whole_table_in_mode(self):
        for mode in ('drop', 'count'):
            rc, calls = self.run_ensure(mode, False)
            self.assertEqual(rc, 0)
            (load_call,) = self.loads(calls)
            self.assertTrue(load_call[1].startswith('table bridge nvxspoof4'))
            self.assertEqual(mod.current_mode(load_call[1]), mode)
            self.assertIn(('nft', '-c'), [c[0][:2] for c in calls])  # validated first

    def test_same_mode_is_noop(self):
        for mode in ('drop', 'count'):
            rc, calls = self.run_ensure(mode, True, mode)
            self.assertEqual(rc, 0)
            self.assertEqual(self.loads(calls), [])
            self.assertEqual([c for c in calls if c[0][:2] in (('nft', '-c'), ('nft', 'delete'), ('nft', 'flush'))], [])

    def test_other_mode_switches_rules_only(self):
        state = {'mode': 'count'}

        def fake_sh(*args, stdin=None):
            if args[:3] == ('nft', 'list', 'table'):
                return subprocess.CompletedProcess(args, 0, mod.render('x', state['mode']), '')
            if args[:2] == ('nft', '-f'):
                state['mode'] = 'drop'
                self.assertTrue(stdin.startswith('flush chain bridge nvxspoof4 pre'))
                self.assertNotIn('set own4', stdin)
            calls.append(args)
            return subprocess.CompletedProcess(args, 0, '', '')
        calls = []
        env = {'NVX_SPOOF4_LOCK': os.path.join(tempfile.mkdtemp(), 'lock')}
        with mock.patch.object(mod, 'sh', fake_sh), mock.patch.object(mod, 'table_exists', lambda: True), \
                mock.patch.dict(os.environ, env), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(mod.ensure('drop'), 0)
        self.assertIn(('nft', '-f', '-'), calls)
        self.assertEqual(state['mode'], 'drop')

    def test_incomplete_chain_is_rebuilt_in_mode(self):
        """A table present but missing rules (a `flush chain`) is repaired, even
        in the same mode, rules only (the sets stay)."""
        for mode in ('count', 'drop'):
            state = {'full': False}

            def fake_sh(*args, stdin=None):
                if args[:3] == ('nft', 'list', 'table'):
                    full = mod.render('x', mode)
                    if not state['full']:
                        full = '\n'.join(l for l in full.splitlines() if 'comment "nv-spoof4' not in l)
                    return subprocess.CompletedProcess(args, 0, full, '')
                if args[:2] == ('nft', '-f'):
                    self.assertTrue(stdin.startswith('flush chain bridge nvxspoof4 pre'))
                    self.assertNotIn('set own4', stdin)
                    state['full'] = True
                return subprocess.CompletedProcess(args, 0, '', '')
            env = {'NVX_SPOOF4_LOCK': os.path.join(tempfile.mkdtemp(), 'lock')}
            with mock.patch.object(mod, 'sh', fake_sh), mock.patch.object(mod, 'table_exists', lambda: True), \
                    mock.patch.dict(os.environ, env), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(mod.ensure(mode), 0)
            self.assertTrue(state['full'], mode)

    def test_bad_mode_errors_without_touching(self):
        for bad in ('', 'DROP', 'x', 'both'):
            rc, calls = self.run_ensure(bad, True, 'count')
            self.assertEqual(rc, 2)
            self.assertEqual(calls, [])

    def test_main_reads_mode_env_default_drop(self):
        seen = []
        for env, want in (({}, 'drop'), ({'MODE': 'count'}, 'count')):
            with mock.patch.object(mod, 'ensure', lambda m: seen.append(m) or 0), \
                    mock.patch.object(mod.sys, 'argv', ['x', '--ensure']), \
                    mock.patch.dict(os.environ, env):
                os.environ.pop('MODE', None) if not env else None
                with self.assertRaises(SystemExit) as cm:
                    mod.main()
                self.assertEqual(cm.exception.code, 0)
            self.assertEqual(seen[-1], want)

    def test_mirar_one_line(self):
        live = mod.render('x', 'drop').replace(
            'counter drop comment "nv-spoof4"', 'counter packets 7 bytes 9 drop comment "nv-spoof4"').replace(
            'counter comment "nv-spoof4-total"', 'counter packets 50 bytes 9 comment "nv-spoof4-total"')

        def fake_sh(*args, stdin=None):
            if args[:3] == ('nft', 'list', 'table'):
                out = live
            elif args[:3] == ('nft', 'list', 'set'):
                out = ('elements = { "tap1i0" . 10.64.0.9 counter packets 1 bytes 2 expires 1h, '
                       '"tap2i0" . 10.64.0.8 counter packets 1 bytes 2 expires 1h }') if args[-1] == 'hit4' else ''
            else:
                out = 'enabled\n'
            return subprocess.CompletedProcess(args, 0, out, '')
        with mock.patch.object(mod, 'sh', fake_sh), mock.patch.object(mod, 'table_exists', lambda: True):
            line = mod.mirar()
        self.assertNotIn('\n', line)
        d = dict(t.split('=') for t in line.split())
        self.assertEqual((d['TABLA'], d['MODO'], d['SPOOF'], d['ARP'], d['TOTAL']), ('si', 'drop', '7', '?', '50'))
        self.assertEqual((d['PARES4'], d['PARESARP'], d['SERVICIO'], d['TIMER']), ('2', '0', 'enabled', 'enabled'))
        with mock.patch.object(mod, 'sh', fake_sh), mock.patch.object(mod, 'table_exists', lambda: False):
            d = dict(t.split('=') for t in mod.mirar().split())
        self.assertEqual((d['TABLA'], d['MODO']), ('no', '-'))


class DeployerTests(unittest.TestCase):
    def test_modo_required_except_quitar(self):
        for argv in ([], ['--solo-mirar'], ['--nodos', 'a']):
            with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
                dep.parse_args(argv)
        self.assertEqual(dep.parse_args(['--modo', 'drop']).accion, 'instalar')
        self.assertEqual(dep.parse_args(['--modo', 'count', '--solo-mirar']).accion, 'mirar')
        self.assertEqual(dep.parse_args(['--quitar']).accion, 'quitar')

    def test_invalid_args(self):
        for argv in (['--modo', 'x'], ['--modo', 'drop', '--base', 'b2'], ['--modo', 'drop', '--hilos', '0'],
                     ['--modo', 'drop', '--solo-mirar', '--quitar']):
            with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
                dep.parse_args(argv)
        a = dep.parse_args(['--modo', 'drop', '--nodos', 'a,b', '--hilos', '3', '--base', 'b0'])
        self.assertEqual((a.nodos, a.hilos, a.base), ('a,b', 3, 'b0'))

    def test_install_script_order_and_no_reset(self):
        import base64
        body = base64.b64decode(dep._node_script('instalar', 'drop')).decode()
        order = [body.index(s) for s in ('mode.conf.new', 'systemctl daemon-reload', '/usr/local/sbin/nvx-spoof4.py.new',
                                         'enable nvx-spoof4.service nvx-spoof4.timer',
                                         'start nvx-spoof4.service', '--mirar')]
        self.assertEqual(order, sorted(order))
        self.assertIn('Environment=MODE=drop', body)
        for forbidden in ('--remove', '--apply-count', 'nft delete', 'nft flush'):
            self.assertNotIn(forbidden, body)
        self.assertNotIn('--mirar', base64.b64decode(dep._node_script('mirar', 'drop')).decode().split('NVXFIN')[0])
        q = base64.b64decode(dep._node_script('quitar', None)).decode()
        self.assertLess(q.index('disable --now nvx-spoof4.timer nvx-spoof4.service'), q.index('--remove'))

    def test_verdicts(self):
        good = dict(NVXFIN='1', TABLA='si', MODO='drop', TIMER='enabled', TIMERACT='active',
                    SERVICIO='enabled', ULTIMA='success')
        self.assertTrue(dep.veredicto('instalar', 'drop', good))
        self.assertFalse(dep.veredicto('instalar', 'count', good))
        self.assertFalse(dep.veredicto('instalar', 'drop', dict(good, ULTIMA='exit-code')))
        self.assertFalse(dep.veredicto('instalar', 'drop', dict(good, ABORTADO='dropin')))
        self.assertFalse(dep.veredicto('instalar', 'drop', dict(good, TABLA='no')))
        self.assertFalse(dep.veredicto('mirar', 'drop', dict(good, TIMER='disabled')))
        self.assertTrue(dep.veredicto('mirar', 'drop', good))
        self.assertFalse(dep.veredicto('mirar', 'drop', {'ERROR': 'timeout'}))
        self.assertTrue(dep.veredicto('quitar', None, dict(NVXFIN='1', TABLA='no', TIMER='disabled', SERVICIO='disabled')))
        self.assertFalse(dep.veredicto('quitar', None, dict(NVXFIN='1', TABLA='si', TIMER='disabled', SERVICIO='disabled')))


if __name__ == '__main__':
    unittest.main()
