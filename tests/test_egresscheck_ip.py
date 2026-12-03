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
        self.assertEqual((d["fleet"], d["canary"], d["concedidos"]),
                         (False, {7}, {"hel": True, "fsn": True}))
        self.assertEqual(d["activos"], {"hel": "95.216.102.179", "fsn": "116.202.118.221"})
        one = ec.dedicada_activa({"enabled": True, "pools": {"hel": {"activeServerIp": "95.216.102.179"},
                                                             "fsn": {}}})
        self.assertEqual(one["concedidos"], {"hel": True, "fsn": False})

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
        on = {"concedidos": {"hel": True, "fsn": True}}
        off = {"concedidos": {"hel": False, "fsn": False}}
        hel_only = {"concedidos": {"hel": True, "fsn": False}}
        pools_on = {"concedidos": True}
        H, F = "helsinki", "falkenstein"
        self.assertFalse(ec.alerta_ded("propia", on, None, H))
        self.assertFalse(ec.alerta_ded("del_par", on, None, H))
        self.assertTrue(ec.alerta_ded("compartida", on, None, H))
        self.assertFalse(ec.alerta_ded("compartida", off, None, H))   # block revoked: fallback is legit
        # only one block granted: the granted region is still watched
        self.assertTrue(ec.alerta_ded("compartida", hel_only, None, H))
        self.assertFalse(ec.alerta_ded("compartida", hel_only, None, F))
        self.assertTrue(ec.alerta_ded("general", off, pools_on, H))
        self.assertFalse(ec.alerta_ded("general", off, None, H))
        self.assertTrue(ec.alerta_ded("general", hel_only, None, H))
        self.assertTrue(ec.alerta_ded("ajena", off, None, F))
        self.assertFalse(ec.alerta_ded("sin_dato", on, pools_on, H))

    def test_dedicated_blocks_even_when_disabled(self):
        raw = {"enabled": False, "pools": {"hel": {"cidrs": ["65.21.169.128/25"]},
                                           "fsn": {"cidrs": ["188.40.245.0/25", "bad"]}}}
        b = ec.bloques_dedicados(raw)
        self.assertEqual([str(n) for n in b], ["65.21.169.128/25", "188.40.245.0/25"])
        self.assertTrue(ec.en_bloques("65.21.169.200", b))
        self.assertFalse(ec.en_bloques("65.21.169.100", b))
        self.assertFalse(ec.en_bloques(None, b))
        self.assertEqual(ec.bloques_dedicados(None), [])


B0, B1 = "116.202.118.221", "95.216.102.179"
H, F = "helsinki", "falkenstein"


def cfg(hel=B1, fsn=B0):
    return ec.dedicada_activa({"enabled": True, "fleetWide": True,
                               "pools": {"hel": {"activeServerIp": hel}, "fsn": {"activeServerIp": fsn}}})


class DedicadaRonda2(unittest.TestCase):
    """Codex r2 #10: judge by real routing, ledger-backed, full rotation, close only after re-measuring."""

    def test_expected_from_real_routing(self):
        self.assertEqual(ec.esperado_ded(cfg(), H, B1), "propia")
        self.assertEqual(ec.esperado_ded(cfg(), F, B0), "propia")
        self.assertEqual(ec.esperado_ded(cfg(hel=None), H, B1), None)
        # local block revoked, the other region's block granted to THIS base: cross reserve
        self.assertEqual(ec.esperado_ded(cfg(hel=None, fsn=B1), H, B1), "del_par")
        self.assertEqual(ec.esperado_ded(cfg(), H, None), None)

    def test_cross_reserve_shared_exit_alerts(self):
        """The old booleans accepted `compartida` here: the HEL block revoked and
        the FSN block routed to the measuring base -> the cross reserve must work."""
        c = cfg(hel=None, fsn=B1)
        self.assertFalse(ec.alerta_ded("compartida", c, None, H))          # old rule (no main)
        self.assertTrue(ec.alerta_ded("compartida", c, None, H, B1))
        self.assertTrue(ec.alerta_ded("general", c, None, H, B1))
        self.assertFalse(ec.alerta_ded("del_par", c, None, H, B1))
        self.assertFalse(ec.alerta_ded("propia", c, None, H, B1))
        # nothing routed here: the shared pair is the legitimate exit
        none = cfg(hel=None, fsn=None)
        self.assertFalse(ec.alerta_ded("compartida", none, None, H, B1))
        self.assertTrue(ec.alerta_ded("general", none, {"concedidos": True}, H, B1))
        self.assertTrue(ec.alerta_ded("ajena", none, None, H, B1))
        self.assertTrue(ec.alerta_ded("compartida", cfg(), None, H, B1))

    def test_only_ledger_backed_applied_bindings_are_judged(self):
        key = B1.replace(".", "-")
        m = {"hel": "65.21.169.129", "fsn": "188.40.245.1", "orderId": "o1"}
        slot = {"state": "assigned", "serverId": "s1", "vmid": 645, "orderId": "o1",
                "hel": m["hel"], "fsn": m["fsn"], "bindingId": "b1", "applied": {key: "b1"}}
        e = ec.estado_ded
        self.assertEqual(e(slot, "s1", 645, m, B1, "propia"), "activa")
        self.assertEqual(e(dict(slot, applied={}), "s1", 645, m, B1, "propia"), "activandose")
        self.assertEqual(e(dict(slot, applied={key: "old"}), "s1", 645, m, B1, "propia"), "activandose")
        self.assertEqual(e(dict(slot, applied={}), "s1", 645, m, B1, None), "activa")   # not an owner
        self.assertIsNone(e(dict(slot, state="releasing"), "s1", 645, m, B1, "propia"))
        # the mirror's bindingId (for the panel) is ignored: the ledger decides
        self.assertEqual(e(slot, "s1", 645, dict(m, bindingId="b1"), B1, "propia"), "activa")
        self.assertEqual(e(slot, "s1", 645, dict(m, bindingId="stale"), B1, "propia"), "activa")
        self.assertEqual(e(dict(slot, applied={}), "s1", 645, dict(m, bindingId="b1"), B1, "propia"),
                         "activandose")
        self.assertIsNone(e(slot, "s2", 645, m, B1, "propia"))
        self.assertIsNone(e(slot, "s1", 646, m, B1, "propia"))
        self.assertIsNone(e(slot, "s1", 645, dict(m, orderId="o2"), B1, "propia"))
        self.assertIsNone(e(None, "s1", 645, m, B1, "propia"))

    def test_rotation_covers_every_vm_over_days(self):
        vms = list(range(100, 160))          # 60 stable VMs, 2 per node and pass
        h0 = 491000                          # some epoch hour
        seen = set()
        for h in range(h0, h0 + 30):
            seen.update(ec.elige_vms(vms, 2, h))
        self.assertEqual(seen, set(vms))     # full coverage in 30 h
        day1 = {v for h in range(h0, h0 + 24) for v in ec.elige_vms(vms, 2, h)}
        day2 = {v for h in range(h0 + 24, h0 + 48) for v in ec.elige_vms(vms, 2, h)}
        self.assertEqual(day1 | day2, set(vms))
        self.assertNotEqual(day1, day2)
        self.assertEqual(ec.elige_vms([5], 2, h0), [5])
        self.assertEqual(ec.elige_vms([], 2, h0), [])

    def test_incident_closes_only_after_the_affected_vms_measure_correct(self):
        p = ec.pendientes_de_cierre
        self.assertEqual(p({645}, {645, 646}, {646}), {645})        # B fine is not A fine
        self.assertEqual(p({645}, {645, 646}, {645, 646}), set())
        self.assertEqual(p({645}, {646}, {646}), set())             # A no longer running here
        self.assertEqual(p(set(), {646}, set()), set())

    def test_main_ipv4_local_reads_the_base_defaults(self):
        import os
        import tempfile
        with tempfile.NamedTemporaryFile("w", delete=False) as fh:
            fh.write('FOO=1\nMAIN_IPV4="95.216.102.179"\n')
        old = dict(os.environ)
        try:
            os.environ.pop("MAIN_IPV4", None)
            os.environ["BASE_NAT_DEFAULTS"] = fh.name
            self.assertEqual(ec.main_ipv4_local(), B1)
            os.environ["MAIN_IPV4"] = "bad"
            self.assertIsNone(ec.main_ipv4_local())
        finally:
            os.environ.clear()
            os.environ.update(old)
            os.unlink(fh.name)

    def test_main_skips_deleting_docs_and_handover_targets(self):
        src = (ROOT / "run_remotes/neuravps-egresscheck.py").read_text()
        self.assertIn('"deletionStatus"]).stream()', src)
        self.assertIn("not d.get(\"deletionStatus\")", src)
        self.assertIn('collection("egressDedicatedSlots")', src)
        self.assertIn("decide_incidencia_ip(d, bool(ip_fuera), bool(ip_medidas),", src)
        self.assertIn("elige_vms(vms, por_nodo, hora)", src)

    def test_activation_has_an_age_limit(self):
        """Codex r2 #10 resto: «activandose» no silencia una averia para siempre."""
        from datetime import datetime, timedelta, timezone
        now = datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc)
        self.assertFalse(ec.activacion_vencida({"boundAt": now - timedelta(minutes=5)}, now, 900))
        self.assertTrue(ec.activacion_vencida({"boundAt": now - timedelta(minutes=16)}, now, 900))
        self.assertTrue(ec.activacion_vencida({}, now, 900))                  # sin fecha: no espera
        self.assertFalse(ec.activacion_vencida({"assignedAt": now}, now, 900))
        src = (ROOT / "run_remotes/neuravps-egresscheck.py").read_text()
        self.assertIn("ip_fuera += vencidas", src)

    def test_open_incident_adds_newly_affected_vms(self):
        viejas = [{"vmid": 201, "vista": "x"}]
        nuevas = [{"vmid": 201, "vista": "y"}, {"vmid": 305, "vista": "z"}, {"vmid": "mal"}]
        out = ec.fusiona_afectadas(viejas, nuevas)
        self.assertEqual([x["vmid"] for x in out], [201, 305])
        self.assertEqual(out[0]["vista"], "x")                                  # la primera medida se queda
        self.assertEqual(len(ec.fusiona_afectadas([], [{"vmid": i} for i in range(300)], 100)), 100)
        src = (ROOT / "run_remotes/neuravps-egresscheck.py").read_text()
        self.assertIn("actualiza_existente(d, payload", src)


class CicloDeVidaIncidenciaIp(unittest.TestCase):
    from datetime import datetime, timedelta, timezone
    NOW = datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc)
    TS = "TS"

    def _upd(self, d, payload):
        return ec.actualiza_existente(d, payload, self.NOW, self.TS, ec.DEDUPE_OPEN_H, ec.DEDUPE_ALERT_H)

    def _resuelto(self, horas_desde_alerta, vms=(201,)):
        t = self.NOW - self.timedelta(hours=horas_desde_alerta)
        return {"createdAt": t, "alertedAt": t, "resolvedAt": t,
                "vmsFuera": [{"vmid": v} for v in vms]}

    def test_resolved_incident_reopens_within_alert_window_and_merges(self):
        d = self._resuelto(2)
        upd = self._upd(d, {"vmsFuera": [{"vmid": 305}, {"vmid": 201}]})
        self.assertIsNotNone(upd)                      # se actualiza: sin doc nuevo, sin correo nuevo
        self.assertIsNone(upd["resolvedAt"])
        self.assertEqual(upd["state"], "open")
        self.assertEqual(upd["reopenCount"], 1)
        self.assertEqual(upd["reopenedAt"], self.TS)
        self.assertEqual(sorted(x["vmid"] for x in upd["vmsFuera"]), [201, 305])
        self.assertNotIn("alertedAt", upd)
        d["reopenCount"] = 4
        self.assertEqual(self._upd(d, {"vmsFuera": []})["reopenCount"], 5)

    def test_resolved_incident_after_alert_window_is_recreated_and_alerted(self):
        self.assertIsNone(self._upd(self._resuelto(25), {"vmsFuera": [{"vmid": 9}]}))

    def test_open_incident_unchanged_behaviour(self):
        t = self.NOW - self.timedelta(hours=1)
        d = {"createdAt": t, "alertedAt": t, "vmsFuera": [{"vmid": 1}]}
        self.assertEqual(self._upd(d, {"vmsFuera": [{"vmid": 1}]}), {"lastSeenAt": self.TS})
        upd = self._upd(d, {"vmsFuera": [{"vmid": 2}]})
        self.assertEqual([x["vmid"] for x in upd["vmsFuera"]], [1, 2])
        self.assertNotIn("resolvedAt", upd)
        self.assertNotIn("afectadasTruncadas", upd)

    def test_truncation_is_recorded_and_sticky(self):
        t = self.NOW - self.timedelta(hours=1)
        d = {"createdAt": t, "alertedAt": t, "vmsFuera": [{"vmid": i} for i in range(100)]}
        upd = self._upd(d, {"vmsFuera": [{"vmid": i} for i in range(90, 160)]})
        self.assertLessEqual(len(upd.get("vmsFuera", [])), ec.AFECTADAS_TOPE)
        self.assertTrue(upd["afectadasTruncadas"])
        self.assertEqual(upd["afectadasObservadas"], 160)
        lista, obs, trunc = ec.junta_afectadas([], [{"vmid": i} for i in range(150)])
        self.assertEqual((len(lista), obs, trunc), (100, 150, True))
        self.assertFalse(ec.junta_afectadas([], [{"vmid": i} for i in range(100)])[2])
        # una vez marcada, un update posterior no la pierde
        d2 = dict(d, afectadasTruncadas=True, afectadasObservadas=160)
        self.assertTrue(self._upd(d2, {"vmsFuera": [{"vmid": 1}]})["afectadasTruncadas"])

    def test_truncated_incident_closes_after_k_consecutive_clean_passes(self):
        """Más de 100 afectadas: NO se sondea la región entera (barrido masivo
        en invitados). Cobertura normal (muestreo + las 100 registradas) y
        cierre tras K pasadas consecutivas sin ningún fallo: evidencia
        estadística, no exhaustiva."""
        k = ec.PASADAS_LIMPIAS_CIERRE
        self.assertEqual(k, 3)
        afect, candidatas = set(range(100)), set(range(150))
        limpias = 0
        for n in range(1, k):
            cerrar, pend, limpias = ec.cierre_ip(afect, candidatas, afect, True, limpias)
            self.assertEqual((cerrar, pend, limpias), (False, set(), n))
        cerrar, pend, limpias = ec.cierre_ip(afect, candidatas, afect, True, limpias)
        self.assertEqual((cerrar, limpias), (True, k))
        # una registrada encendida sin remedir bien: ni cuenta ni cierra, y
        # REINICIA la secuencia (Codex r4 #7b)
        self.assertEqual(ec.cierre_ip(afect, candidatas, afect - {7}, True, 2), (False, {7}, 0))
        # un fallo en la región reinicia la cuenta (lo escribe actualiza_existente)
        t = self.NOW - self.timedelta(hours=1)
        d = {"createdAt": t, "alertedAt": t, "vmsFuera": [{"vmid": i} for i in range(100)],
             "afectadasTruncadas": True, "afectadasObservadas": 150, "pasadasLimpias": 2}
        self.assertEqual(self._upd(d, {"vmsFuera": [{"vmid": 5}]})["pasadasLimpias"], 0)

    def test_clean_clean_unmeasured_clean_does_not_close(self):
        """Codex r4 #7b: limpia, limpia, registrada sin medir, limpia -> cerrada.
        La pasada incompleta reinicia la secuencia: hacen falta 3 seguidas."""
        afect, candidatas = set(range(100)), set(range(150))
        limpias, cerradas = 0, []
        for correctas in (afect, afect, afect - {42}, afect, afect, afect):
            cerrar, _, limpias = ec.cierre_ip(afect, candidatas, correctas, True, limpias)
            cerradas.append(cerrar)
        self.assertEqual(cerradas, [False, False, False, False, False, True])
        # the real decision of the close loop: a pass with a registered VM not
        # re-measured writes pasadasLimpias=0
        d = {"vmsFuera": [{"vmid": i} for i in range(100)], "afectadasTruncadas": True,
             "pasadasLimpias": 2}
        upd, _ = ec.decide_incidencia_ip(d, False, True, candidatas, afect - {42})
        self.assertEqual(upd, {"pasadasLimpias": 0})

    def test_renewed_alert_after_24h_keeps_the_history(self):
        """Codex r4 #7a: abierta, truncada y avisada hace 25 h -> se recreaba
        con las afectadas de ESTA pasada; si cabian en 100 perdia la marca de
        truncamiento y podia cerrar tras una pasada. Ahora se recrea (para el
        aviso) con su historial."""
        t = self.NOW - self.timedelta(hours=25)
        d = {"createdAt": t, "alertedAt": t, "vmsFuera": [{"vmid": i} for i in range(100)],
             "afectadasTruncadas": True, "afectadasObservadas": 180, "pasadasLimpias": 2,
             "reopenCount": 1}
        payload = {"kind": "egress_ip", "vmsFuera": [{"vmid": 500}]}
        self.assertIsNone(self._upd(d, payload))            # se recrea (re-dispara el aviso)
        nuevo = ec.renueva_payload(d, payload)
        self.assertTrue(nuevo["afectadasTruncadas"])
        self.assertEqual(nuevo["afectadasObservadas"], 180)
        self.assertEqual(nuevo["pasadasLimpias"], 0)
        self.assertEqual(len(nuevo["vmsFuera"]), ec.AFECTADAS_TOPE)
        self.assertEqual(nuevo["abiertaDesde"], t)
        self.assertEqual((nuevo["renovaciones"], nuevo["reopenCount"]), (1, 1))
        # sin truncar: conserva las afectadas registradas + la nueva
        d2 = {"createdAt": t, "alertedAt": t, "vmsFuera": [{"vmid": 1}]}
        self.assertEqual([x["vmid"] for x in ec.renueva_payload(d2, payload)["vmsFuera"]], [1, 500])
        self.assertNotIn("afectadasTruncadas", ec.renueva_payload(d2, payload))
        # una RESUELTA fuera de la ventana es una incidencia nueva: tal cual
        self.assertIs(ec.renueva_payload(self._resuelto(25), payload), payload)
        src = (ROOT / "run_remotes/neuravps-egresscheck.py").read_text()
        self.assertIn("payload = renueva_payload(d, payload)", src)

    def test_pass_without_measurements_breaks_the_sequence(self):
        """Codex r5 #4a: pasadasLimpias=2, a pass with ZERO measurements kept
        it (the `continue` came before the reset) and the next good pass closed."""
        afect, candidatas = set(range(100)), set(range(150))
        d = {"vmsFuera": [{"vmid": i} for i in range(100)], "afectadasTruncadas": True,
             "pasadasLimpias": 2}
        upd, nota = ec.decide_incidencia_ip(d, False, False, candidatas, set())
        self.assertEqual(upd, {"pasadasLimpias": 0})
        self.assertIn("sin mediciones", nota)
        d.update(upd)
        upd, _ = ec.decide_incidencia_ip(d, False, True, candidatas, afect)
        self.assertEqual(upd, {"pasadasLimpias": 1})              # no close
        # a failure in the region: nothing here (actualiza_existente resets)
        self.assertEqual(ec.decide_incidencia_ip(d, True, True, candidatas, afect), (None, None))
        # three consecutive clean passes close it
        d["pasadasLimpias"] = 0
        for n in (1, 2):
            upd, _ = ec.decide_incidencia_ip(d, False, True, candidatas, afect)
            self.assertEqual(upd, {"pasadasLimpias": n})
            d.update(upd)
        self.assertEqual(ec.decide_incidencia_ip(d, False, True, candidatas, afect)[0],
                         {"resolution": "recovered"})
        # not truncated: closes as soon as every registered one is re-measured
        self.assertEqual(ec.decide_incidencia_ip({"vmsFuera": [{"vmid": 1}]}, False, True,
                                                 {1, 2}, {1})[0], {"resolution": "recovered"})
        src = (ROOT / "run_remotes/neuravps-egresscheck.py").read_text()
        self.assertIn("decide_incidencia_ip(d, bool(ip_fuera), bool(ip_medidas),", src)

    def test_renewal_survives_a_set_failure_after_the_delete(self):
        """Codex r5 #4b: the renewal deletes and re-creates the doc (the alert
        is a create trigger). A failing `set` after the `delete` left the
        incident ABSENT and its history lost. Now the renewed payload is saved
        BEFORE the delete and the next pass re-creates it with its history."""
        import tempfile
        from pathlib import Path
        t = self.NOW - self.timedelta(hours=25)
        store = {"EGRESSIP-hel": {"createdAt": t, "alertedAt": t, "kind": "egress_ip",
                                  "vmsFuera": [{"vmid": i} for i in range(100)],
                                  "afectadasTruncadas": True, "afectadasObservadas": 180}}
        fail = {"set": True}

        class Ref:
            def __init__(self, i):
                self.i = i

            def get(self):
                class S:
                    exists = self.i in store
                    def to_dict(s2):
                        return dict(store[self.i])
                return S()

            def update(self, upd):
                store[self.i].update(upd)

            def delete(self):
                store.pop(self.i, None)

            def set(self, doc):
                if fail["set"]:
                    raise RuntimeError("deadline exceeded")
                store[self.i] = doc

        class Coll:
            def document(self, i):
                return Ref(i)

        with tempfile.TemporaryDirectory() as tmp:
            old_dir = ec.RENOV_DIR
            ec.RENOV_DIR = Path(tmp)
            try:
                payload = {"kind": "egress_ip", "vmsFuera": [{"vmid": 500}]}
                with self.assertRaises(RuntimeError):
                    ec.presenta_incidencia(Coll(), "EGRESSIP-hel", payload, self.NOW, "TS", "b1", "hel")
                self.assertNotIn("EGRESSIP-hel", store)            # deleted, set failed...
                self.assertTrue((Path(tmp) / "EGRESSIP-hel.json").exists())   # ...but saved
                fail["set"] = False
                ec.presenta_incidencia(Coll(), "EGRESSIP-hel", {"kind": "egress_ip",
                                       "vmsFuera": [{"vmid": 501}]}, self.NOW, "TS", "b1", "hel")
                doc = store["EGRESSIP-hel"]
                self.assertTrue(doc["afectadasTruncadas"])
                self.assertEqual(doc["afectadasObservadas"], 180)
                self.assertEqual(len(doc["vmsFuera"]), ec.AFECTADAS_TOPE)
                self.assertEqual(doc["state"], "open")
                self.assertFalse((Path(tmp) / "EGRESSIP-hel.json").exists())
                # a spool that cannot be written: no renewal this pass, nothing deleted
                store["EGRESSIP-hel"].update(createdAt=t, alertedAt=t)
                ec.RENOV_DIR = Path(tmp) / "f"
                (Path(tmp) / "f").write_text("not a dir")
                ec.presenta_incidencia(Coll(), "EGRESSIP-hel", payload, self.NOW, "TS", "b1", "hel")
                self.assertIn("EGRESSIP-hel", store)
                self.assertEqual(store["EGRESSIP-hel"]["lastSeenAt"], "TS")
            finally:
                ec.RENOV_DIR = old_dir

    def test_pending_renewal_is_recovered_at_the_start_of_every_pass(self):
        """Codex r6 #8: the local copy was only read when the SAME incident was
        presented again; with clean passes (or passes without measurements) the
        alert stayed absent from Firestore and its VMs left the re-measure
        list. Now every pass recreates it first, before reading the incident."""
        import os
        import tempfile
        import time
        store = {}
        fail = {"get": False}

        class Ref:
            def __init__(self, i):
                self.i = i

            def get(self):
                if fail["get"]:
                    raise RuntimeError("unavailable")
                i = self.i

                class S:
                    exists = i in store
                return S()

            def set(self, doc):
                store[self.i] = doc

        class Coll:
            def document(self, i):
                return Ref(i)

        with tempfile.TemporaryDirectory() as tmp:
            old_dir = ec.RENOV_DIR
            ec.RENOV_DIR = Path(tmp)
            try:
                payload = {"kind": "egress_ip", "region": "hel", "vmsFuera": [{"vmid": 500}],
                           "renovaciones": 2}
                self.assertTrue(ec.guarda_renovacion("EGRESSIP-hel", payload))
                # Firestore down at the start: the copy stays for the next pass
                fail["get"] = True
                self.assertEqual(ec.recupera_renovaciones(Coll(), "TS", "b1", "hel"), [])
                self.assertTrue((Path(tmp) / "EGRESSIP-hel.json").exists())
                fail["get"] = False
                # dryRun: nothing written, copy kept
                self.assertEqual(ec.recupera_renovaciones(Coll(), "TS", "b1", "hel", dry=True), [])
                self.assertEqual(store, {})
                # a clean pass: recreated with its history, copy removed
                self.assertEqual(ec.recupera_renovaciones(Coll(), "TS", "b1", "hel"), ["EGRESSIP-hel"])
                doc = store["EGRESSIP-hel"]
                self.assertEqual((doc["state"], doc["resolvedAt"], doc["renovaciones"]), ("open", None, 2))
                self.assertEqual(doc["vmsFuera"], [{"vmid": 500}])
                self.assertFalse((Path(tmp) / "EGRESSIP-hel.json").exists())
                # the doc already exists: the stale copy is just removed
                ec.guarda_renovacion("EGRESSIP-hel", payload)
                store["EGRESSIP-hel"] = {"state": "open", "vmsFuera": [{"vmid": 501}]}
                self.assertEqual(ec.recupera_renovaciones(Coll(), "TS", "b1", "hel"), [])
                self.assertEqual(store["EGRESSIP-hel"]["vmsFuera"], [{"vmid": 501}])
                self.assertFalse((Path(tmp) / "EGRESSIP-hel.json").exists())
                # Codex r7 #6: an OLD copy (days) whose doc is still missing is
                # RECREATED first and only then removed; never discarded by age
                store.clear()
                ec.guarda_renovacion("EGRESSIP-hel", payload)
                old = time.time() - 5 * 86400
                os.utime(Path(tmp) / "EGRESSIP-hel.json", (old, old))
                fail["get"] = True          # Firestore down: the old copy stays
                self.assertEqual(ec.recupera_renovaciones(Coll(), "TS", "b1", "hel"), [])
                self.assertTrue((Path(tmp) / "EGRESSIP-hel.json").exists())
                fail["get"] = False
                self.assertEqual(ec.recupera_renovaciones(Coll(), "TS", "b1", "hel"), ["EGRESSIP-hel"])
                self.assertEqual(store["EGRESSIP-hel"]["vmsFuera"], [{"vmid": 500}])
                self.assertEqual(store["EGRESSIP-hel"]["renovaciones"], 2)
                self.assertFalse((Path(tmp) / "EGRESSIP-hel.json").exists())
            finally:
                ec.RENOV_DIR = old_dir

    def test_main_recovers_before_reading_the_incident(self):
        src = (ROOT / "run_remotes/neuravps-egresscheck.py").read_text()
        main = src[src.index("def main() -> int:"):]
        self.assertLess(main.index("recupera_renovaciones("),
                        main.index('document(f"EGRESSIP-{region}").get()'))

    def test_not_truncated_close_logic_unchanged(self):
        afect, candidatas = {1, 2}, {1, 2, 3, 4}
        self.assertEqual(ec.pendientes_de_cierre(afect, candidatas, {1, 2}), set())
        self.assertEqual(ec.pendientes_de_cierre(afect, candidatas, {1, 3}), {2})
        self.assertEqual(ec.cierre_ip(afect, candidatas, {1, 2}, False, 0), (True, set(), 0))
        self.assertEqual(ec.cierre_ip(afect, candidatas, {1, 3}, False, 0), (False, {2}, 0))

    def test_main_never_probes_the_whole_region(self):
        src = (ROOT / "run_remotes/neuravps-egresscheck.py").read_text()
        self.assertIn('bool(d.get("afectadasTruncadas"))', src)
        self.assertIn("cierre_ip(afect, candidatas, correctas", src)          # in decide_incidencia_ip
        self.assertNotIn("ip_truncada", src)          # no full-region probing

if __name__ == "__main__":
    unittest.main()
