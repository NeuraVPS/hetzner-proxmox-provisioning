# nvx-spoof4: guarda IPv4 anti-suplantación en los nodos

**Estado (03/12/2026, plan acelerado con OK de Iván):** modo COUNT en toda la flota con VMs, y
DROP en los pilotos 0000234 → 0000266 → 0000242. La persistencia (unidad + timer, ver «Persistencia») está implementada en esta rama pero SIN desplegar. El drop en la flota y la
persistencia solo llegan con 6–8 h de pilotos en drop sin incidencias y el conteo de la flota a
~24 h limpio.

El diseño completo, la evidencia del problema, el coste medido y el plan de flota están en
[spoof4-guard-propuesta.md](spoof4-guard-propuesta.md) (rama de la IP dedicada, PR #310).

## Qué hace el modo count

- Carga la tabla `bridge nvxspoof4` (hook prerouting, prioridad -300) con el set estático `own4`:
  `tap<vmid>i<n> . 10.64.<vmid//256>.<vmid%256>`, para los vmid 100–9999 y las NIC i0–i3.
- Todo paquete IPv4 (o emisor ARP) que entra por un `tap*` con origen en `10.64.0.0/16` y NO casa
  con `own4` se **cuenta**. El par `tap . IP` queda apuntado en `hit4` / `hitarp` con su propio
  contador (caduca a las 26 h).
- **No descarta nada.** No persiste: no toca `/etc/nftables.conf` ni crea unidades, y un reinicio la quita.

## Operación (en el nodo, como root)

```
python3 /root/nvx-spoof4/nvx-spoof4.py                 # simulacro (nft -c)
python3 /root/nvx-spoof4/nvx-spoof4.py --apply-count   # cargar en modo count
python3 /root/nvx-spoof4/nvx-spoof4.py estado          # contadores y pares tap . IP
python3 /root/nvx-spoof4/nvx-spoof4.py volcar F        # informe a un fichero
python3 /root/nvx-spoof4/nvx-spoof4.py --mode drop     # tabla cargada: reglas a drop (transacción, nft -c)
python3 /root/nvx-spoof4/nvx-spoof4.py --mode count    # marcha atrás a count (sets y pares se quedan)
python3 /root/nvx-spoof4/nvx-spoof4.py --remove        # nft delete table bridge nvxspoof4
```

`--mode` cambia solo las reglas de la cadena (`flush chain` + 3 reglas en una transacción). El
contador total va primero, así que cuenta también lo que después cae.

El script vive en `/root/nvx-spoof4/`, no en `/usr/local/sbin`, porque es una prueba. No lleva
credenciales; en el 0000266 eso respeta B+.

A las 24 h, una unidad transitoria (`systemd-run --on-active=24h`,
`nvx-spoof4-volcado-24h`) escribe `/root/nvx-spoof4/volcado-24h.txt`. La tabla NO se quita sola.

## Cómo leer el volcado

- `nv-spoof4` / `nv-spoof4-arp`: paquetes que habrían caído con drop.
- `hit4` / `hitarp`: qué tap (= vmid) usó qué IP ajena.
- `nv-spoof4-total`: todo el 10.64 que entra por un tap. Es el control positivo: si es > 0 y
  `nv-spoof4` es 0, la cadena ve el tráfico y no hay suplantación. Se añadió el 03/12 en los 3
  pilotos como una regla suelta (`nft add rule ... comment "nv-spoof4-total"`), sin recargar la
  tabla, para conservar los contadores.
- Falsos positivos que hay que descartar antes de un drop:
  - una VM con una IP secundaria fija en 10.64;
  - una NIC `i4+` o un vmid fuera de 100–9999;
  - una IP de otra VM tras una migración o restauración (el set es estático, así que no debería
    ocurrir);
  - DHCP (`0.0.0.0`, no cuenta por diseño).

## Persistencia

Mismo patrón que `nvx-node64` (`base/docs` de esa guarda y `scripts/despliega-node64.py`).

- **Script:** `/usr/local/sbin/nvx-spoof4.py`. `--ensure` lee `MODE` del entorno (`count|drop`,
  defecto **drop**; otro valor = error sin tocar nada). Tabla ausente → la carga ya en `MODE` (una
  transacción, validada con `nft -c`). Presente en el mismo modo → **no hace nada** (sets y
  contadores sobreviven). Presente en el otro modo → cambia solo las reglas (camino de `--mode`).
  Lleva cerrojo (`/run/nvx-spoof4.lock`).
- **Unidad:** `nvx-spoof4.service` (oneshot, `ExecStart=… --ensure`; `After=nftables.service
  network-online.target pve-firewall.service`, `PartOf=nftables.service`, **sin** `Requires=`/`Wants=`
  porque `/etc/nftables.conf` empieza por `flush ruleset`). `nvx-spoof4.timer`: 45 s tras el arranque
  y cada 5 min, así que repone la tabla tras un flush en ≤ 5 min.
- **Drop-in:** `/etc/systemd/system/nvx-spoof4.service.d/mode.conf` con `Environment=MODE=count|drop`.
  Lo escribe el desplegador. **Altas nuevas (install.sh) y el nodo externo no llevan drop-in: arrancan
  en drop por el defecto del script**, a propósito (un nodo nuevo no tiene VMs heredadas; igual que
  node64). Para canario en un nodo concreto, poner el drop-in con `MODE=count`.
- **`--mirar`:** una línea `TABLA=si|no MODO=count|drop|- SPOOF= ARP= TOTAL= PARES4= PARESARP= SERVICIO= TIMER=`.
- **Desplegador (sandbox):** `scripts/despliega-spoof4.py --modo count|drop [--nodos a,b] [--hilos N]
  [--base b1|b0] [--solo-mirar | --quitar]`. Orden por nodo: drop-in, `daemon-reload`, unidad y timer,
  ejecutable, `enable`, `start` del timer y del servicio, `--mirar`, veredicto OK/MAL (sale 1 si hay
  alguno MAL). Repetir el mismo modo no reinicia contadores; en los pilotos, que hoy tienen la tabla
  cargada a mano, la tabla viva se conserva. Primero `--solo-mirar` para ver el estado.
- **Fresh:** `install.sh` incrusta los tres ficheros y hace `systemctl enable` de servicio y timer;
  `scripts/adoptar-nodo-externo.sh` (fase tunnels) los instala con `put_heredoc` y comprueba el timer y la tabla.

**Marcha atrás.** De modo: repetir el desplegador con el otro `--modo` (o, en el nodo, drop-in
`MODE=count` + `systemctl daemon-reload` + `systemctl start nvx-spoof4.service`). ⚠️ Con la
persistencia puesta, un `nvx-spoof4.py --mode count` a mano NO es marcha atrás: el timer vuelve a
aplicar el `MODE` del drop-in en ≤ 5 min. Total:
`despliega-spoof4.py --quitar`, o en el nodo
`systemctl disable --now nvx-spoof4.timer nvx-spoof4.service; python3 /usr/local/sbin/nvx-spoof4.py --remove`
(deja los ficheros, inertes). Tests: `python3 -m unittest tests.test_nvx_spoof4` y el de netns.

## Pruebas

`python3 base/snippets/test-spoof4-netns.py`: namespaces, sin root.
