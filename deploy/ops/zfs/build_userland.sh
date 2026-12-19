#!/bin/bash
# OpenZFS userland matching the running kernel's zfs.ko (2.4.1, from linux-modules-7.0.0-*-aws on
# noble): noble's zfsutils-linux is 2.2.2, and OpenZFS does not support tools and module of
# different releases. Builds the user parts only (--with-config=user: no kernel module, no
# Ubuntu import units), installs under /usr/local (zpool, zfs, zdb), checks the tools report the
# module's version. Run as the deploy user with sudo for apt and install; low CPU and IO priority.
set -euo pipefail
VER=2.4.1
SHA256=${ZFS_TARBALL_SHA256:?set ZFS_TARBALL_SHA256 to the release page sha256 of zfs-${VER}.tar.gz}
WORK=/data/scratch/zfs-build-${VER}; mkdir -p "$WORK"; cd "$WORK"
kmod=$(cat /sys/module/zfs/version 2>/dev/null || modinfo -F version zfs)
case "$kmod" in ${VER}*) ;; *) echo "kernel module is $kmod, not ${VER}: stop" >&2; exit 2;; esac
sudo -n apt-get install -y --no-install-recommends build-essential autoconf automake libtool \
  gawk uuid-dev libblkid-dev libudev-dev libssl-dev zlib1g-dev libaio-dev libattr1-dev \
  libelf-dev libtirpc-dev python3-dev libffi-dev pkg-config
[ -f zfs-${VER}.tar.gz ] || curl -fsSLO "https://github.com/openzfs/zfs/releases/download/zfs-${VER}/zfs-${VER}.tar.gz"
echo "${SHA256}  zfs-${VER}.tar.gz" | sha256sum -c -
rm -rf zfs-${VER}; tar xzf zfs-${VER}.tar.gz; cd zfs-${VER}
nice -n 19 ionice -c3 ./configure --with-config=user --prefix=/usr/local --sysconfdir=/etc \
  --with-udevdir=/usr/local/lib/udev --with-systemdunitdir=/usr/local/lib/systemd/system-zfs-unused \
  --disable-pyzfs >/dev/null
nice -n 19 ionice -c3 make -j4 >/dev/null
sudo -n make install >/dev/null
sudo -n ldconfig
sudo -n /usr/local/sbin/zfs version
