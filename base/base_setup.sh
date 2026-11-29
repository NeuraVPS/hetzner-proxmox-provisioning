# BASE bootstrap for dynamic forwarding sync (Jool + static nftables already persistent)
#
# Cold-host runbook: adapt the b0 example addresses/region and provision secrets
# before executing. Never rerun this on a BASE carrying customer traffic: the
# initial nftables restart replaces its ruleset. Complete installation order,
# b0/b1 values and pre-cutover gates: docs/egress-pools-base-bootstrap.md.
#
# Assumptions:
# - Base topology is already installed and persistent:
#   - jool-nat46.service builds netns/Jool plumbing
#   - /etc/nftables.conf contains static/global rules from docs/netns-jool-nat46-nat66-guide.md
# - This setup only installs runtime sync services that:
#   - reconcile dynamic VM forwardings in `ip6 nat prerouting` from Firestore
#   - keep nginx proxmox_nodes map + firewall sync commands

# Set to the reviewed commit SHA when building a replacement BASE, so all
# downloaded runtime files come from the same revision as this runbook.
PROVISIONING_REF="${PROVISIONING_REF:-master}"
PROVISIONING_RAW="https://raw.githubusercontent.com/NeuraVPS/hetzner-proxmox-provisioning/${PROVISIONING_REF}"

# 0) Interfaces example — current German b0 ECC (2026-09-05).
# Per-base values: main IPs change; bind ALL failover VIPs with
# preferred_lft 0 (deprecated => never chosen as source) so a failover
# swing needs no config change on the base.

### Hetzner Online GmbH installimage

# source /etc/network/interfaces.d/*

# auto lo
# iface lo inet loopback
# iface lo inet6 loopback

# auto enp2s0
# iface enp2s0 inet static
#   address 116.202.118.221
#   netmask 255.255.255.192
#   gateway 116.202.118.193
#   up route add -net 116.202.118.192 netmask 255.255.255.192 gw 116.202.118.193 dev enp2s0
#   # failover FSN (sqx-fsn)
#   up ip addr add 94.130.3.118/32 dev enp2s0 preferred_lft 0
#   down ip addr del 94.130.3.118/32 dev enp2s0
#   # failover HEL (sqx-hel)
#   up ip addr add 77.42.49.79/32 dev enp2s0 preferred_lft 0
#   down ip addr del 77.42.49.79/32 dev enp2s0

# iface enp2s0 inet6 static
#   address 2a01:4f8:2b01:124::2
#   netmask 64
#   gateway fe80::1
#   # failover FSN v6
#   up ip addr add 2a01:4f8:fff2:95::2/64 dev enp2s0 preferred_lft 0
#   down ip addr del 2a01:4f8:fff2:95::2/64 dev enp2s0
#   # failover HEL v6
#   up ip addr add 2a01:4f9:fff1:5f::2/64 dev enp2s0 preferred_lft 0
#   down ip addr del 2a01:4f9:fff1:5f::2/64 dev enp2s0

# 1) Install runtime dependencies.
BASE_RUNTIME_PACKAGES=(
  nftables nginx libnginx-mod-http-js python3 python3-pip curl
  ca-certificates certbot ethtool sshpass smbclient netcat-openbsd
  freerdp3-x11 xvfb imagemagick conntrack
)

# This script intentionally does not use a global `set -e`: several later
# reconciliation commands are best-effort. Package installation is different:
# continuing without these binaries leaves NAT diagnostics, SMB auth or RDP
# screenshots half-working while the rest of the BASE appears healthy.
if ! apt update || ! apt upgrade -y \
  || ! apt install -y "${BASE_RUNTIME_PACKAGES[@]}"; then
  echo "ERROR: BASE runtime dependency installation failed" >&2
  exit 1
fi

missing_packages=()
for package in "${BASE_RUNTIME_PACKAGES[@]}"; do
  if ! dpkg-query -W -f='${db:Status-Status}' "$package" 2>/dev/null \
    | grep -qx installed; then
    missing_packages+=("$package")
  fi
done
if ((${#missing_packages[@]})); then
  echo "ERROR: BASE runtime packages missing after apt install: ${missing_packages[*]}" >&2
  exit 1
fi
# Debian 13: the dpkg-owned `requests` blocks the dependency upgrade
# (uninstall-no-record-file) — --ignore-installed installs the tree into
# /usr/local without touching dpkg files.
pip3 install --break-system-packages --ignore-installed firebase-admin

# 1b) sshd rate limits for fleet sweeps. node_health_check and run_remotes/*
# hop through this BASE with bursts of short SSH connections; the default
# MaxStartups 10:30:100 resets part of each burst (kex_exchange_identification).
curl -sSL "${PROVISIONING_RAW}/base/snippets/50-neuravps-maxstartups.conf" \
  -o /etc/ssh/sshd_config.d/50-neuravps-maxstartups.conf
sshd -t && systemctl reload ssh

# 1c) nvx-sshguard (2026-11-29): brute-force bots filled MaxStartups and reset
# OUR connections (Cloud Functions, devel, the peer base). Our sources pass
# without limit; the rest is rate-limited per source and globally. Keep the
# trusted lists in base/sshguard/nvx-sshguard.nft in sync with the sshd
# PerSourcePenaltyExemptList above. Host-local extra sources (e.g. the
# operator's home IP) go in /etc/nvx/sshguard-trusted.local, outside git.
# See base/docs/sshd-bots-maxstartups.md.
mkdir -p /etc/nvx
curl -fsSL "${PROVISIONING_RAW}/base/sshguard/nvx-sshguard.nft" -o /etc/nvx/sshguard.nft
curl -fsSL "${PROVISIONING_RAW}/base/sshguard/nvx-sshguard.sh" -o /usr/local/sbin/nvx-sshguard.sh
curl -fsSL "${PROVISIONING_RAW}/base/sshguard/nvx-sshguard.service" -o /etc/systemd/system/nvx-sshguard.service
chmod 0755 /usr/local/sbin/nvx-sshguard.sh
touch /etc/nvx/sshguard-trusted.local
systemctl daemon-reload
systemctl enable nvx-sshguard.service
# Started after nftables is up (step 4 of the bootstrap); safe to start now too:
# it only adds its own table and never accepts what inet filter would drop.
systemctl start nvx-sshguard.service || true

# 2) Runtime configuration for sync-base-nat.py.
cat >/etc/default/base-nat <<'EOF'
# Host addresses (used by boot checks only).
# Per-base values — this example is the German b0 ECC (2026-09-05).
MAIN_IPV4=116.202.118.221
MAIN_IPV6=2a01:4f8:2b01:124::2
FAILOVER_IPV4=94.130.3.118
FAILOVER_IPV6=2a01:4f8:fff2:95::2

# Port contract:
# SMB external port = SAMBA_PORT_BASE + proxmoxId -> VM 445 (TCP)
# RDP external port = RDP_PORT_BASE + proxmoxId -> VM 3389 (TCP/UDP)
# SSH external port = SSH_PORT_BASE + proxmoxId -> VM 22 (TCP)
SAMBA_PORT_BASE=10000
RDP_PORT_BASE=20000
SSH_PORT_BASE=30000
VMID_MAX=9999
INCLUDE_UDP_RDP=1

# Dynamic nft destination for managed forwarding entries.
NFT_DNAT_FAMILY=ip6
NFT_DNAT_TABLE=nat
NFT_DNAT_CHAIN=prerouting
NFT_MANAGED_RULE_COMMENT_PREFIX=sync-base-nat

# Boot behavior.
SYNC_PVE_NODES_ON_BOOT=auto
WAIT_FOR_IPS_SEC=120
# Routed outbound /26 blocks, prepared on both bases (no SNAT activation).
EGRESS_POOL_CIDRS="95.217.93.0/26 91.98.53.128/26"
# Stable guest identity and node transit networks. Without IDENT_PREFIX the
# reconciler deliberately disables per-VM IPv6 routes (legacy mode).
IDENT_PREFIX=2a01:4f9:c01f:e::/64
BASE_IPV6_POLICY_ENABLED=1
BASE_SMB_POLICY_ENABLED=1
BASE_POLICY_UPLINK=enp2s0
TRANSIT_PREFIX=2a01:4f9:c01f:e:ffff::/112
VM_V4_PREFIX=10.64.0.0/16

# Firebase + local state.
FIREBASE_CREDENTIALS_FILE=/etc/firebase-credentials.json
STATE_FILE=/var/lib/base-nat/state.json
PVE_NODES_STATE_FILE=/var/lib/base-nat/pve_nodes.json
PVE_NGINX_MAP_FILE=/etc/nginx/conf.d/pve-proxy-backends.map.conf

# Storage Box source for cluster.fw (used by: sync-base-nat.py sync nodes sync-firewall).
FIREWALL_STORAGE_USER=u560363
FIREWALL_STORAGE_HOST=u560363.your-storagebox.de
FIREWALL_REMOTE_PATH=/home/firewall/cluster.fw
FIREWALL_SCP_PORT=23

# Named base aliases (name=ipv6; '=' because b0/b00/b1 are valid IPv6
# hextets, so a colon would be ambiguous). Keep identical on every BASE.
# b0 = German ECC base, b1 = Helsinki ECC base.
BASE_HOSTS=b0=2a01:4f8:2b01:124::2,b1=2a01:4f9:2a:2d56::2
EOF

# 3) Install Firebase credentials before starting service.
# install -m 600 firebase-credentials.json /etc/firebase-credentials.json
if [ ! -s /etc/firebase-credentials.json ]; then
  echo "ERROR: install /etc/firebase-credentials.json before bootstrapping BASE sync" >&2
  exit 1
fi

# 4) Install runtime scripts from this repository.
curl -sSL "${PROVISIONING_RAW}/base/snippets/sync-base-nat.py" \
  -o /usr/local/sbin/sync-base-nat.py
curl -sSL "${PROVISIONING_RAW}/base/snippets/base-nat-boot.sh" \
  -o /usr/local/sbin/base-nat-boot.sh
curl -sSL "${PROVISIONING_RAW}/base/snippets/base-nat-boot.service" \
  -o /etc/systemd/system/base-nat-boot.service
chmod +x /usr/local/sbin/base-nat-boot.sh /usr/local/sbin/sync-base-nat.py

# 4a) nftables include file for persisted DNAT map elements.
# /etc/nftables.conf has `include "/etc/nftables.d/base-nat-elements.nft"`
# inside `table ip6 nat` (see docs/netns-jool-nat46-nat66-guide.md §7).
# nftables fails to load if the include target is missing, so create an
# empty file before the first reload. sync-base-nat.py rewrites it
# atomically on every reconcile.
mkdir -p /etc/nftables.d
[ -f /etc/nftables.d/base-nat-elements.nft ] || : > /etc/nftables.d/base-nat-elements.nft
# Igual para los elementos del corte de Internet por VM (`sin_internet*`, que
# puebla sync-base-nat desde `firewall.internetEnabled`). Va en fichero APARTE
# del anterior porque aquel se incluye ANTES de que `table inet filter` exista,
# y un `add element` sobre una tabla inexistente rompe la recarga entera.
# ⚠️ Si el fichero falta y el include esta en nftables.conf, nftables NO CARGA
# NADA: la base arrancaria sin cortafuegos y sin DNAT.
[ -f /etc/nftables.d/base-nat-sin-internet.nft ] || : > /etc/nftables.d/base-nat-sin-internet.nft
# Elementos de los pools de IPv4 de salida por VM (mapas `ip nat egress_*4`,
# los puebla sync-base-nat). Su include va con COMODIN, asi que la falta del
# fichero no rompe la carga; se crea igual para que no dependa de eso.
[ -f /etc/nftables.d/base-nat-egress-pools.nft ] || : > /etc/nftables.d/base-nat-egress-pools.nft

# Direct IPv6 policy is part of the BASE runtime, never the VM image/node.
for policy_script in base_ipv6_policy.py install-base-ipv6-policy.py base_smb_policy.py; do
  if ! curl -fsSL "${PROVISIONING_RAW}/base/snippets/${policy_script}" \
    -o "/usr/local/sbin/${policy_script}"; then
    echo "ERROR: cannot download ${policy_script}" >&2
    exit 1
  fi
done
# SMB starts as audit: no new cross-account blocking during bootstrap.
[ -f /etc/nftables.d/nvx-smb-policy.nft ] || : > /etc/nftables.d/nvx-smb-policy.nft
if ! grep -qF 'include "/etc/nftables.d/nvx-smb-policy.nft"' /etc/nftables.conf; then
  printf '\ninclude "/etc/nftables.d/nvx-smb-policy.nft"\n' >> /etc/nftables.conf
fi
if ! python3 /usr/local/sbin/install-base-ipv6-policy.py --apply; then
  echo "ERROR: direct IPv6 policy wiring failed" >&2
  exit 1
fi

# --- Instaladores que la base sirve a los invitados --------------------------
# Cada VM se bajaba su instalador de raw.githubusercontent.com al aprovisionarse
# y al reinstalarse. Con la conversion de salida, las 1876 VMs comparten las dos
# IPv4 de las bases, asi que el limite por IP de GitHub —que antes se repartia
# entre 227 IPs de nodo— pasa a caer entero sobre dos. Ya nos mordio: la
# instalacion de MT de la vm520 fallo con 429 el 2026-07-08.
#
# GitHub sigue siendo la fuente de verdad; lo que cambia es quien pregunta: la
# base refresca su copia UNA VEZ POR HORA y los invitados la piden a ella, sin
# salir a Internet y por IPv6 (que GitHub ni tiene).
#
# ⚠️ Sin esto, una base recien instalada sirve 404 a los invitados y TODA alta
# que caiga en su region falla en la instalacion del programa.
for f in nvx-installers.sh nvx-installers.service nvx-installers.timer; do
  case "$f" in
    *.sh) destino=/usr/local/sbin/$f ;;
    *)    destino=/etc/systemd/system/$f ;;
  esac
  curl -sSL "${PROVISIONING_RAW}/base/snippets/$f" -o "$destino"
done
chmod 755 /usr/local/sbin/nvx-installers.sh
systemctl daemon-reload
systemctl enable --now nvx-installers.timer
# Primera siembra inmediata: el timer no dispara hasta la hora en punto y una
# base nueva tiene que poder servir instaladores desde ya.
/usr/local/sbin/nvx-installers.sh || echo "AVISO: los instaladores no quedaron sembrados; revisar antes de aprovisionar en esta region"

# 4b) veth-host.service: tiny early-boot oneshot that creates the
# `veth-host` netdev pair before nftables.service loads. The flowtable
# in /etc/nftables.conf references this device; loading the ruleset
# before it exists fails the entire load. See guide §7.1 + §8.0.
curl -sSL "${PROVISIONING_RAW}/base/snippets/veth-host-setup.sh" \
  -o /usr/local/sbin/veth-host-setup.sh
curl -sSL "${PROVISIONING_RAW}/base/snippets/veth-host.service" \
  -o /etc/systemd/system/veth-host.service
chmod +x /usr/local/sbin/veth-host-setup.sh

# 4c) nftables.service drop-in: order after veth-host.service so the
# flowtable can resolve `devices = { enp*, veth-host }` on first try,
# and re-run sync after every (re)start so map elements are always
# populated. See guide §7.1.
mkdir -p /etc/systemd/system/nftables.service.d
curl -sSL "${PROVISIONING_RAW}/base/snippets/nftables-base-nat.conf" \
  -o /etc/systemd/system/nftables.service.d/10-base-nat.conf

# 5) Prepare the cold host's nftables runtime. Dynamic sync starts LAST, once
# tunnels, pool structure and the nginx node map prerequisites are installed.
# NOTE: /var/lib/base-nat MUST exist before (re)starting nftables — the
# drop-in's ReadWritePaths references it and the unit dies with
# status=226/NAMESPACE otherwise.
mkdir -p /var/lib/base-nat
systemctl daemon-reload
systemctl enable --now veth-host.service
systemctl restart nftables.service

# 5bis) Tuneles base<->nodo anclados a las VIPs de failover.
# Cada base levanta DOS tuneles por nodo, uno por VIP, los dos siempre en pie.
# Solo lleva trafico el de la VIP que esta base posee de verdad; el otro esta de
# reserva y se activa SOLO cuando la VIP se mueve, sin reconfigurar nada. Un
# unico juego NO vale: al moverse la VIP los paquetes llegan dirigidos a una VIP
# para la que no hay tunel con ese par (local, remoto) y se caen.
# Ver docs/egress-failover-e-ipv6-estable.md §15 y §17.
curl -sSL "${PROVISIONING_RAW}/base/snippets/neuravps-base-tunnels.sh" \
  -o /usr/local/sbin/neuravps-base-tunnels.sh
chmod 755 /usr/local/sbin/neuravps-base-tunnels.sh
curl -sSL "${PROVISIONING_RAW}/base/snippets/neuravps-base-tunnels.service" \
  -o /etc/systemd/system/neuravps-base-tunnels.service
curl -sSL "${PROVISIONING_RAW}/base/snippets/zz-neuravps-rpfilter.conf" \
  -o /etc/sysctl.d/zz-neuravps-rpfilter.conf
sysctl -p /etc/sysctl.d/zz-neuravps-rpfilter.conf

# HOME_REGION = la region cuya VIP posee esta base en operacion normal.
# ⚠️ Es lo unico que distingue una base de la otra aqui: fsn en b0, hel en b1.
mkdir -p /etc/neuravps
cat > /etc/default/neuravps-base-tunnels <<'EOF'
HOME_REGION=fsn
TRANSIT_BASE=2a01:4f9:c01f:e:ffff::
VIP_FSN=2a01:4f8:fff2:95::2
VIP_HEL=2a01:4f9:fff1:5f::2
NODES_FILE=/etc/neuravps/tunnel-nodes.conf
EOF
# La tabla de nodos NO se siembra aqui: la genera sync-base-nat.py desde
# Firestore en cada `sync nodes`, y relanza esta unidad cuando cambia. En el
# primer arranque el script no encuentra el fichero y sale sin hacer nada;
# el paso final siembra `sync nodes` ANTES de arrancar base-nat-boot. Ver
# snippets/tunnel-nodes.conf.example para el formato.

# TUNNEL_IFACE_PREFIX le dice a sync-base-nat.py por que tunel colgar las rutas
# por VM: tun-f en la base de Falkenstein, tun-h en la de Helsinki.
grep -q '^TUNNEL_IFACE_PREFIX=' /etc/default/base-nat \
  || echo 'TUNNEL_IFACE_PREFIX=tun-f' >> /etc/default/base-nat

# Antes que base-nat-boot: sus rutas por VM apuntan a estas interfaces.
systemctl daemon-reload
systemctl enable --now neuravps-base-tunnels.service

# Pools de IPv4 de salida por VM: estructura nft (mapas vacios = inerte). Una
# base NUEVA la necesita antes de recibir una VIP, o sus invitados saldrian por
# la IP principal aunque los pools esten encendidos. Idempotente; valida con
# `nft -c` antes de tocar nada. Ver docs/egress-pools-base-bootstrap.md.
if ! curl -fsSL "${PROVISIONING_RAW}/base/snippets/persist-egress-pools-nft.py" \
  -o /usr/local/sbin/persist-egress-pools-nft.py; then
  echo "ERROR: cannot download outbound pool installer" >&2
  exit 1
fi
chmod +x /usr/local/sbin/persist-egress-pools-nft.py
if ! python3 /usr/local/sbin/persist-egress-pools-nft.py --apply; then
  echo "ERROR: outbound pool structure failed; BASE is not ready for traffic" >&2
  exit 1
fi

# Manual sync examples (VM forwardings):
# /usr/local/sbin/sync-base-nat.py sync
# /usr/local/sbin/sync-base-nat.py sync 400
# /usr/local/sbin/sync-base-nat.py sync 400 2001:db8::1
# /usr/local/sbin/sync-base-nat.py sync 400 del

# Manual sync examples (PVE nodes map + firewall):
# /usr/local/sbin/sync-base-nat.py sync nodes
# /usr/local/sbin/sync-base-nat.py sync nodes add 0000009-EX44 2a01:4f9:...
# /usr/local/sbin/sync-base-nat.py sync nodes del 0000009-EX44
# /usr/local/sbin/sync-base-nat.py sync nodes sync-firewall

# =============================================================================
# BASE: PVE proxy (*.pve.neuravps.com) + set-ticket + Firestore proxmox_nodes
# =============================================================================
# Node firewalls must allow BASE -> Proxmox :8006.
# Backends are built from Firestore proxmox_nodes (document ID = server ID, field ip = public IPv6).

mkdir -p /var/www/letsencrypt /etc/nginx/njs /opt/pve-set-ticket

curl -sSL "${PROVISIONING_RAW}/base/snippets/pve-proxy-map.conf" \
  -o /etc/nginx/conf.d/pve-proxy-map.conf
curl -sSL "${PROVISIONING_RAW}/base/snippets/pve-proxy-backends.map.conf.example" \
  -o /etc/nginx/conf.d/pve-proxy-backends.map.conf
# Host desconocido -> neuravps.com. SIN esto nginx usa el PRIMER bloque como
# predeterminado, y cualquiera que entrase por la IP de la base --la que los
# invitados ven como su salida-- se encontraba el navegador de archivos.
curl -sSL "${PROVISIONING_RAW}/base/snippets/nginx-00-catchall.conf" \
  -o /etc/nginx/sites-available/00-catchall.conf
ln -sf /etc/nginx/sites-available/00-catchall.conf /etc/nginx/sites-enabled/00-catchall.conf

curl -sSL "${PROVISIONING_RAW}/base/snippets/neuravps-redirects.conf" \
  -o /etc/nginx/sites-available/neuravps-redirects.conf

ln -sf /etc/nginx/sites-available/neuravps-redirects.conf /etc/nginx/sites-enabled/neuravps-redirects.conf
rm -f /etc/nginx/sites-enabled/default

# Wildcard TLS (DNS-01): scripts/certbot-namecheap-dns-hooks.py
# See docs/pve-proxy-base-server-setup.md section 7.

# TLS: issue the 12-SAN dual-region cert via DNS-01 against the Hetzner
# Cloud API (token in /opt/letsencrypt/hetzner.env, chmod 600; hook =
# snippets/certbot-hetzner-dns-hooks.py; renewal is automatic via
# certbot.timer once issued — hooks are recorded in the renewal conf):
#   certbot certonly --manual --preferred-challenges dns \
#     --manual-auth-hook "/opt/letsencrypt/certbot-hetzner-dns-hooks.py auth" \
#     --manual-cleanup-hook "/opt/letsencrypt/certbot-hetzner-dns-hooks.py cleanup" \
#     --cert-name neuravps-dual \
#     -d "*.pve.neuravps.com" -d pve.neuravps.com \
#     -d "*.pve-hel.neuravps.com" -d pve-hel.neuravps.com \
#     -d "*.pve-fsn.neuravps.com" -d pve-fsn.neuravps.com \
#     -d sqx.neuravps.com -d trading.neuravps.com \
#     -d sqx-hel.neuravps.com -d trading-hel.neuravps.com \
#     -d sqx-fsn.neuravps.com -d trading-fsn.neuravps.com \
#     --non-interactive --agree-tos
# (Bootstrap alternative while the cert doesn't exist yet: clone
# /etc/letsencrypt from an existing BASE — compat names only.)
rsync -avz -e ssh root@b1.neuravps.com:/etc/letsencrypt/ /etc/letsencrypt/

# Dual-region names: extend BOTH the map regex in pve-proxy-map.conf
#   "~^([0-9]+-[^.]+)\\.pve(?:-hel|-fsn)?\\.neuravps\\.com$" $1;
# and the server_name lines in neuravps-redirects.conf
#   server_name *.pve.neuravps.com *.pve-hel.neuravps.com *.pve-fsn.neuravps.com;
#   server_name trading.neuravps.com sqx.neuravps.com trading-hel.neuravps.com sqx-hel.neuravps.com trading-fsn.neuravps.com sqx-fsn.neuravps.com;
# (as built on b0, 2026-07-04)

curl -sSL "${PROVISIONING_RAW}/base/snippets/pve-set-ticket.py" \
  -o /opt/pve-set-ticket/pve-set-ticket.py
chmod 755 /opt/pve-set-ticket/pve-set-ticket.py

tee /opt/pve-set-ticket/env << 'EOF'
PVE_REDEEM_SECRET=...
REDEEM_FUNCTION_URL=https://.../redeem_pve_ticket_token
EOF
chmod 600 /opt/pve-set-ticket/env

curl -sSL "${PROVISIONING_RAW}/base/snippets/pve-set-ticket.service" \
  -o /etc/systemd/system/pve-set-ticket.service
systemctl daemon-reload
systemctl enable --now pve-set-ticket

# Final seed, then boot-time dynamic sync. A fresh host has no tunnel-nodes.conf;
# sync nodes writes it and the nginx map, and only THEN can VM routes be built.
# The node sync intentionally tolerates a tunnel restart failure, so check the
# required input and restart the tunnel unit explicitly before declaring success.
if ! python3 /usr/local/sbin/sync-base-nat.py sync nodes \
  || [ ! -s /etc/neuravps/tunnel-nodes.conf ] \
  || ! systemctl restart neuravps-base-tunnels.service \
  || ! systemctl enable nftables.service jool-nat46.service nginx.service \
  || ! systemctl enable --now base-nat-boot.service; then
  echo "ERROR: BASE bootstrap incomplete; do not move VIPs or egress blocks here" >&2
  exit 1
fi

# Check the additional sweepguard, isolation and pre-cutover gates in the
# runbook before handing over traffic. These checks do not replace that gate.
systemctl status --no-pager jool-nat46.service base-nat-boot.service
nft -a list chain ip6 nat prerouting

# Re-sync nodes whenever proxmox_nodes changes (or run on-demand):
#   /usr/local/sbin/sync-base-nat.py sync nodes
