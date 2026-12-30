#!/bin/bash
# Called from the deployment directory with a root-owned systemd EnvironmentFile.
set -euo pipefail
umask 077
exec 3>&2 >/dev/null 2>&1
work=

compose() { docker compose --profile telegram "$@"; }
stage=preflight
bot=0
sync=0
resume_writers() {
    local failed=0
    if (( bot )); then
        if compose start bot; then bot=0; else failed=1; fi
    fi
    if (( sync )); then
        if systemctl start syncthing@sbvault; then sync=0; else failed=1; fi
    fi
    return "$failed"
}

cleanup() {
    local status=$?
    resume_writers || status=1
    if [[ $work ]]; then rm -rf -- "$work" || status=1; fi
    if (( status )); then
        printf '{"operation":"backup","stage":"%s","status":"failed"}\n' "$stage" >&3
    else
        printf '{"operation":"backup","stage":"%s","status":"ok"}\n' "$stage" >&3
    fi
    exit "$status"
}

trap cleanup EXIT
trap 'exit 1' INT TERM HUP
# Bind mounts hide host ancestry. Check the original paths before any write.
paths=("${BACKUP_SPOOL:?}" "${BACKUP_STATE:?}" "${BACKUP_KEY:?}" "${BACKUP_SECRETS:?}/repository.env")
if [[ ${BACKUP_REPOSITORY_DIR:-} ]]; then paths+=("$BACKUP_REPOSITORY_DIR"); fi
if [[ ${1:-} != verify ]]; then
    paths+=("${BACKUP_VAULT:?}" "${BACKUP_JOURNAL:?}" "${BACKUP_MERGES:?}" "${BACKUP_CONFIG:?}" "$BACKUP_SECRETS/source.env")
fi
checked=()
for path in "${paths[@]}"; do
    [[ $path == /* && $path != / && $path != *,* && $(realpath -e -- "$path") == "$path" ]]
    for prior in "${checked[@]}"; do
        [[ $path/ != "$prior/"* && $prior/ != "$path/"* ]]
    done
    checked+=("$path")
done
[[ -d $BACKUP_SPOOL && $(stat -c %a "$BACKUP_SPOOL") == 700 ]]
exec 9<"$BACKUP_SPOOL"
flock -n 9
work=$(mktemp -d "$BACKUP_SPOOL/run.XXXXXXXX")
chown "${BACKUP_UID:?}" "$work"
common=(--rm --pull never --cap-drop ALL --security-opt no-new-privileges
    --mount "type=bind,src=$work,dst=/work"
    --mount "type=bind,src=${BACKUP_STATE:?},dst=/state"
    -e BACKUP_WORK_DIR=/work -e BACKUP_STATE_DIR=/state)
publish=(--network none)
if [[ ${BACKUP_REPOSITORY_DIR:-} ]]; then
    publish+=(--mount "type=bind,src=$BACKUP_REPOSITORY_DIR,dst=/repository")
else
    publish=(--network bridge)
fi
publish+=(--mount "type=bind,src=${BACKUP_KEY:?},dst=/run/restic-password,readonly"
    --env-file "${BACKUP_SECRETS:?}/repository.env" -e RESTIC_PASSWORD_FILE=/run/restic-password)
image=${BACKUP_IMAGE:?}
docker image inspect "$image"
if [[ ${1:-} == verify ]]; then
    stage=verify
    docker run "${common[@]}" "${publish[@]}" "$image" "$@"
    exit 0
fi
[[ $# == 0 ]]
source_args=(--network "${BACKUP_DB_NETWORK:?}"
    --env-file "$BACKUP_SECRETS/source.env"
    --mount "type=bind,src=${BACKUP_VAULT:?},dst=${BACKUP_VAULT_PATH:-/vault},readonly"
    --mount "type=bind,src=${BACKUP_JOURNAL:?},dst=${BACKUP_JOURNAL_PATH:?},readonly"
    --mount "type=bind,src=${BACKUP_MERGES:?},dst=${BACKUP_MERGES_PATH:?},readonly"
    --mount "type=bind,src=${BACKUP_CONFIG:?},dst=/settings,readonly"
    -e "TEST_VAULT_PATH=${BACKUP_VAULT_PATH:-/vault}" -e BACKUP_CONFIG_DIR=/settings -e "BACKUP_REVISION=${BACKUP_REVISION:?}")
systemctl is-active --quiet syncthing@sbvault
[[ $(compose ps --status running -q bot) ]]
stage=pause
sync=1
systemctl stop syncthing@sbvault
bot=1
compose stop -t 90 bot
stage=capture
docker run "${common[@]}" "${source_args[@]}" "$image" capture
stage=resume
resume_writers
stage=publish
docker run "${common[@]}" "${publish[@]}" "$image" publish
