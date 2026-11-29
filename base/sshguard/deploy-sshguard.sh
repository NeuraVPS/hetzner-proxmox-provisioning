#!/usr/bin/env bash
# Despliega nvx-sshguard + el snippet de sshd en UNA base, con hombre muerto.
# Se ejecuta desde el host de operador (devel), con los alias SSH b0/b1.
#
#   ./deploy-sshguard.sh b1 apply     # instala y arma la restauración a 10 min
#   (verificar: ssh nuevo por v4 Y por v6 desde devel, y desde la otra base)
#   ./deploy-sshguard.sh b1 confirm   # desarma el hombre muerto
#   ./deploy-sshguard.sh b1 rollback  # deshace YA (mismo script que el hombre muerto)
#   ./deploy-sshguard.sh b1 status
#
# El hombre muerto es un timer transitorio de systemd en la base
# (nvx-sshguard-deadman) que ejecuta /root/nvx-sshguard-backup-<ts>/rollback.sh:
# para y deshabilita la unidad, borra la tabla y deja el snippet de sshd como
# estaba (o lo quita si no existía) y recarga ssh. `reload` no corta sesiones.
# Una base cada vez. La otra base no se toca.
set -euo pipefail
BASE=${1:?uso: $0 <b0|b1> <apply|confirm|rollback|status>}
ACTION=${2:?uso: $0 <b0|b1> <apply|confirm|rollback|status>}
HERE=$(cd "$(dirname "$0")" && pwd)
SNIP="$HERE/../snippets/50-neuravps-maxstartups.conf"
DEADMAN_MIN=${DEADMAN_MIN:-10}
# Una sola conexión multiplexada para todo el despliegue: con la base bajo
# ráfaga de bots (b0, 29/11) casi cada handshake nuevo recibía «Connection
# reset» por MaxStartups; una vez dentro, el resto va por el mismo canal.
CTL=(-o ControlMaster=auto -o "ControlPath=/tmp/nvx-sshguard-%r@%h:%p" -o ControlPersist=20m)
SSH=(ssh -o ConnectTimeout=15 "${CTL[@]}")
for i in $(seq 1 30); do
  "${SSH[@]}" "$BASE" true 2>/dev/null && break
  [ "$i" = 30 ] && { echo "no consigo conectar a $BASE tras 30 intentos" >&2; exit 1; }
  sleep 2
done

case "$ACTION" in
apply)
  STAGE=/root/nvx-sshguard-stage
  "${SSH[@]}" "$BASE" "rm -rf $STAGE && mkdir -p $STAGE"
  scp -q -o ConnectTimeout=15 "${CTL[@]}" "$HERE/nvx-sshguard.nft" "$HERE/nvx-sshguard.sh" \
      "$HERE/nvx-sshguard.service" "$SNIP" "$BASE:$STAGE/"
  "${SSH[@]}" "$BASE" DEADMAN_MIN="$DEADMAN_MIN" bash -s <<'REMOTE'
set -euo pipefail
STAGE=/root/nvx-sshguard-stage
TS=$(date -u +%Y%m%d-%H%M%S)
BK=/root/nvx-sshguard-backup-$TS
SNIPDST=/etc/ssh/sshd_config.d/50-neuravps-maxstartups.conf
# Un segundo apply sin confirm tomaría como «previo» el estado ya cambiado y el
# hombre muerto dejaría de restaurar el original: se rechaza.
if systemctl is-active --quiet nvx-sshguard-deadman.timer; then
  echo "ya hay un hombre muerto armado en $(hostname): confirm o rollback antes" >&2; exit 1
fi
mkdir -p "$BK"
[ -f "$SNIPDST" ] && cp -a "$SNIPDST" "$BK/snippet.prev" || true
systemctl is-enabled nvx-sshguard.service >/dev/null 2>&1 && touch "$BK/unit-was-enabled" || true
nft list table inet nvx_sshguard >/dev/null 2>&1 && nft list table inet nvx_sshguard > "$BK/table.prev" || true
cat > "$BK/rollback.sh" <<RB
#!/bin/sh
# Restaura el estado previo al despliegue de nvx-sshguard del $TS.
if [ -f "$BK/unit-was-enabled" ]; then :; else
  systemctl disable --now nvx-sshguard.service 2>/dev/null
  nft delete table inet nvx_sshguard 2>/dev/null
fi
if [ -f "$BK/table.prev" ]; then
  { echo "table inet nvx_sshguard {}"; echo "delete table inet nvx_sshguard"; cat "$BK/table.prev"; } | nft -f -
fi
if [ -f "$BK/snippet.prev" ]; then cp -a "$BK/snippet.prev" "$SNIPDST"; else rm -f "$SNIPDST"; fi
sshd -t && systemctl reload ssh
logger -t nvx-sshguard "rollback ejecutado desde $BK"
echo "rollback hecho ($BK)"
RB
chmod +x "$BK/rollback.sh"
# Hombre muerto ANTES de cambiar nada.
systemctl reset-failed nvx-sshguard-deadman.service nvx-sshguard-deadman.timer 2>/dev/null || true
systemd-run --quiet --unit=nvx-sshguard-deadman --on-active="${DEADMAN_MIN}min" "$BK/rollback.sh"
echo "hombre muerto armado: $BK/rollback.sh en ${DEADMAN_MIN} min"
# 1) sshd: validar con el snippet nuevo antes de recargar.
install -m 0644 "$STAGE/50-neuravps-maxstartups.conf" "$SNIPDST.new"
mv "$SNIPDST.new" "$SNIPDST"
if ! sshd -t; then
  echo "sshd -t FALLA: restauro el snippet previo"; "$BK/rollback.sh"; exit 1
fi
systemctl reload ssh
# 2) nft
mkdir -p /etc/nvx
install -m 0644 "$STAGE/nvx-sshguard.nft" /etc/nvx/sshguard.nft
install -m 0755 "$STAGE/nvx-sshguard.sh" /usr/local/sbin/nvx-sshguard.sh
install -m 0644 "$STAGE/nvx-sshguard.service" /etc/systemd/system/nvx-sshguard.service
[ -f /etc/nvx/sshguard-trusted.local ] || printf '%s\n' \
  "# Fuentes SSH confiables propias de esta base, FUERA de git (una IP/CIDR por línea)." \
  "# Las carga nvx-sshguard.sh en trusted4/trusted6. Recargar: systemctl reload nvx-sshguard" \
  > /etc/nvx/sshguard-trusted.local
systemctl daemon-reload
systemctl enable nvx-sshguard.service >/dev/null 2>&1
systemctl reload-or-restart nvx-sshguard.service
systemctl --no-pager --lines=3 status nvx-sshguard.service | sed -n 1,6p
sshd -T | grep -i -E "^(maxstartups|logingracetime|maxsessions) "
nft list chain inet nvx_sshguard ssh_new
REMOTE
  echo
  echo ">> verifica AHORA desde devel (v4 y v6) y desde la otra base; luego: $0 $BASE confirm"
  ;;
confirm)
  "${SSH[@]}" "$BASE" 'set -e
    systemctl is-active --quiet nvx-sshguard-deadman.timer || { echo "NO hay hombre muerto armado en $(hostname) (¿ya disparó?): revisa con status" >&2; exit 1; }
    systemctl is-active --quiet nvx-sshguard.service || { echo "nvx-sshguard NO está activo en $(hostname): no desarmo" >&2; exit 1; }
    nft list table inet nvx_sshguard >/dev/null
    systemctl stop nvx-sshguard-deadman.timer
    echo "hombre muerto desarmado en $(hostname)"'
  ;;
rollback)
  "${SSH[@]}" "$BASE" 'BK=$(ls -1dt /root/nvx-sshguard-backup-* | head -1); systemctl stop nvx-sshguard-deadman.timer 2>/dev/null; "$BK/rollback.sh"'
  ;;
status)
  "${SSH[@]}" "$BASE" 'hostname; systemctl is-active nvx-sshguard.service; systemctl list-timers --all | grep nvx-sshguard-deadman || echo "sin hombre muerto"; sshd -T | grep -i -E "^(maxstartups|logingracetime|maxsessions) "; nft list chain inet nvx_sshguard ssh_new 2>/dev/null; echo "Maxstartups 1h: $(journalctl -u ssh --since -1h -o cat | grep -c -i maxstartups)"'
  ;;
*) echo "acción desconocida: $ACTION" >&2; exit 2 ;;
esac
