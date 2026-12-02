"""Egress probe: outbound-IP verdicts for the per-VM IPv4 pools (pure parts)."""
import importlib.util
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("egresscheck_probe", ROOT / "run_remotes/neuravps-egresscheck.py")
ec = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ec)

PAR = {"hel": "198.51.100.5", "fsn": "203.0.113.69"}


class IpDeSalida(unittest.TestCase):
    def test_the_guest_script_reports_the_address(self):
        self.assertIn("cdn-cgi/trace", ec._PS)
        self.assertIn("' ip4='+$ip4", ec._PS)

    def test_parse_seen_address(self):
        salida = "v4g=200/32768/0.1/0 v4p=200/1024/0.05/0 v6g=200/32768/0.1/0 v6p=200/1024/0.1/0 dns=1.1.1.1 cpu=3 ip4=198.51.100.5"
        self.assertEqual(ec.ip_vista(salida), "198.51.100.5")
        for bad in ("ip4=NA", "ip4=999.1.1.1", "ip4=", "", None, "ip4=1.2.3"):
            self.assertIsNone(ec.ip_vista(bad))
        # the extra field must not disturb the existing verdicts
        ok, det = ec.analiza(salida)
        self.assertTrue(ok, det)

    def test_pools_gate(self):
        self.assertIsNone(ec.pools_activos(None))
        self.assertIsNone(ec.pools_activos({"enabled": False}))
        self.assertIsNone(ec.pools_activos({"enabled": True, "canaryVmids": ["x"]}))
        p = ec.pools_activos({"enabled": True, "canaryVmids": [201],
                              "pools": {"hel": {"activeServerIp": "95.216.102.179"}, "fsn": {}}})
        self.assertEqual((p["fleet"], p["canary"], p["concedidos"]), (False, {201}, False))

    def test_verdicts(self):
        pools = {"fleet": True, "canary": set(), "concedidos": True}
        self.assertEqual(ec.veredicto_ip("198.51.100.5", PAR, "helsinki", pools), "propia")
        self.assertEqual(ec.veredicto_ip("203.0.113.69", PAR, "helsinki", pools), "del_par")
        self.assertEqual(ec.veredicto_ip("203.0.113.69", PAR, "falkenstein", pools), "propia")
        self.assertEqual(ec.veredicto_ip("95.216.102.179", PAR, "helsinki", pools), "general")
        self.assertEqual(ec.veredicto_ip("8.8.8.8", PAR, "helsinki", pools), "ajena")
        self.assertEqual(ec.veredicto_ip(None, PAR, "helsinki", pools), "sin_dato")


    def test_dedicated_gate(self):
        self.assertIsNone(ec.dedicada_activa(None))
        self.assertIsNone(ec.dedicada_activa({"enabled": False}))
        d = ec.dedicada_activa({"enabled": True, "canaryVmids": [7],
                                "pools": {"hel": {"activeServerIp": "95.216.102.179"},
                                          "fsn": {"activeServerIp": "116.202.118.221"}}})
        self.assertEqual((d["fleet"], d["canary"], d["concedidos"]), (False, {7}, True))

    def test_dedicated_verdicts_never_call_the_own_ip_foreign(self):
        ded = {"hel": "198.18.0.5", "fsn": "198.18.0.133"}
        v = ec.veredicto_ip_ded
        self.assertEqual(v("198.18.0.5", ded, PAR, "helsinki"), "propia")
        self.assertEqual(v("198.18.0.133", ded, PAR, "falkenstein"), "propia")
        self.assertEqual(v("198.18.0.133", ded, PAR, "helsinki"), "del_par")
        self.assertEqual(v("198.51.100.5", ded, PAR, "helsinki"), "compartida")
        self.assertEqual(v("203.0.113.69", ded, PAR, "helsinki"), "compartida")
        self.assertEqual(v("95.216.102.179", ded, PAR, "helsinki"), "general")
        self.assertEqual(v("8.8.8.8", ded, PAR, "helsinki"), "ajena")
        self.assertEqual(v(None, ded, PAR, "helsinki"), "sin_dato")
        self.assertEqual(v("198.51.100.5", ded, {}, "helsinki"), "ajena")
        # the old verdict (pools only) WOULD have called the dedicated IP foreign
        pools = {"fleet": True, "canary": set(), "concedidos": True}
        self.assertEqual(ec.veredicto_ip("198.18.0.5", PAR, "helsinki", pools), "ajena")

    def test_dedicated_alerts(self):
        on = {"concedidos": True}
        off = {"concedidos": False}
        pools_on = {"concedidos": True}
        self.assertFalse(ec.alerta_ded("propia", on, None))
        self.assertFalse(ec.alerta_ded("del_par", on, None))
        self.assertTrue(ec.alerta_ded("compartida", on, None))
        self.assertFalse(ec.alerta_ded("compartida", off, None))   # block revoked: fallback is legit
        self.assertTrue(ec.alerta_ded("general", off, pools_on))
        self.assertFalse(ec.alerta_ded("general", off, None))
        self.assertTrue(ec.alerta_ded("ajena", off, None))
        self.assertFalse(ec.alerta_ded("sin_dato", on, pools_on))


if __name__ == "__main__":
    unittest.main()
