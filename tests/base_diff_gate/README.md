# Puerta diferencial de las bases (`sync-base-nat.py`)

**Sin la puerta en verde no se despliega nada en las bases.** Compara la
versión DESPLEGADA (la que da `md5sum /usr/local/sbin/sync-base-nat.py` en b0 y
b1) con la NUEVA sobre el mismo snapshot real, y exige efectos idénticos salvo
la lista blanca de [`whitelist.py`](whitelist.py), aprobada por el coordinador.

## Qué compara

En cada paso, para las dos versiones:

- comandos que cambian algo: transacciones `nft` (normalizadas), `ip`
  route/link, `conntrack -D`, `systemctl`, `systemd-run`, `nginx`, `ssh`, `scp`;
- escrituras en Firestore;
- código de retorno;
- estado resultante: ruleset completo (incluidos `egress_hel4/fsn4`, DNAT y los
  mapas dedicados), rutas v4/v6 de todas las tablas, `/var/lib/base-nat/*`
  (`state.json`…), `/etc/nftables.d`, `/etc/nftables.conf`, `/etc/neuravps`,
  `/etc/nginx` y el almacén de Firestore.

Caminos (por base b0 y b1):

- `sync egress`;
- `sync <vmid>` para TODAS las VMs;
- `sync <vmid> --require-ipv6-policy` (firewall) para 300, con todas las
  categorías;
- `sync` (completo, también el de arranque);
- `sync policy --require-smb-policy`;
- `sync nodes` (flota);
- `sync <vmid> <ipv6>` (NAT64, 40);
- `sync <vmid> del` (40);
- `sync` y `sync egress` al final.

Variantes de config: la real de hoy, `config/egressDedicated` AUSENTE y
`enabled=false`.

`--synthetic` añade, sobre VMs reales, lo que producción no tiene hoy:

- VMs con solo un doc en borrado, o con el borrado fallido;
- un doc en borrado listado antes que el vivo;
- dos docs vivos para el mismo vmid;
- proxmoxId como texto;
- Internet cortado y RDP/SMB/SSH cerrados.

Cada paso parte del mismo estado prístino.

`--faults` añade fallos inyectados, también con pasos independientes:

- Firestore caído;
- falla la consulta textual;
- un doc en borrado antes que el vivo;
- el tipo de proxmoxId cambia entre consultas.

## Lista blanca (aprobada por el coordinador, 02/12)

- **Variantes normales:** ninguna excepción (`RULES` vacía).
- **Fallos y categorías sintéticas que cambian por diseño:** tres reglas, y cada
  paso se juzga por sus propios cambios desde el mismo estado:
  - **W1 «pendiente»:** la nueva devuelve 75.
  - **W2 «conserva la red»:** la nueva no quita ni añade nada que la vieja no
    quitara o añadiera.
  - **W3 «la vieja falla a medias, la nueva conserva»:** vieja rc ≠ 0 tras tocar
    el kernel; nueva rc 0 sin tocar nada.

Hay caminos que **confirman un cambio pedido** (`confirms_change`):

- `sync <vmid> --require-ipv6-policy`, que es el disparador de firewall e
  Internet;
- `sync policy [--require-smb-policy]`;
- cualquier otro `--require-*`;
- la forma con flags explícitos (`internet=0`…).

En ellos rc 0 tiene que significar «aplicado», así que se aplican dos reglas
más:

- **W3 nunca se admite.** La nueva debe devolver 75.
- **W2 con rc 0 nueva solo se admite si la nueva acaba en el mismo estado de
  kernel y de ficheros que la REFERENCIA.** La referencia es la versión
  desplegada ejecutada sobre el almacén limpio (sin el fallo inyectado ni el
  doc sintético), con los mismos pasos y desde el mismo estado prístino. Así,
  «0 sin tocar nada» solo vale cuando el estado correcto ya estaba aplicado. Si
  no hay referencia, nunca vale.

Por eso, `--synthetic` y `--faults` ejecutan también una secuencia `-ref` por
base y por fallo. El test que lo prueba es
[`tests/test_base_diff_gate_whitelist.py`](../test_base_diff_gate_whitelist.py).

## Sandbox (no toca nada real)

`unshare -rnmpf --mount-proc` crea varios namespaces:

- **de usuario:** root solo sobre nuestros ficheros;
- **de red VACÍO:** solo `lo` e interfaces dummy con los nombres de la base;
  `nft` e `ip` reales actúan ahí, y no hay salida a ninguna red;
- **de montajes:** `/etc`, `/var`, `/run` y `/sys` son los del sandbox;
- **de PIDs:** los hijos que deje un paso se esperan o se matan.

Además:

- `conntrack`, `systemctl`, `systemd-run`, `nginx`, `ssh` y `scp` son shims
  que registran la llamada.
- Firestore es el doble de [`fake_firebase/fakefs.py`](fake_firebase/fakefs.py):
  respeta las proyecciones de `select`, `where` con `==`, `in` y demás, los
  tipos (un int nunca es igual a un str, un bool nunca es igual a un int), las
  precondiciones `last_update_time` y las transacciones.
- Los sets con temporizadores del kernel (`bf_*`, `cust_*`, `src4`) se cargan
  vacíos. No los toca `sync-base-nat.py`, y la puerta lo comprueba antes de
  vaciarlos.

## Procedimiento

1. Snapshot (lectura, fuera de git):

   ```sh
   S=work/ip-dedicada-<fecha>/infra/snapshot-<fecha>
   tests/base_diff_gate/snapshot_base.sh b0 $S
   tests/base_diff_gate/snapshot_base.sh b1 $S
   GOOGLE_APPLICATION_CREDENTIALS=.../neuravps-service.json \
     .../functions/venv/bin/python tests/base_diff_gate/fs_snapshot.py $S/firestore
   ```

   Comprueba que `deployed.md5` es el mismo en b0 y b1 y que coincide con el
   `--old` que vas a usar: `git show <commit desplegado>:base/snippets/sync-base-nat.py`.
2. Puerta, unas 1,5 h con `--jobs 32`:

   ```sh
   .../functions/venv/bin/python tests/base_diff_gate/gate.py run --snapshot $S \
     --old /tmp/desplegado.py --new base/snippets/sync-base-nat.py \
     --out work/.../gate/run-<fecha>-<commit> --synthetic --faults --jobs 32
   ```

   Sale con 0 si está VERDE, 1 si está ROJA (`differences.json` lista cada
   diferencia y `summary.json` el resumen) y 2 si falla el arnés.
   Si el script nuevo no ha cambiado y solo cambia la lista blanca, basta
   `--variants "" --synthetic --faults` (~10 min).
3. Prueba de sensibilidad (una vez por cambio del arnés): con
   `--new` = la r4 (`969d73a`), que tenía la regresión r5 #1, la puerta debe
   salir ROJA en `sync egress` sintético.

Toda diferencia nueva es un hallazgo: o se corrige el código, o se justifica
una regla en `whitelist.py` y la aprueba el coordinador.
