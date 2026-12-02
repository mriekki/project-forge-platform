#!/usr/bin/env bash
# Byte-exact public mirror qualification for the independently qualified 4.36.7 archive.
set -euo pipefail
expected="8b7f3b1051581299220538931094ed23038cc873e1a450b107f7b079dfb17576"
test "$(npm --version)" = '10.9.9'
node -e 'const p=require("./package.json");const c=require("./assets/components.json");const a=require("./assets/generated/ASSEMBLY.json");const l=require("./package-lock.json");for(const x of [p,c,a,l])if(x.version!=="4.36.7")process.exit(2);if(l.packages[""].version!=="4.36.7")process.exit(2)'
umask 077
scratch="$(mktemp -d)"
user_config="$scratch/user.npmrc"
global_config="$scratch/global.npmrc"
trap 'rm -f -- "$user_config" "$global_config" "$scratch/pack.json" "$scratch/mriekki-project-forge-4.36.7.tgz"; rmdir -- "$scratch"' EXIT
: > "$user_config"
: > "$global_config"
test "$user_config" != "$global_config"
npm pack --ignore-scripts --offline --userconfig "$user_config" --globalconfig "$global_config" \
  --json --pack-destination "$scratch" > "$scratch/pack.json"
node -e 'const fs=require("node:fs");const p=JSON.parse(fs.readFileSync(process.argv[1],"utf8"));if(!Array.isArray(p)||p.length!==1||p[0].name!=="@mriekki/project-forge"||p[0].version!=="4.36.7"||p[0].filename!=="mriekki-project-forge-4.36.7.tgz")process.exit(2)' "$scratch/pack.json"
printf '%s  %s\n' "$expected" "$scratch/mriekki-project-forge-4.36.7.tgz" | sha256sum -c - > /dev/null
echo "PASS public 4.36.7 mirror matches independently Source-qualified archive sha256 $expected (NO PUBLISH)"
