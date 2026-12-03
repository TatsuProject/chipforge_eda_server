#!/usr/bin/env bash
# Run by `make start`: warns (never fails) when V2_ADMIN_TOKEN is empty in .env. Without a token anyone who can reach
# port 8080 can queue evaluations ahead of the validator's, read their results and cancel them. A token is never
# generated here: the validator's EDA_ADMIN_TOKEN must be the same value, and a token it does not know would stop it.
set -u
v=$(grep -E '^V2_ADMIN_TOKEN=' .env 2>/dev/null | tail -n 1 | cut -d= -f2-)
v=${v%\"}; v=${v#\"}; v=${v%\'}; v=${v#\'}
if [ -z "${V2_ADMIN_TOKEN:-$v}" ]; then
  cat >&2 <<'MSG'
!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!
WARNING: V2_ADMIN_TOKEN is empty in .env: this EDA server answers anyone who can reach port 8080
(queue evaluations ahead of your validator's, read results, cancel them).
Protect it:
  1. openssl rand -hex 32
  2. put the value in this folder's .env:      V2_ADMIN_TOKEN=<value>
  3. put the SAME value in the validator's .env: EDA_ADMIN_TOKEN=<value>   (neuron 1.0.12+)
  4. make start (here), then restart the validator
!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!
MSG
fi
exit 0
