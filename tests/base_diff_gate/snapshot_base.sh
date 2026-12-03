#!/bin/sh
# Copia de SOLO LECTURA de una base para la puerta diferencial (gate.py).
# Uso: snapshot_base.sh <b0|b1> <dir-del-snapshot>
# Lee: nft list ruleset, rutas v4/v6, nombres de interfaces y direcciones,
# /var/lib/base-nat/*, /etc/nftables.conf + nftables.d, tunnel-nodes.conf, el
# mapa de nginx, /etc/hosts, los módulos auxiliares y las claves NO secretas de
# /etc/default/base-nat (lista blanca: nada de FIREBASE_CREDENTIALS_FILE ni de
# FIREWALL_STORAGE_USER/HOST). No escribe nada en la base salvo un directorio
# temporal que borra. El resultado lleva datos de clientes: FUERA de git.
set -eu
b=$1; dst=$2/$b
mkdir -p "$dst"
ssh -o BatchMode=yes "$b" 'set -e; T=$(mktemp -d); cd $T
grep -E "^(MAIN_IPV4|MAIN_IPV6|FAILOVER_IPV4|FAILOVER_IPV6|SAMBA_PORT_BASE|RDP_PORT_BASE|VMID_MAX|INCLUDE_UDP_RDP|NFT_DNAT_FAMILY|NFT_DNAT_TABLE|NFT_DNAT_CHAIN|NFT_MANAGED_RULE_COMMENT_PREFIX|SYNC_PVE_NODES_ON_BOOT|WAIT_FOR_IPS_SEC|STATE_FILE|PVE_NODES_STATE_FILE|PVE_NGINX_MAP_FILE|FIREWALL_REMOTE_PATH|FIREWALL_SCP_PORT|BASE_HOSTS|IDENT_PREFIX|TRANSIT_PREFIX|VM_V4_PREFIX|TUNNEL_IFACE_PREFIX|EGRESS_POOL_CIDRS|BASE_IPV6_POLICY_ENABLED|BASE_SMB_POLICY_ENABLED|EGRESS_DEDICATED_CIDRS)=" /etc/default/base-nat > base-nat.env
mkdir state etc; cp -a /var/lib/base-nat/. state/; rm -f state/*.bak-* state/pve_nodes.json.bak*
nft list ruleset > ruleset.nft
ip -4 route show table all > routes4.txt; ip -6 route show table all > routes6.txt
ip -o link show | awk -F": " "{print \$2}" | cut -d@ -f1 > links.txt
ip -o -4 addr show > addr4.txt; ip -o -6 addr show > addr6.txt
cp -a /etc/nftables.conf etc/ 2>/dev/null || true; mkdir -p etc/nftables.d etc/neuravps etc/nginx
cp -a /etc/nftables.d/. etc/nftables.d/ 2>/dev/null || true
cp -a /etc/neuravps/tunnel-nodes.conf etc/neuravps/ 2>/dev/null || true
cp -a /etc/nginx/conf.d/pve-proxy-backends.map.conf etc/nginx/ 2>/dev/null || true; cp /etc/hosts etc/hosts
cp /usr/local/sbin/base_ipv6_policy.py /usr/local/sbin/base_smb_policy.py .
md5sum /usr/local/sbin/sync-base-nat.py > deployed.md5
tar czf - .; cd /; rm -rf $T' | tar xzf - -C "$dst"
chmod -R go-rwx "$dst"
if grep -rliE "BEGIN [A-Z ]*PRIVATE KEY|password=|secret=|token=" "$dst" --exclude=base_smb_policy.py; then
  echo "ATENCION: posible secreto en el snapshot; revisalo antes de usarlo" >&2; exit 1
fi
echo "$b: $(du -sh "$dst" | cut -f1), desplegado: $(cut -d' ' -f1 "$dst/deployed.md5")"
