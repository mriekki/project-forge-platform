#!/bin/sh
# Candidate Project-owned Compose gateway entrypoint, ordinary existing CA only.
# Setup explicitly initializes a fresh isolated CA separately; no trust install here.
set -eu
umask 077

refuse() {
    printf '%s\n' 'Local HTTPS CA material is absent or does not match the reviewed checkout; explicit recovery required.' >&2
    exit 78
}

# This is Caddy's actual data root, not a second certificate store.
data=${XDG_DATA_HOME:-}
case "$data" in /*) ;; *) refuse ;; esac
ca="$data/caddy/pki/authorities/local"
[ -d "$ca" ] && [ "$(readlink -f "$ca")" = "$ca" ] || refuse
for name in root.crt root.key intermediate.crt intermediate.key; do
    path="$ca/$name"
    [ -f "$path" ] && [ ! -L "$path" ] && [ -s "$path" ] || refuse
done
for name in root.key intermediate.key; do
    mode="$(stat -c %a "$ca/$name")" || refuse
    case "$mode" in 600|400) ;; *) refuse ;; esac
done

valid_digest() {
    [ "${#1}" -eq 64 ] || return 1
    case "$1" in *[!0-9a-f]*) return 1 ;; esac
}
root_expected=${PF_LOCAL_CA_ROOT_SHA256:-}
key_expected=${PF_LOCAL_CA_KEY_SHA256:-}
valid_digest "$root_expected" && valid_digest "$key_expected" || refuse
root_actual="$(sha256sum "$ca/root.crt")" || refuse
key_actual="$(sha256sum "$ca/root.key")" || refuse
[ "${root_actual%% *}" = "$root_expected" ] || refuse
[ "${key_actual%% *}" = "$key_expected" ] || refuse

# Do not pin the rotating intermediate to the original bytes. Preserve root
# identity, refuse absent private material, and let Caddy manage valid
# intermediate renewal under that root. Actual TLS readiness is separate.
# Generated Caddyfile must disable the admin API and automatic host trust.
exec caddy run --config /etc/caddy/Caddyfile --adapter caddyfile
