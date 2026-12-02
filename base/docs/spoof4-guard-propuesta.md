# PROPUESTA (no desplegada): guarda IPv4 anti-suplantación en los nodos (`nvx-spoof4`)

Estado: diseño y prototipo en netns. **No está instalado en ningún nodo.** Es un cambio de flota
que deciden el coordinador principal e Iván.

## Problema (comprobado el 02/12/2026, solo lectura)

Un invitado puede enviar paquetes IPv4 con el origen `10.64.x.y` de **otra VM de su mismo nodo**.
Esos paquetes salen por el túnel del nodo hacia la base. Allí la IP dedicada usa la clave
`privada . túnel` (`egress-dedicated-base.md`), que cubre otro nodo pero NO el mismo nodo. Lo mismo
pasa con los pools y con el SNAT general.

Además, el ARP hacia el nodo no está filtrado: un invitado puede anunciar la IP de su vecina y
quedarse con su tráfico de vuelta.

Evidencia en 0000242-AX102-3-LTD (MT), 0000234-AX162-2-LTD (SQX) y 0000266-KDM-9755 (Kademar),
idéntica en los tres:

| Mecanismo | Estado | ¿Protege? |
|---|---|---|
| `vmbr0` | `10.64.255.1/16`, ruta conectada `10.64.0.0/16 dev vmbr0`, regla `101: from 10.64.0.0/16 iif vmbr0 lookup 101` (sale al túnel) | no comprueba a qué VM pertenece el origen |
| rp_filter | all/default/vmbr0 = 0/2/2 → efectivo 2 (laxo); tap = 2 | no: la 10.64 falsa es alcanzable por vmbr0 |
| Cortafuegos de PVE | NIC con `firewall=0` (o sin declarar en Kademar), 0 `.fw` con `ipfilter: 1`, 0 ipsets `ipfilter` | no: sin `firewall=1` no hay `fwbr`, ni macfilter ni ipfilter |
| ebtables | `-p IPv4 -j ACCEPT`, `-p IPv6 -j ACCEPT` | no |
| `bridge nvxaisla` / `inet nvxaisla3` | descarta tap→tap y vmbr0→vmbr0 | no cubre tap → nodo → túnel |
| `nvx-node64` / `nv-spoof` | solo IPv6 (direcciones reservadas de la IDENT) | no para IPv4 |

## Diseño

Una tabla `bridge nvxspoof4`, con su unidad `nvx-spoof4.service` como `nvx-node64`:

```
table bridge nvxspoof4 {
  set own4 { type ifname . ipv4_addr; size 65536;
             elements = { "tap100i0" . 10.64.0.100, ..., "tap9999i3" . 10.64.39.15 } }
  chain pre {
    type filter hook prerouting priority -300; policy accept;
    iifname "tap*" ether type ip  ip saddr 10.64.0.0/16 iifname . ip saddr != @own4 counter <accion> comment "nv-spoof4"
    iifname "tap*" ether type arp arp saddr ip 10.64.0.0/16 iifname . arp saddr ip != @own4 counter <accion> comment "nv-spoof4-arp"
  }
}
```

- **Set ESTÁTICO.** Contiene todos los vmid posibles (100–9999) × NIC `i0`–`i3`, con la IPv4
  derivada (`10.64.<vmid//256>.<vmid%256>`, la misma regla que `functions/_compute_vm_ipv4`).
  Son 39.600 elementos. No depende de qué VMs hay en el nodo, de hookscripts ni de Firestore:
  una VM migrada, restaurada o recién creada ya está cubierta desde el primer paquete.
- **Solo actúa sobre orígenes `10.64.0.0/16`.** DHCP (`0.0.0.0`), APIPA (`169.254/16`), el modelo
  viejo `10.0/16` e IPv6 no se tocan. Lo único que importa a la salida (SNAT por privada en la base)
  es la `10.64`.
- **ARP:** el mismo criterio sobre el emisor ARP, contra el envenenamiento de la tabla de vecinos
  del nodo.
- **Modos**, como `nvx-node64`: `MODE=count` (acción `counter` sin `drop`) y `MODE=drop`.
  Freno: `nft delete table bridge nvxspoof4`.

## Coste medido (prototipo en netns, nft 1.1.7)

- Carga de los 39.600 elementos: 0,15 s; `nft -c` OK.
- Una búsqueda hash por paquete de un tap con origen `10.64` (la salida de los invitados).
  Coste despreciable frente al resto de la ruta (túnel GRE, MSS, isolation).
- Funcional: la VM 229 con `10.64.0.229` por `tap229i0` pasa. Otra VM (`tap230i0`) con la misma
  `10.64.0.229` se descarta: el contador `nv-spoof4-arp` saltó con el primer ARP.
- Bases: nft 1.1.3 (Debian 13). Los nodos tienen la misma familia y habrá que confirmarlo en el canario.

## Plan de canario (~200 nodos)

1. **Count, 24 h**, en 0000242 (MT), 0000234 (SQX) y 0000266 (Kademar). Los contadores
   `nv-spoof4*` tienen que quedarse en 0. Si algo cuenta, se investiga ANTES de pasar a drop
   (¿VM con IP fija equivocada?, ¿NIC `i4+`?, ¿vmid < 100?).
2. **Drop, 24 h**, en esos tres. Hay que vigilar la sonda horaria de salida, `conncheck` y las quejas.
3. **Flota en tandas** con el mismo instalador que `nvx-node64`:
   - 10 nodos → 50 → resto, en count 24 h cada tanda;
   - luego drop por tandas;
   - `persist-audit` del nodo comprueba tabla + unidad;
   - entra en `install.sh` y `first_boot.sh` para los nodos nuevos.
4. **Marcha atrás:** `systemctl disable --now nvx-spoof4 && nft delete table bridge nvxspoof4`
   (inmediato, sin cortar nada).

Recomendación: hacerlo ANTES de abrir la IP dedicada a toda la flota (`fleetWide=true`). El
canario de laboratorio con una sola VM no lo necesita.
