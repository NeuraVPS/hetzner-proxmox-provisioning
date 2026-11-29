# sshd de las BASES: que los bots no nos corten (nvx-sshguard)

Estado: **activo en b0 (0000000-BASE) y b1 (0000001-BASE) desde el 29/11/2026**.

## El problema

El sshd de cada BASE escucha en `0.0.0.0:22` / `[::]:22` y recibe dos tipos de
conexión:

- **las nuestras**: Cloud Functions (unos 20.000 logins a la semana por base, por
  el salto función → BASE → nodo), el host de operador `devel` (agentes, vigías,
  `run_remotes`, scripts de operador) y la otra base (sweepguard-peer y otros);
- **bots de fuerza bruta**: unos 6.500 intentos sin autenticar al día en b0.

`MaxStartups` es un contador **global** de conexiones a medio autenticar. Con el
valor por defecto `10:30:100` y `LoginGraceTime 120`, una ráfaga de bots basta
para que el sshd empiece a tirar conexiones nuevas al azar, también las nuestras.
El cliente ve `kex_exchange_identification: read: Connection reset by peer` /
rc=255. El 29/11 había en b0 273 «drop connection … Maxstartups» en 24 h, 13 de
ellos contra conexiones nuestras, y el vigía de Kademar dio falsas alarmas de
«Kademar inalcanzable» a las 10:30Z y a las 10:45Z. Durante el propio despliegue,
5 intentos seguidos de conectar a b0 desde `devel` acabaron en reset.

Segunda causa: el snippet `50-neuravps-maxstartups.conf`
(`MaxStartups 60:30:200`), puesto en junio, **se perdió al cambiar a las bases
ECC el 05/09**, porque no se ejecutó el paso 1b de `base_setup.sh`. Las dos bases
ECC funcionaban con los valores por defecto.

## Diseño (dos capas)

### 1. nftables: tabla `inet nvx_sshguard`

Ficheros: `base/sshguard/nvx-sshguard.nft`, `base/sshguard/nvx-sshguard.sh` y
`base/sshguard/nvx-sshguard.service`.

- Hook `input`, prioridad `filter - 10`. Solo afecta a conexiones **nuevas** al
  sshd **local** (`tcp dport 22 ct state new`). El SSH de los clientes
  (`base:30000+vmid` → invitado:22) es DNAT, va por `forward` y no pasa por esta
  tabla.
- **Fuentes confiables, sin límite** (`trusted4` / `trusted6`): son las que
  aparecen en «Accepted publickey» durante 7 días en las dos bases:

  | Fuente | v4 | v6 |
  |---|---|---|
  | devel | 188.40.215.246 | 2a01:4f8:2240:1d48::/64 |
  | b0 | 116.202.118.221 | 2a01:4f8:2b01:124::/64 |
  | b1 | 95.216.102.179 | 2a01:4f9:2a:2d56::/64 |
  | Cloud Functions (salida de Google) | — | 2600:1900:0::/48 |

  En 7 días ningún nodo de la flota (Kademar incluido) inició sesión por SSH en
  una base: el sentido es siempre base → nodo. Por eso los nodos no están en la
  lista.
- **Entradas locales fuera de git**: `/etc/nvx/sshguard-trusted.local`, con una
  IP o un CIDR por línea. Aquí va, por ejemplo, la red del operador. Si una línea
  no valida, la tabla se carga sin las entradas locales y se avisa en el journal
  de `nvx-sshguard`: falla abierto.
- **El resto**:
  - más de 6 conexiones nuevas por minuto desde la misma IP v4 o el mismo /64 v6
    → `drop`;
  - tope **global** de 20 por minuto (ráfaga de 20) para todo lo no confiable
    → `drop`.

  Con `LoginGraceTime 30`, los bots no pueden tener más de unas 30 conexiones a
  medio autenticar a la vez, por debajo del primer umbral de `MaxStartups` (60).
  Así el sshd no llega a tirar conexiones al azar. Un SYN descartado por nft se
  reintenta solo (a 1 s, 3 s, 7 s…): para una persona fuera de la lista es un
  retraso, no un corte. El sshd, en cambio, contesta con un reset.
- **Nunca acepta nada que antes no se aceptara.** En nft, un `accept` dentro de
  esta cadena base solo termina esta cadena, y `inet filter input` sigue
  decidiendo después. Lo único que añade la tabla son `drop` a fuentes no
  confiables.
- **Persistencia**: se usa el mismo patrón que `nvx-mss`. La unidad oneshot
  lleva `After=nftables.service` y `PartOf=nftables.service`, sin `Requires=` ni
  `Wants=`. `/etc/nftables.conf` empieza con `flush ruleset`, así que la tabla
  **no** va en ese fichero: la carga la unidad después, y si alguien reinicia
  nftables, la unidad se reinicia detrás. `ReloadPropagatedFrom=` cubre además
  `systemctl reload nftables`, que también hace `flush ruleset`. La carga
  (`ExecStart` y `ExecReload`) es una sola transacción (crear vacía + borrar +
  crear), sin ventana sin tabla; para recargar a mano, `systemctl reload
  nvx-sshguard` (un `restart` pasa por `ExecStop` y deja un instante sin tabla,
  lo que falla abierto).

### 2. sshd: `base/snippets/50-neuravps-maxstartups.conf`

```
MaxStartups 60:30:200
MaxSessions 30
LoginGraceTime 30
PerSourcePenaltyExemptList <las mismas fuentes confiables>
```

OpenSSH 10 trae `PerSourcePenalties` activado por defecto: refusa una fuente
durante un tiempo tras fallos (`noauth`, `authfail`…). La lista de exención
impide que un script nuestro que falla nos deje fuera. **Hay que mantener esta
lista igual que `trusted4`/`trusted6`.**

fail2ban no está instalado, y sweepguard y rdpguard solo cubren los puertos de
las VMs (10000–39999, en `forward`), no el 22 de la base.

## Despliegue

Desde `devel`, una base cada vez (b1 primero; b0 es la que recibe la presión):

```bash
cd base/sshguard
./deploy-sshguard.sh b1 apply     # arma el hombre muerto (10 min) y luego instala
# verificar: ssh nuevo por v4 Y por v6 desde devel, desde la otra base,
# y «Accepted publickey» de 2600:1900:… (Cloud Functions) en el journal
./deploy-sshguard.sh b1 confirm   # desarma el hombre muerto
./deploy-sshguard.sh b1 status
```

El script usa **una sola conexión SSH multiplexada** (ControlMaster), con hasta
30 intentos de conexión inicial. Sin eso, en b0 bajo ráfaga cada `ssh`/`scp`
suelto recibía reset.

El hombre muerto es un timer transitorio de systemd en la base
(`nvx-sshguard-deadman`) que ejecuta
`/root/nvx-sshguard-backup-<ts>/rollback.sh`:

- deshabilita la unidad y borra la tabla;
- deja el snippet de sshd como estaba antes, o lo quita si no existía;
- hace `reload` de ssh, que no corta sesiones.

En una base nueva lo instala `base_setup.sh` (pasos 1b y 1c).

## Verificación

```bash
ssh b0 'journalctl -u ssh --since -24h -o cat | grep -c -i maxstartups'   # ≈ 0
ssh b0 'nft list chain inet nvx_sshguard ssh_new'                          # contadores
# ¿Alguien nuestro inicia sesión desde fuera de la lista? (debe salir vacío)
ssh b0 'journalctl -u ssh --since -7d -o cat | grep "^Accepted" | awk "{print \$6}" | sort -u' \
  | grep -v -E '^(188\.40\.215\.246|116\.202\.118\.221|95\.216\.102\.179|2a01:4f8:2240:1d48:|2a01:4f8:2b01:124:|2a01:4f9:2a:2d56:|2600:1900:0:)'
```

Si las Cloud Functions empezaran a salir por otro rango, el último comando lo
mostraría. Mientras no estén en la lista, quedan en el cubo limitado: con
ráfagas sufrirían retrasos de SYN, pero no resets. La solución es añadir el
rango a la lista: en el `.nft` y en el snippet de sshd si es permanente, o en
`.local` si es provisional.

Medido el 29/11, nada más aplicar: en b0, 0 «Maxstartups» desde el cambio y
30/30 conexiones nuevas desde `devel` (20 por v4 y 10 por v6). Antes, en la
misma ráfaga, 5 de 5 intentos acabaron en reset.

## Marcha atrás

```bash
./deploy-sshguard.sh b0 rollback        # deshace con el backup del último apply
# o a mano en la base:
systemctl disable --now nvx-sshguard    # ExecStop borra la tabla
# y restaurar el snippet anterior desde /root/nvx-sshguard-backup-<ts>/ (o quitarlo)
sshd -t && systemctl reload ssh
```

Para quitar solo el límite global sin tocar el resto, comentar la línea
`limit rate over 20/minute` en `/etc/nvx/sshguard.nft` y ejecutar
`systemctl reload nvx-sshguard`.
