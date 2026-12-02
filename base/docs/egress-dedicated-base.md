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
| `run_remotes/neuravps-egresscheck.py` | `/usr/local/sbin/` | La sonda horaria entiende la dedicada (sin falsas alarmas `egress_ip`). Reabre una incidencia que reaparece; con más de 100 afectadas no barre la región: cierra tras 3 pasadas limpias consecutivas (evidencia estadística; ver docs/EGRESS_IPV4_DEDICADA.md §5 de NeuraVPS). Una pasada que no remide bien a alguna afectada registrada y encendida, o que no mide ninguna VM, reinicia la secuencia (`decide_incidencia_ip`); al renovar el aviso tras más de 24 h, la incidencia abierta se recrea CON su historial (afectadas, truncamiento, observadas), nunca solo con la pasada actual. Como el aviso es un trigger de creación, la renovación borra y crea el doc: antes de borrar guarda el payload renovado en `/var/lib/base-nat/egresscheck-renov/<doc>.json`, y si el `set` falla, la pasada siguiente lo recrea con ese historial (se descarta a las 48 h). |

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
  - **El ledger se lee una vez por pasada.** Un par del estado solo entra si su ranura está
    `assigned` con el mismo hel/fsn y el **mismo vmid**; los demás se borran del estado. Una
    ranura `releasing` (también la reservada para un cambio de instancia del mismo pedido) no
    se aplica a nadie. Desde el 02/12 no existe el traspaso directo (`handover`): un estado
    desconocido no se aplica ni se confirma.
  - **Cualquier incoherencia vacía los DOS mapas, no solo el elemento** (desde la revisión
    Codex r2, #9): una IP dedicada en dos VMs, una privada en dos VMs, una IP fuera de su
    bloque o excluida, una privada que no es la del vmid (`10.64.<vmid//256>.<vmid%256>`), y
    también una privada **ilegible o fuera de `VM_V4_PREFIX`** en un par que el ledger respalda.
    Si los datos se contradicen no hay forma fiable de saber qué elementos son buenos. El coste
    es que todos los clientes con dedicada salen un rato por su par compartido, con
    conectividad. La nota `INCOHERENCIA (…)` del log dice cuál.
  - Con config de la caché local, sin ledger o ante cualquier duda: mapas vacíos.
- **Nada de entrada.** No hay ningún DNAT hacia las IPs dedicadas. La ruta nula
  (`ip -4 route … blackhole <cidr> proto static`) va en las dos bases, como con los pools.
  Se **comprueba** tras ponerla (`ip -4 route show type blackhole`). Si falta la de algún
  bloque, o la tabla no se puede leer, no se publica ningún mapa dedicado (#8).
  Las de un bloque que sale de la config se retiran (registro en
  `/var/lib/base-nat/egress-dedicated-blackholes.json`), salvo las de `EGRESS_*_CIDRS`.
  Un paquete no solicitado llega y muere en la base; las respuestas de las sesiones salientes
  se des-NATean antes del enrutado y siguen funcionando.
- **Elementos NO persistidos.** Tras un reinicio, los mapas dedicados arrancan vacíos hasta el
  primer `sync` con Firestore. Una base que vuelve nunca carga un mapa viejo.
- **Conntrack, fuera de `state_lock` pero bajo `ded_lock`.** Todo el trabajo de conntrack y
  los acks de liberación van en `ded_after_lock`, serializados entre pasadas de ESTA base por
  un segundo lock (`/var/lib/base-nat/.ded.lock`; no bloquea los syncs de VM), con un tope
  total de `DED_CONNTRACK_BUDGET_S` (30 s; unos 0,2 s por llamada con 100.000 entradas en b1).
  - **Par retirado** (el dueño de la IP cambió según el LEDGER, no por apagado, revocación ni
    por dejar de ser canaria; un cambio de túnel del mismo vmid en una migración no corta sesiones): antes
    de `conntrack -D -s <privada> -q <dedicada>` se **relee la ranura**. Si ya tiene un binding
    nuevo (`assigned`), o Firestore no contesta, no se toca nada (Codex r2 #4: una limpieza
    atrasada nunca corta al siguiente; el binding nuevo solo existe tras los acks, que ya
    exigieron conntrack limpia). Tampoco se toca nada si la ranura está en retirada y **esta
    base ya dio su ack** de ese `releaseId`: ese ack ya borró todas las sesiones de la IP, y
    entre la relectura y el `-D` la otra base podría completar la liberación y devolverla a la
    MISMA instancia, con la misma privada. El checker de functions lo encontró (escenario
    `release_reactivate`). Si falta el ack de esta base, como `ded_lock` está tomado, nadie
    puede completarla mientras se borra.
  - **Ack de una liberación**: se relee la ranura y tiene que seguir `releasing`, con el mismo
    `releaseId` y **sin el ack de esta base**. Como el ack que falta es el suyo y `ded_lock`
    impide que otra pasada de esta base lo dé, nadie puede reasignar la IP mientras se borran
    sus sesiones. Después: la IP no está en los mapas VIVOS (releídos ahora; si no se pueden
    leer, no confirma) ni en el estado; se borra el par de la instancia retirada y después
    toda sesión de la IP (`-D -q <ip>`, la ranura no es de nadie). Por último se exige que
    `conntrack -L -q <ip>` salga con **rc 0 y stdout vacío**: un listado fallido (sin
    CAP_NET_ADMIN da rc 1, stdout vacío y el error en stderr) NO confirma (#2). Medido en b0
    con conntrack 1.4.8: sin sesiones da rc 0, stdout vacío y el resumen en stderr. Sin el
    binario no confirma nada. Si el tope se agota, la siguiente pasada lo retoma.
  - El ack se escribe en una transacción que vuelve a comprobar `state == releasing` y el
    `releaseId`. La clave es `baseAck.<MAIN_IPV4 con guiones>`. Solo con config fresca de
    Firestore y ledger leído, en cada `sync`, `sync <vmid>` y `sync egress`.
  - Única excepción a «nadie puede reasignarla»: `force_release_complete` del operador, que
    solo se usa con la base caída.
- **Acuse de aplicación (`applied`), DENTRO de `state_lock`** (Codex r2 #3, invariante I3):
  - ANTES de aplicar el mapa nuevo, la base borra `applied.<MAIN_IPV4 con guiones>` de todo
    binding que ese mapa ya no lleva (apagado, FORCE_OFF, fuera del canario, revocado,
    incoherencia, vmid cambiado). Nunca hay un instante con el acuse puesto y el elemento
    fuera.
  - DESPUÉS de aplicarlo, lee su mapa vivo y escribe `applied.<base> = <bindingId>` en cada
    ranura `assigned` cuya privada (la del vmid) lleva la IP de la ranura en TODOS los mapas
    de los que esta base es dueña.
  - Solo esta base escribe su clave, y todas sus pasadas lo hacen bajo `state_lock`: dos
    pasadas ya no pueden escribir en orden inverso. Transacción que comprueba
    `state == assigned` y el mismo `bindingId`; solo escribe cuando cambia algo, con tope
    `DED_APPLIED_BUDGET_S` (10 s) solo para los acuses afirmativos.
  - Las retiradas no dependen del tope (Codex r3 #4) y, con más de una, van **en bloque**
    (Codex r4 #5): un `get_all` y un commit con precondición `last_update_time` por cada 400
    ranuras. 126 retiradas = 2 RPC en vez de 126 transacciones (~3 RPC cada una; del orden
    de 10–15 s bajo el lock con ~40 ms por RPC, medido solo lectura desde el puesto del
    operador, no desde las bases).
  - **Conflicto** (Codex r5 #3: p. ej. la otra base escribe su acuse en una ranura entre la
    lectura y el commit): el bloque se relee y se reintenta partido en dos mitades. La
    relectura descarta lo que ya no lleva este binding y renueva las precondiciones; solo la
    ranura que siga en conflicto acaba sola y va a una transacción propia. Con una ranura en
    conflicto entre 126: ~2·log2(126) lecturas+commits. Un fallo que no es conflicto
    (Firestore caído) no se parte: lo que queda va por transacción individual con su PROPIO
    tope `DED_INVALIDATE_SINGLE_BUDGET_S` (10 s). Lo que no cabe se reintenta en la pasada
    siguiente ANTES de aplicar el mapa; es la misma excepción a I3 que un fallo de Firestore.
  - Si el reconcile falla, se retiran los acuses con el ledger de esa pasada antes de vaciar
    los mapas.
  - **Excepción documentada:** con Firestore caído la base vacía los mapas pero no puede
    retirar su acuse. Queda viejo hasta la siguiente pasada que llegue a Firestore. Es la
    dirección segura para I1: la VM sale por el par compartido y el panel puede decir
    «activa» un rato. El comprobador lo cuenta aparte (`i3_outage`).
  - La app da la dedicada por activa cuando las dueñas de los dos bloques acusan el binding
    vigente (functions: `binding_active`).
- **Firestore caído en un sync que decide la dedicada** (#7): `sync egress` (lectura de
  servidores o Firebase), `sync` completo y `sync <vmid>`. Los mapas dedicados se VACÍAN
  (`ded_fail_closed`) en vez de quedarse con un estado viejo, que importa si un vmid se
  reutiliza o se restaura mientras tanto. Solo se omite el vaciado si se ha COMPROBADO que los
  dos mapas están vacíos; si `nft` no se puede leer, se intenta igual.
  - Los pools siguen su regla de siempre: abortar y conservar el estado.
  - No se toca conntrack ni se confirma nada.
- **Dueño de un vmid: una sola regla** (`_owner_pick`, Codex r4 #4) para `sync <vmid>`, el
  sync completo (arranque) y `sync egress`: el doc vivo; uno en borrado nunca gana a uno vivo;
  si solo quedan docs en borrado, el de menor id con IPv6 (sin dedicada); dos vivos = sin
  dueño (el completo y `sync egress` conservan la entrada anterior sin dedicada; `sync <vmid>`
  da lectura incompleta). Toda consulta con `select` que elija dueño proyecta
  `OWNER_FIELDS` (`proxmoxId`, `deletionStatus`, `ipv6`): sin `ipv6`, `sync egress` dejaba sin
  dueño a una VM con solo un doc en borrado y le vaciaba el par compartido (Codex r5 #1;
  regresión de la r4, cazada ahora porque los dobles de los tests respetan la proyección). `sync <vmid>` lee con UNA consulta `proxmoxId in [entero, texto]`:
  una sola instantánea, así que un cambio de tipo entre dos consultas ya no da una ausencia
  falsa.
- **Lectura incompleta en `sync <vmid>` = pendiente, nunca éxito** (Codex r4 #1). Si no se
  sabe quién es el dueño (consulta fallida, Firebase caído, dos vivos, 10 o más docs), la base
  conserva el último DNAT/pool del estado, retira solo la dedicada de ese vmid y sale con
  **código 75** (`EXIT_PENDIENTE`). La Cloud Function del firewall reintenta 2 veces y luego lo
  trata como fallo: revierte el cambio en Firestore y no lo confirma al cliente. Antes salía
  con éxito y, p. ej., un cierre de RDP pedido por el cliente se daba por aplicado.
- **Freno sin Firestore.** `EGRESS_DEDICATED_FORCE_OFF=1` en `/etc/default/base-nat` y luego
  `sync-base-nat.py sync egress`.
- **Restauraciones a mano** (`scripts/restore_vm_from_backup.sh`): siempre que la
  restauración CREE o RECREE una instancia (no hay config del VMID destino: `new-vm`,
  `relocate` e `in-place` al VMID original con la VM desaparecida; Codex r4 #3 y r5 #2),
  antes de recibir nada lee el ledger con `/etc/firebase-credentials.json` del nodo:
  - vmid retenido por una retirada sin los dos acks → se niega siempre;
  - vmid ligado a una ranura `assigned` → se niega salvo `ALLOW_SAME_INSTANCE_VMID=<vmid>`
    (el operador confirma que recrea la VM de ESE servidor; el mensaje dice cuál);
  - no puede leerlo (sin credenciales, Firestore caído, ranura sin vmid) → exige
    `ALLOW_UNCHECKED_VMID=<vmid>` tras `egress_dedicated_admin.py vmid-check <vmid>`, que
    solo dice «free» (código 0) si además el preflight no tiene problemas (si los tiene, 2:
    «no se puede afirmar»).
  Restaurar DENTRO de una VM existente (`in-place` con su config, `data-restore`) no crea
  instancia y no se comprueba.

## Coste de un sync (medido el 02/12, #14)

Las medidas son de solo lectura con la librería de cada base (firebase_admin 7.5.0,
google-cloud-firestore 2.29.0), sobre 1.944 servidores y 2 ranuras en el ledger. Los tiempos
de los `sync egress` salen de su log.

| | b0 | b1 |
|---|---|---|
| `servers` con proyección de 5 campos (`sync egress`, ANTES del lock) | 0,43 s | 0,70 s |
| `servers` completo (`sync` completo, DENTRO del lock, como siempre) | 0,79 s | 1,52 s |
| ledger completo (`egressDedicatedSlots`, dentro del lock) | 0,05 s | 0,12 s |
| `sync egress` de punta a punta (log) | ~1,1 s | ~2,1 s |
| lock retenido por `sync egress` (log: desde el reparto de pools hasta el fin) | ~0,1–0,2 s | ~0,15 s |

- La segunda lectura del ledger (la que va dentro del lock) se mantiene a propósito: es la
  que ordena las pasadas frente a un cambio de ranura. Con 126 ranuras se estima en
  ≤0,2 s, porque son documentos pequeños.
- Desde esta versión, `state_lock` anota en el log la espera y el tiempo retenido de cada
  pasada que pase de 1 s (`state_lock: espera X s, retenido Y s (<orden>)`). `sync egress`
  anota además su lectura previa al lock (`egress: lectura previa al lock: N servidores, M
  ranuras, T s`).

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

**Antes de instalar, la puerta diferencial en verde** ([`tests/base_diff_gate/README.md`](../../tests/base_diff_gate/README.md)).
Ejecuta la versión desplegada (el `md5sum` de b0 y b1) y la nueva sobre un snapshot real, en un
sandbox sin red, y exige efectos idénticos en nft, rutas, `state.json`, ficheros, escrituras de
Firestore y códigos de retorno. Las únicas excepciones son las de su lista blanca (`whitelist.py`,
aprobada por el coordinador). En los caminos que confirman un cambio pedido (firewall, Internet,
política SMB), la nueva nunca puede confirmar con rc 0 sin aplicar: o devuelve 75, o acaba en el
mismo estado que la referencia (la desplegada sobre el almacén limpio). Sin la puerta en verde no
se instala nada.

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
python3 base/snippets/test-egress-dedicated-netns.py           # paquetes reales, sin root
python3 base/snippets/test-egress-dedicated-handover-netns.py  # cambio de instancia, conntrack REAL
functions/venv/bin/python -m pytest base/snippets/test_egress_dedicated_plan.py tests/test_egresscheck_ip.py -q
```

`test-egress-dedicated-handover-netns.py` es la prueba que pidió la revisión Codex r2, sobre
el diseño sin traspaso directo.
- **Escenario:** A con una sesión TCP larga abierta por la dedicada, y el MT del pedido pasa
  a ser B. La ranura queda `releasing` reservada para el pedido. B no recibe la IP en
  ninguno de estos casos:
  - entre `reconcile` y la limpieza;
  - si la limpieza falla;
  - si se agota el tope (la siguiente pasada limpia por dirección);
  - mientras la otra base no confirma.

  Con los dos acks, functions la vuelve a asignar a B (binding nuevo); B sale por la dedicada
  y se escribe `applied`. Paso 8: una limpieza atrasada, preparada mientras la ranura estaba
  `releasing`, se ejecuta cuando B ya tiene la IP y una sesión abierta. Relee la ranura, no
  ejecuta ningún `conntrack -D` y la sesión de B sobrevive.
- **conntrack:** el binario real si existe, SIEMPRE detrás de un envoltorio en `tmp/bin` que
  registra cada llamada e inyecta el fallo (Codex r2 #7: el camino nativo se saltaba las dos
  cosas). Si no hay binario, un shim sobre ctnetlink de pyroute2 (flujos reales del kernel en
  el namespace).
  - `CT_BACKEND=real|pyroute2` fuerza uno.
  - `CT_REAL_BINARY` apunta el envoltorio a otro binario, para probar el envoltorio sin
    conntrack-tools.
  - Si no hay ninguno de los dos, sale con SKIP + código 2, que no cuenta como aprobado.
  - Para usar el shim: `PYROUTE2_PYTHON=<python con pyroute2>`.
- El modelo del protocolo y su comprobador exhaustivo están en el repo de la app:
  `docs/EGRESS_IPV4_DEDICADA.md` §Modelo y `functions/tests/test_ipded_model.py`.
