#!/bin/sh
# Runs once inside the VM to build the base image (see vmlib.build_base).
# Usage: sh guest-prep.sh <dsh-version>; expects /root/node.tar.xz.
set -eux
DSH_VERSION=$1
export DEBIAN_FRONTEND=noninteractive

apt-get update
apt-get install -y --no-install-recommends python3 curl ca-certificates xz-utils procps iproute2 sudo nginx caddy
# nginx and Caddy are the reverse proxies test_17a puts in front of the gateway; off until then.
systemctl disable --now nginx caddy
rm -f /etc/nginx/sites-enabled/default

# Node.js from the official tarball (Debian's packaged Node is too old for dsh),
# in /opt/node and deliberately not on PATH: mu-dsh must use the paths config.toml names.
install -d /opt/node
tar -xJf /root/node.tar.xz -C /opt/node --strip-components=1 --no-same-owner \
    --exclude='*/README.md' --exclude='*/LICENSE' --exclude='*/CHANGELOG.md'
rm -f /root/node.tar.xz
/opt/node/bin/node --version
! command -v node

# A pre-existing account: `mu-dsh user create` must refuse it and `user add`
# serves it. (alice and bob are created by `user create` during the tests.)
id carol >/dev/null 2>&1 || useradd --create-home --shell /bin/bash carol

# Warm npm's cache with the pinned dsh so each test run's install is quick.
install -d -m 0700 /var/opt/mu-dsh/cache
HOME=/root PATH=/opt/node/bin:$PATH /opt/node/bin/node /opt/node/bin/npm install --global --prefix /tmp/dsh-warm \
    --no-fund --no-audit --cache /var/opt/mu-dsh/cache/npm "@deepseek-ai/dsh@$DSH_VERSION"
rm -rf /tmp/dsh-warm

# Test boots carry no cloud-init seed; skip cloud-init entirely from now on.
touch /etc/cloud/cloud-init.disabled
apt-get clean
rm -rf /var/lib/apt/lists/*
sync
