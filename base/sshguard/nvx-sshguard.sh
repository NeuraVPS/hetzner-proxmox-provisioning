#!/usr/bin/env bash
# Carga (o recarga) la tabla inet nvx_sshguard en UNA transacción.
#   /etc/nvx/sshguard.nft            -> la tabla (del repo)
#   /etc/nvx/sshguard-trusted.local  -> opcional, fuera de git: una IP o CIDR
#                                       por línea (# comenta). Va a trusted4/6.
# Si el fichero local no valida, se carga SIN él y se avisa (falla abierto:
# nunca deja la base sin la tabla por una línea mal escrita, y nunca cierra
# nada que antes estuviera abierto: la tabla solo limita a no confiables).
set -euo pipefail
NFT=${NFT:-/etc/nvx/sshguard.nft}
LOCAL=${LOCAL:-/etc/nvx/sshguard-trusted.local}
TX=$(mktemp); trap 'rm -f "$TX" "$TX.l"' EXIT

local_elements() {
  [ -s "$LOCAL" ] || return 0
  sed -e 's/#.*//' "$LOCAL" | awk 'NF{print $1}' | while read -r a; do
    case "$a" in
      *:*) echo "add element inet nvx_sshguard trusted6 { $a }" ;;
      *)   echo "add element inet nvx_sshguard trusted4 { $a }" ;;
    esac
  done
}

build() { # $1 = con_local (1/0)
  echo "table inet nvx_sshguard {}"
  echo "delete table inet nvx_sshguard"
  cat "$NFT"
  [ "$1" = 1 ] && local_elements
  return 0
}

LOC=1
build 1 > "$TX"
if ! nft -c -f "$TX"; then
  echo "nvx-sshguard: AVISO: $LOCAL no valida; cargo sin entradas locales" >&2
  LOC=0; build 0 > "$TX"
  nft -c -f "$TX"
fi
nft -f "$TX"

[ "$LOC" = 1 ] && n=$(local_elements | wc -l) || n=0
echo "nvx-sshguard: tabla cargada ($n entradas locales)"
