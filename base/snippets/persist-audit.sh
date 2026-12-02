#!/usr/bin/env bash
# ¿Sobrevive todo a un reinicio? Se ejecuta DENTRO de la maquina.
# Uso: persist_audit.sh <nodo|base>
KIND="$1"
ok() { printf "    %-38s %s\n" "$1" "$2"; }

echo "  [$KIND] $(hostname)"
if [ "$KIND" = nodo ]; then
  ok "neuravps-tunnels.service" "$(systemctl is-enabled neuravps-tunnels.service 2>&1)/$(systemctl is-active neuravps-tunnels.service 2>&1)"
  ok "neuravps-tunnel-probe.timer" "$(systemctl is-enabled neuravps-tunnel-probe.timer 2>&1)/$(systemctl is-active neuravps-tunnel-probe.timer 2>&1)"
  for f in /usr/local/sbin/neuravps-tunnels.sh /usr/local/sbin/neuravps-tunnel-select.sh \
           /usr/local/sbin/neuravps-tunnel-probe.sh /etc/default/neuravps-tunnels \
           /etc/sysctl.d/zz-neuravps-rpfilter.conf; do
    ok "$(basename "$f")" "$([ -s "$f" ] && echo presente || echo "❌ FALTA")"
  done
  ok "HOME_REGION" "$(. /etc/default/neuravps-tunnels; echo "$HOME_REGION (slot $SLOT)")"
  ok "10.64.255.1 en interfaces" "$(grep -c '10\.64\.255\.1' /etc/network/interfaces)"
  ok "fe80::1 en interfaces" "$(grep -c 'fe80::1/64 dev vmbr0' /etc/network/interfaces)"
  ok "MASQUERADE 10.64 en interfaces" "$(grep -c '10\.64\.0\.0/16' /etc/network/interfaces)"
  ok "proxy_arp persistido" "$(grep -rc 'proxy_arp' /etc/sysctl.d/ 2>/dev/null | grep -v ':0' | wc -l)"
  ok "VIPs en cluster.fw" "$(grep -cE 'fff2:95::/64|fff1:5f::/64' /etc/pve/firewall/cluster.fw)/2"
  ok "tuneles arriba" "$(ip -br link show type ip6gre | grep -c 'tun-\(fsn\|hel\).*UP')/2"
else
  ok "neuravps-base-tunnels.service" "$(systemctl is-enabled neuravps-base-tunnels.service 2>&1)/$(systemctl is-active neuravps-base-tunnels.service 2>&1)"
  for f in /usr/local/sbin/neuravps-base-tunnels.sh /etc/default/neuravps-base-tunnels \
           /etc/neuravps/tunnel-nodes.conf /etc/sysctl.d/zz-neuravps-rpfilter.conf; do
    ok "$(basename "$f")" "$([ -s "$f" ] && echo presente || echo "❌ FALTA")"
  done
  ok "HOME_REGION" "$(. /etc/default/neuravps-base-tunnels; echo "$HOME_REGION")"
  ok "TUNNEL_IFACE_PREFIX" "$(grep '^TUNNEL_IFACE_PREFIX=' /etc/default/base-nat | cut -d= -f2)"
  ok "IDENT/TRANSIT/VM_V4 en base-nat" "$(grep -cE '^(IDENT_PREFIX|TRANSIT_PREFIX|VM_V4_PREFIX)=' /etc/default/base-nat)/3"
  ok "canonicas por VIP en nftables.conf" "$(grep -c 'oifname \"tun-[fh]p\*\"' /etc/nftables.conf)/2"
  ok "snat v4 10.64/10.65 en conf" "$(grep -cE 'ip saddr 10\.6[45]\..*snat to' /etc/nftables.conf)/2"
  # Pools de IPv4 de salida por VM: el salto tiene que estar en vivo Y en el
  # fichero (o un reinicio los apaga en silencio), y los elementos del fichero
  # tienen que coincidir con los vivos (o un reinicio los deja viejos hasta el
  # primer sync). Estructura ausente en los dos = pools no instalados, no fallo.
  ok "pools salida: salto vivo/fichero" "$(nft list chain ip nat postrouting 2>/dev/null | grep -c 'jump egress_pools')/$(grep -c 'jump egress_pools' /etc/nftables.conf)"
  ok "pools salida: include en conf" "$(grep -c 'base-nat-egress-pools\*\.nft' /etc/nftables.conf)/1"
  for policy in base-ipv6-policy nvx-smb-policy; do
    ok "$policy include" "$(grep -cF "include \"/etc/nftables.d/$policy.nft\"" /etc/nftables.conf)/1"
    ok "$policy persistido" "$([ -s "/etc/nftables.d/$policy.nft" ] && echo presente || echo ausente)"
  done
  ok "IPv6 tabla activa" "$(nft list table inet neura_ipv6 >/dev/null 2>&1 && echo presente || echo ausente)"
  ok "SMB tabla activa" "$(nft list table inet nvx_smb_policy >/dev/null 2>&1 && echo presente || echo ausente)"
  ok "IPv6 bandera" "$(grep '^BASE_IPV6_POLICY_ENABLED=' /etc/default/base-nat)"
  ok "SMB bandera" "$(grep '^BASE_SMB_POLICY_ENABLED=' /etc/default/base-nat)"
  ok "pools salida: elementos vivo/fichero" "$( (nft list map ip nat egress_hel4; nft list map ip nat egress_fsn4) 2>/dev/null | grep -oE '[0-9.]+ : [0-9.]+' | wc -l)/$(grep -c '^add element' /etc/nftables.d/base-nat-egress-pools.nft 2>/dev/null || true)"
  # IP dedicada MT: salto vivo Y en fichero (si no, un reinicio la apaga);
  # los elementos NO se persisten a proposito (arrancan vacios hasta el sync).
  ok "dedicada: salto vivo/fichero" "$(nft list chain ip nat postrouting 2>/dev/null | grep -c 'jump egress_dedicated')/$(grep -c 'jump egress_dedicated' /etc/nftables.conf)"
  ok "dedicada: elementos vivos" "$( (nft list map ip nat egress_ded_hel4; nft list map ip nat egress_ded_fsn4) 2>/dev/null | grep -oE '[0-9.]+ \. "[^"]+" : [0-9.]+' | wc -l)"
  ok "dedicada: mapas privada.tunel (vivo/fichero)" "$( (nft list map ip nat egress_ded_hel4; nft list map ip nat egress_ded_fsn4) 2>/dev/null | grep -c 'type ipv4_addr \. ifname : ipv4_addr')/$(grep -c 'type ipv4_addr \. ifname : ipv4_addr' /etc/nftables.conf) (2/2)"
  ded_cidrs="$(. /etc/default/base-nat 2>/dev/null; echo "${EGRESS_DEDICATED_CIDRS:-}")"; ded_bh=0; ded_n=0
  for c in $ded_cidrs; do ded_n=$((ded_n+1)); ip -4 route show type blackhole "$c" | grep -q . && ded_bh=$((ded_bh+1)); done
  ok "dedicada: rutas nulas (EGRESS_DEDICATED_CIDRS)" "$ded_bh/$ded_n"
  ok "dedicada: FORCE_OFF" "$(grep -c '^EGRESS_DEDICATED_FORCE_OFF=1' /etc/default/base-nat)"
  ok "gre_peers en conf" "$(grep -c 'set gre_peers' /etc/nftables.conf)/1"
  ok "forward de tuneles en conf" "$(grep -c 'tun-\*' /etc/nftables.conf)/3"
  ok "tuneles arriba" "$(ip -br link show type ip6gre | grep -c 'tun-[fh]p.*UP')/4"
fi
ok "rp_filter all/default" "$(sysctl -n net.ipv4.conf.all.rp_filter)/$(sysctl -n net.ipv4.conf.default.rp_filter)"
# El de arriba NO basta y por si solo enganya: el kernel usa el MAXIMO de all y
# de la interfaz, asi que `0/2` puede convivir con todos los tuneles a 2. El
# 2026-08-27 b1 recien reiniciada daba exactamente `0/2` — sano a la vista — con
# los 438 tuneles a 2, y perdio 162 s de salida a Internet en cuanto sostuvo la
# VIP de la otra region. Lo que hay que auditar es el valor EFECTIVO en los
# tuneles, que es el unico que decide si un failover deja a los invitados sin
# Internet.
ok "rp_filter en tuneles (0 = a 2)" "$(for i in $(ls /proc/sys/net/ipv4/conf/ | grep "^tun-"); do cat "/proc/sys/net/ipv4/conf/$i/rp_filter"; done | grep -vc "^0$")"
