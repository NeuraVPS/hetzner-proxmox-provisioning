# IP dedicada MT en las bases

La IP dedicada es una IPv4 de salida **exclusiva** por cliente MT: un /25 failover por base
(HEL en b1, FSN en b0), emparejados por índice.

El diseño completo, la API, la operación y la marcha atrás están en el runbook de la aplicación:
[docs/EGRESS_IPV4_DEDICADA.md](https://github.com/NeuraVPS/NeuraVPS/blob/master/docs/EGRESS_IPV4_DEDICADA.md).
Aquí solo va lo que toca a una base.

## Piezas

| Fichero | Instalado en | Papel |
|---|---|---|
| `snippets/sync-base-nat.py` | `/usr/local/sbin/` | Puebla `ip nat egress_ded_hel4` / `egress_ded_fsn4` desde `config/egressDedicated` y `servers.egressDedicatedIpv4`, pone las rutas nulas, borra conntrack y confirma liberaciones (`baseAck`). |
| `snippets/persist-egress-dedicated-nft.py` | `/usr/local/sbin/` | Estructura (mapas, cadena `egress_dedicated` y salto **antes** de `egress_pools`), en vivo y en `/etc/nftables.conf` validado con `nft -c`. Requiere la estructura de los pools. |
| `snippets/base-nat-boot.sh` | `/usr/local/sbin/` | Repone al arrancar las rutas nulas de `EGRESS_DEDICATED_CIDRS`. |
| `snippets/persist-audit.sh` | se ejecuta por stdin | Líneas «dedicada: …». |
| `run_remotes/neuravps-egresscheck.py` | `/usr/local/sbin/` | La sonda horaria entiende la dedicada (sin falsas alarmas `egress_ip`). |

## Reglas que respeta

- **Clave anti-suplantación.** Los mapas `egress_ded_hel4`/`egress_ded_fsn4` son de tipo
  `ipv4_addr . ifname : ipv4_addr`, con la clave `IPv4 privada . túnel del nodo de la VM`.
  Cada VM aporta, por cada mapa que esta base posee, un elemento por cada túnel de su nodo que
  existe (`tun-hp<N>` y `tun-fp<N>`): así funciona la reserva cruzada. Las reglas son
  `iifname "tun-hp*" ip saddr . iifname @egress_ded_hel4 snat to ip saddr . iifname map @egress_ded_hel4`
  (y sus tres hermanas). Una VM con la misma privada detrás del túnel de OTRO nodo no casa.
  Si el nodo de la VM es desconocido o su túnel no existe, no hay dedicada. Los pools no cambian.

- **Solo la base dueña puebla un mapa.** «Dueña» es la base cuyo `activeServerIp` del bloque
  coincide con su `MAIN_IPV4`.
- **Reserva cruzada.** La base que sostiene la VIP de una región, pero no tiene su bloque,
  saca a la VM con la dedicada de la otra región. Si no tiene ningún bloque, la VM sale por el
  par compartido (`egress_pools`) y, si tampoco, por la IP principal.
- **Validación dura antes de aplicar:**
  - CIDRs públicos, sin solaparse entre regiones ni con `config/egressPools`.
  - Ningún bloque contiene `MAIN_IPV4`, `FAILOVER_IPV4`, la puerta de enlace ni las IPs de
    las bases o sus VIPs (`EGRESS_PROTECTED_IPV4S`).
  - Cada IP dentro de su bloque y no excluida.
  - **El ledger se lee una vez por pasada.** Un par del estado solo entra si su ranura está
    `assigned` con el mismo hel/fsn y el **mismo vmid**; los demás se borran del estado.
  - **Una IP (pública o privada) en dos VMs no se aplica a ninguna.**
  - Con config de la caché local, sin ledger o ante cualquier duda: mapas vacíos.
- **Nada de entrada.** No hay ningún DNAT hacia las IPs dedicadas. La ruta nula
  (`ip -4 route … blackhole <cidr> proto static`) va en las dos bases, como con los pools.
  Las de un bloque que sale de la config se retiran (registro en
  `/var/lib/base-nat/egress-dedicated-blackholes.json`), salvo las de `EGRESS_*_CIDRS`.
  Un paquete no solicitado llega y muere en la base; las respuestas de las sesiones salientes
  se des-NATean antes del enrutado y siguen funcionando.
- **Elementos NO persistidos.** Tras un reinicio, los mapas dedicados arrancan vacíos hasta el
  primer `sync` con Firestore. Una base que vuelve nunca carga un mapa viejo.
- **Conntrack.** Solo si el dueño de la IP cambió según el LEDGER (ranura `assigned` → vmid →
  su IPv4 privada; no el estado local, así el `sync <vmid> del` de una migración no corta sesiones) (no por apagado,
  revocación ni por dejar de ser canaria), la base ejecuta `conntrack -D -s <privada> -q <dedicada>`.
  Lo hace **fuera de `state_lock`** (`ded_after_lock`), con un tope total de
  `DED_CONNTRACK_BUDGET_S` (30 s; unos 0,2 s por llamada con 100.000 entradas en b1). Para confirmar una liberación ejecuta
  `conntrack -D -q <ip>` y exige que `conntrack -L -q <ip>` salga vacío. Sin el binario
  `conntrack` no confirma nada.
- **Acks.** Fuera del lock, solo con config fresca de Firestore y ledger leído, en cada
  `sync`, `sync <vmid>` y `sync egress`. La IP no puede estar ni en un mapa vivo ni en el estado. La
  clave es `baseAck.<MAIN_IPV4 con guiones>`. Va en una transacción que vuelve a comprobar
  `state == releasing` y el `releaseId`.
- **Freno sin Firestore.** `EGRESS_DEDICATED_FORCE_OFF=1` en `/etc/default/base-nat` y luego
  `sync-base-nat.py sync egress`.

## Migración de la estructura del 02/12 y marcha atrás

`persist-egress-dedicated-nft.py --apply` detecta los mapas antiguos (`ipv4_addr : ipv4_addr`) y
los migra en UNA transacción. Vacía la cadena, borra y recrea los mapas con el tipo nuevo y
repone las reglas; el salto no se toca. Solo lo hace si esos mapas están vacíos; con elementos,
se niega. En simulacro también valida la transacción en vivo con `nft -c`. El fichero se reescribe
validado con `nft -c` y queda copia en `/etc/nftables.conf.pre-egress-dedicated`.

Marcha atrás, probada en `test-egress-dedicated-netns.py` §12:
- `--rollback --apply` quita solo el salto.
- Volver a un `sync-base-nat.py` anterior sobre los mapas nuevos es seguro: los pools quedan
  intactos y el mapa dedicado vacío (su `add element` del tipo viejo falla dentro de la parte
  dedicada, que está aislada).

## Instalar en una base (activa o nueva)

```bash
# copias previas
for f in sync-base-nat.py base-nat-boot.sh neuravps-egresscheck.py; do cp -p /usr/local/sbin/$f /usr/local/sbin/$f.bak-$(date +%Y%m%d)-ipded; done
cp -p /etc/nftables.conf /etc/nftables.conf.bak-$(date +%Y%m%d)-ipded
# instalar los ficheros de una revisión fijada (rechazar vacíos, comprobar md5) y después:
/usr/local/sbin/sync-base-nat.py sync egress            # los mapas de los pools deben quedar idénticos
/usr/local/sbin/persist-egress-dedicated-nft.py         # simulacro
/usr/local/sbin/persist-egress-dedicated-nft.py --apply # en vivo (1 transacción) + fichero
nft -c -f /etc/nftables.conf
bash /dev/stdin base < persist-audit.sh                 # o el auditor instalado
```

Cuando lleguen los bloques: `EGRESS_DEDICATED_CIDRS="<HEL>/25 <FSN>/25"` en
`/etc/default/base-nat` de las dos bases. Para una base fría, ver también
[bootstrap de bases y pools](egress-pools-base-bootstrap.md): el paso 7 se completa con
`persist-egress-dedicated-nft.py --apply`.

## Pruebas

```bash
python3 base/snippets/test-egress-dedicated-netns.py      # paquetes reales, sin root
functions/venv/bin/python -m pytest base/snippets/test_egress_dedicated_plan.py tests/test_egresscheck_ip.py -q
```
