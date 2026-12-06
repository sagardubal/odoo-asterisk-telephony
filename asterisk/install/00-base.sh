#!/bin/bash
# 00-base.sh - base tuning for a fresh Debian 12 host before or after the FreePBX installer. Idempotent.
# Usage (root): install/00-base.sh [--swap-gb N] [--vmware] [--help]
#   chrony with "makestep 1 -1": always step a large clock offset. Asterisk treats registrations as expired
#     when the clock jumps back; chrony stepping once after a VM resume must never be refused.
#   --vmware: open-vm-tools, and turn off the periodic host-to-guest time sync. VMware Tools copies the
#     host clock once at first start, which can step the guest back; chrony owns the clock.
#   swap file (default 2 GB), vm.swappiness=10, journald cap 300M/30 days, MariaDB buffer pool 1G.
set -euo pipefail
SWAP=2; VMW=0
while [ $# -gt 0 ]; do case $1 in
  --swap-gb) SWAP=$2; shift 2;; --vmware) VMW=1; shift;;
  -h|--help) sed -n 2,10p "$0"; exit 0;; *) echo "bad arg $1" >&2; exit 2;; esac; done
[ "$(id -u)" = 0 ] || { echo "run as root" >&2; exit 1; }
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq chrony fail2ban iptables sqlite3 rsync curl ca-certificates openssl >/dev/null
grep -q '^makestep 1 -1' /etc/chrony/chrony.conf || { sed -i '/^makestep/d' /etc/chrony/chrony.conf; echo 'makestep 1 -1' >> /etc/chrony/chrony.conf; }
systemctl enable --now chrony >/dev/null 2>&1; systemctl restart chrony
if [ "$VMW" = 1 ]; then
  apt-get install -y -qq open-vm-tools >/dev/null
  vmware-toolbox-cmd timesync disable || true
fi
if [ ! -e /swapfile ] && [ "$SWAP" -gt 0 ]; then
  fallocate -l "${SWAP}G" /swapfile && chmod 600 /swapfile && mkswap /swapfile >/dev/null && swapon /swapfile
  grep -q '^/swapfile' /etc/fstab || echo '/swapfile none swap sw 0 0' >> /etc/fstab
fi
echo 'vm.swappiness=10' > /etc/sysctl.d/90-pbx.conf; sysctl -q -p /etc/sysctl.d/90-pbx.conf
install -d /etc/systemd/journald.conf.d
printf '[Journal]\nSystemMaxUse=300M\nMaxRetentionSec=30day\n' > /etc/systemd/journald.conf.d/90-pbx.conf
systemctl restart systemd-journald
if [ -d /etc/mysql/mariadb.conf.d ]; then
  printf '[mysqld]\ninnodb_buffer_pool_size = 1G\nmax_connections = 100\ntmp_table_size = 64M\nmax_heap_table_size = 64M\n' > /etc/mysql/mariadb.conf.d/90-pbx.cnf
  echo "MariaDB tuning written; it applies at the next MariaDB restart (restart it when no call is active)."
fi
echo "base OK"
