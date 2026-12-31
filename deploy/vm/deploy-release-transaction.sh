#!/usr/bin/env bash
# Transactional Hub2 VM deployment, streamed from a reviewed GitHub Actions job.
# This script deliberately accepts only fixed operations and a commit SHA; it
# never accepts an arbitrary remote command.
set -Eeuo pipefail

if [[ "${AGENT_HUB_DEPLOY_TEST_MODE:-0}" == 1 ]]; then
  REPO="${AGENT_HUB_TEST_REPO:?AGENT_HUB_TEST_REPO is required in test mode}"
  TRANSACTION_DIR="${AGENT_HUB_TEST_TRANSACTION_DIR:?AGENT_HUB_TEST_TRANSACTION_DIR is required in test mode}"
  CADDY_CONFIG="${AGENT_HUB_TEST_CADDY_CONFIG:?AGENT_HUB_TEST_CADDY_CONFIG is required in test mode}"
  CADDY_SITE="${AGENT_HUB_TEST_CADDY_SITE:-$(dirname "$CADDY_CONFIG")/sites/hub.caddy}"
  CLI_RELEASE_ROOT="$REPO/.local/cli-releases"
  DB_DIR="${AGENT_HUB_TEST_DB_DIR:-$REPO/.local/hub2-db}"
  POLICY_URL="${AGENT_HUB_TEST_POLICY_URL:-http://127.0.0.1:8787}"
  SLOT_ROOT="${AGENT_HUB_TEST_SLOT_ROOT:-}"
  RUNTIME_ROOT="${AGENT_HUB_TEST_RUNTIME_ROOT:-}"
  UNIT_ROOT="${AGENT_HUB_TEST_UNIT_ROOT:-}"
  POLICY_CREDENTIAL="${AGENT_HUB_TEST_POLICY_CREDENTIAL:-$REPO/.local/deploy-credentials/model-policy-admin.json}"
else
  REPO=/opt/agent-hub
  TRANSACTION_DIR=/var/lib/agent-hub/deploy-rollback
  CADDY_CONFIG=/etc/caddy/Caddyfile
  CADDY_SITE=/etc/caddy/sites/hub.caddy
  CLI_RELEASE_ROOT=/var/lib/agent-hub/cli-releases
  DB_DIR=/var/lib/agent-hub/hub2-db
  POLICY_URL=http://127.0.0.1:8787
  SLOT_ROOT=/var/lib/agent-hub/deploy-slots
  RUNTIME_ROOT=/run/agent-hub-deploy
  UNIT_ROOT=/etc/systemd/system
  POLICY_CREDENTIAL=/etc/agent-hub/deploy-credentials/model-policy-admin.json
fi
CADDY_BIN=caddy
TMPDIR="$REPO/.local/tmp"
LEGACY_CLI_DIR="$REPO/hub2/public/cli"
CANDIDATE_CADDY=""
SCHEMA_PREFLIGHT=""
POLICY_TRANSACTION_TOKEN=""
POLICY_SOURCE_SHA=""
PROBE_DIR=""
PROBE_PID=""

cancel_public_probe() {
  if [[ -n "$PROBE_PID" ]]; then
    kill "$PROBE_PID" 2>/dev/null || true
    wait "$PROBE_PID" 2>/dev/null || true
    PROBE_PID=""
  fi
}


cleanup_candidate() {
  cancel_public_probe
  if [[ -n "$SCHEMA_PREFLIGHT" ]]; then
    rm -f -- "$SCHEMA_PREFLIGHT"
  fi
  if [[ -n "$CANDIDATE_CADDY" ]]; then
    rm -f -- "$CANDIDATE_CADDY"
  fi
}
trap cleanup_candidate EXIT

run_root() {
  if [[ "$(id -u)" == 0 ]]; then
    "$@"
  else
    sudo "$@"
  fi
}

fail() {
  printf 'ERROR: %s\n' "$*" >&2
  exit 1
}

REQUIRED_NODE_MAJOR=24

# Fixed service runtime contract: agent-hub-hub2.service selects the absolute
# /usr/bin/node, and the npm dependency build must run on the same major. The
# runtime itself is provisioned by deploy/vm/provision-node24.sh through the
# normal CI SSH path before any deployment mutation.
node_runtime_major() {
  local version
  version="$("$1" --version)" || return 1
  [[ "$version" =~ ^v([0-9]+)\. ]] || return 1
  printf '%s\n' "${BASH_REMATCH[1]}"
}

require_node24_runtime() {
  local service_node path_node service_major path_major
  service_node="${AGENT_HUB_NODE24_TEST_SERVICE_NODE:-/usr/bin/node}"
  [[ -x "$service_node" ]] \
    || fail "Hub2 service runtime $service_node is missing; provision Node24 first (deploy/vm/provision-node24.sh through normal CI)"
  service_major="$(node_runtime_major "$service_node")" \
    || fail "Hub2 service runtime probe failed at $service_node"
  [[ "$service_major" == "$REQUIRED_NODE_MAJOR" ]] \
    || fail "Hub2 service runtime at $service_node is Node $service_major, not Node24; provision Node24 before deploying (deploy/vm/provision-node24.sh)"
  path_node="$(command -v node)" \
    || fail "no node on PATH for the npm dependency build; the build toolchain must match the Node24 service runtime"
  path_major="$(node_runtime_major "$path_node")" \
    || fail "PATH node probe failed at $path_node"
  [[ "$path_major" == "$REQUIRED_NODE_MAJOR" ]] \
    || fail "npm dependency build would run on Node $path_major ($path_node), not Node24; align the build runtime before deploying"
  command -v npm >/dev/null 2>&1 \
    || fail "npm is required to install release dependencies"
  printf 'Node24 runtime check passed: service %s at %s, build Node %s at %s.\n' \
    "$("$service_node" --version)" "$service_node" "$("$path_node" --version)" "$path_node"
}

# Runs the CI-staged candidate provisioner inside this transaction's already
# held deploy lock, so package provisioning and application effects share one
# lock owner. The staged path is derived from the validated deploy SHA alone —
# never an arbitrary argument — and re-validated here before execution. A
# provisioning failure is an honest incident before any application mutation:
# no transaction state exists yet, nothing to roll back, and the OS package
# manager owns its own recovery.
provision_node24_runtime() {
  local deploy_sha="$1"
  local staged="$TMPDIR/ci-node24-provision-$deploy_sha/provision-node24.sh"
  local verified_dir verified_script rc=0
  [[ -f "$staged" && ! -L "$staged" ]] \
    || fail "the staged Node24 provisioner for $deploy_sha is missing or not a regular file at $staged; the deploy workflow must stage deploy/vm/provision-node24.sh over normal CI SSH first"
  [[ "$(stat -c %u "$staged")" == "$EUID" ]] \
    || fail "the staged Node24 provisioner is not owned by the invoking user; refusing untrusted provisioner bytes"
  local mode
  mode="$(stat -c %a "$staged")"
  [[ $((8#$mode & 8#022)) == 0 ]] \
    || fail "the staged Node24 provisioner is group/other writable ($mode); refusing untrusted provisioner bytes"
  [[ "$(stat -c %s "$staged")" -le 262144 ]] \
    || fail "the staged Node24 provisioner exceeds the bounded size; refusing untrusted provisioner bytes"

  verified_dir="$(mktemp -d "$TMPDIR/ci-node24-verified.XXXXXXXX")"
  chmod 700 "$verified_dir"
  verified_script="$verified_dir/provision-node24.sh"
  if ! python3 - "$REPO" "$deploy_sha" "$staged" "$verified_script" <<'PY'
import hashlib, os, stat, subprocess, sys

repo, deploy_sha, staged_path, verified_path = sys.argv[1:5]
proc = subprocess.run(
    ['git', '-C', repo, 'show', f'{deploy_sha}:deploy/vm/provision-node24.sh'],
    capture_output=True,
)
if proc.returncode != 0:
    print(f'ERROR: candidate {deploy_sha} has no deploy/vm/provision-node24.sh object', file=sys.stderr)
    sys.exit(1)
expected_bytes = proc.stdout
if len(expected_bytes) > 262144:
    print('ERROR: candidate provisioner exceeds the bounded size', file=sys.stderr)
    sys.exit(1)
expected_digest = hashlib.sha256(expected_bytes).hexdigest()

fd = os.open(staged_path, os.O_RDONLY | os.O_NOFOLLOW)
try:
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or (info.st_mode & 0o022) != 0 or info.st_size > 262144:
        print('ERROR: staged Node24 provisioner failed descriptor custody checks', file=sys.stderr)
        sys.exit(1)
    chunks = []
    while True:
        chunk = os.read(fd, 65536)
        if not chunk:
            break
        chunks.append(chunk)
    staged_bytes = b''.join(chunks)
finally:
    os.close(fd)

staged_digest = hashlib.sha256(staged_bytes).hexdigest()
if staged_digest != expected_digest:
    print(
        f'ERROR: staged Node24 provisioner digest {staged_digest} does not match candidate {deploy_sha} ({expected_digest}); refusing untrusted provisioner bytes',
        file=sys.stderr,
    )
    sys.exit(1)

out_fd = os.open(verified_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
try:
    view = memoryview(staged_bytes)
    written = 0
    while written < len(staged_bytes):
        n = os.write(out_fd, view[written:])
        if n <= 0:
            raise OSError('short or zero-progress write to verified provisioner copy')
        written += n
    os.fsync(out_fd)
finally:
    os.close(out_fd)

rb_fd = os.open(verified_path, os.O_RDONLY | os.O_NOFOLLOW)
try:
    rb_info = os.fstat(rb_fd)
    if not stat.S_ISREG(rb_info.st_mode) or rb_info.st_uid != os.getuid() or (rb_info.st_mode & 0o077) != 0:
        print('ERROR: verified provisioner execution copy failed readback custody checks', file=sys.stderr)
        sys.exit(1)
    rb_chunks = []
    while True:
        chunk = os.read(rb_fd, 65536)
        if not chunk:
            break
        rb_chunks.append(chunk)
    readback_bytes = b''.join(rb_chunks)
finally:
    os.close(rb_fd)

if len(readback_bytes) != len(expected_bytes) or hashlib.sha256(readback_bytes).hexdigest() != expected_digest:
    print('ERROR: verified provisioner execution copy readback length or digest mismatch; refusing truncated/corrupt copy', file=sys.stderr)
    sys.exit(1)
PY
  then
    rm -rf -- "$verified_dir"
    exit 1
  fi

  if ! bash -n "$verified_script"; then
    rm -rf -- "$verified_dir"
    fail "the staged Node24 provisioner does not parse"
  fi
  printf 'Node24 provision: running the staged candidate provisioner under this transaction deploy lock.\n'
  # stdin is /dev/null so the child can never consume the transaction script
  # bash is still streaming from stdin. fd 9 is kept open so the child proves
  # genuine inherited open-file-description custody on the fixed lock inode.
  AGENT_HUB_NODE24_LOCK_INHERITED="$TMPDIR/.deploy-transaction.lock" \
    AGENT_HUB_NODE24_LOCK_FD=9 \
    bash "$verified_script" </dev/null || rc=$?
  rm -rf -- "$verified_dir"
  if [[ "$rc" -ne 0 ]]; then
    fail "Node24 runtime provisioning failed inside the deploy transaction; no application effect was performed and no automatic OS rollback exists (the package manager owns recovery)"
  fi
}

validate_hub_caddyfile() {
  local config="$1"
  [[ -s "$config" ]] || return 1
  grep -Fq 'reverse_proxy 127.0.0.1:8787' "$config" || return 1
  run_root "$CADDY_BIN" validate --config "$config" --adapter caddyfile || return 1
}

validate_shared_caddyfile() {
  [[ -s "$CADDY_CONFIG" ]] || return 1
  grep -Eq '^[[:space:]]*import[[:space:]]+/etc/caddy/sites/\*\.caddy[[:space:]]*$' "$CADDY_CONFIG" || return 1
  run_root "$CADDY_BIN" validate --config "$CADDY_CONFIG" --adapter caddyfile || return 1
}

write_root_file() {
  local path="$1" contents="$2"
  printf '%s\n' "$contents" | run_root tee "$path" >/dev/null
  run_root chmod 600 "$path"
}

read_root_file() {
  run_root cat "$1"
}

validate_policy_credential() {
  # The helper supports --token-file, but intentionally also supports ambient
  # HUB2_TOKEN. Deploys require this explicit private credential instead.
  run_root python3 - "$POLICY_CREDENTIAL" <<'PY'
import json, os, pathlib, re, stat, sys
try:
    path = pathlib.Path(sys.argv[1])
    if not path.is_absolute() or path.parent.resolve() != path.parent:
        raise ValueError()
    parent = path.parent.stat()
    if parent.st_uid != os.getuid() or not stat.S_ISDIR(parent.st_mode) or parent.st_mode & 0o077:
        raise ValueError()
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077 or info.st_nlink != 1 or info.st_size > 16384:
            raise ValueError()
        value = json.load(stream)
    if (not isinstance(value, dict) or value.get('schema') != 'hub2-model-policy-service-credential-v1'
            or not isinstance(value.get('access_token'), str) or not re.fullmatch(r'[0-9a-f]{64}', value['access_token'])):
        raise ValueError()
    credential = value.get('credential')
    if (not isinstance(credential, dict) or credential.get('kind') != 'service' or credential.get('purpose') != 'model-policy'
            or credential.get('scopes') != ['model-policy:read', 'model-policy:write']):
        raise ValueError()
except (OSError, ValueError, TypeError):
    raise SystemExit('policy_admin_credential_unavailable_or_untrusted') from None
PY
}



tracked_service_exchange() {
  local target_sha="$1" script="$2" directory
  shift 2
  directory="$(dirname "$script")"
  # This privileged launcher, rather than its shell/sudo parent, records child
  # completion. If it dies, rollback retains the candidate even before intent.
  run_root env -u HUB2_TOKEN -u HUB_TOKEN -u HUB_CONFIG_FILE -u HUB2_CONFIG -u HUB2_SERVER \
    python3 -I -S -c '
import json, os, pathlib, subprocess, sys
folder, target, token = pathlib.Path(sys.argv[1]), sys.argv[2], sys.argv[3]
status, output = 1, {"error":"credential_preparation_failed"}
try:
    result = subprocess.run([sys.executable,"-I","-S",*sys.argv[4:]], stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, timeout=150)
    status = result.returncode
    if len(result.stdout) <= 65536:
        value = json.loads(result.stdout)
        if isinstance(value,dict) and set(value) <= {"status","id","error","remaining_ms"}:
            output = value
            if status == 0 and value.get("status") not in ("service_ready","service_installed"):
                status = 1
        else:
            status = 1
    else:
        status = 1
except Exception:
    status = 1
metadata = json.dumps({"target_sha":target,"transaction_token":token,"exit_status":status}).encode()
temporary = folder / (".service-exchange-finished-" + str(os.getpid()))
fd = os.open(temporary, os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW, 0o600)
try:
    with os.fdopen(fd,"wb") as stream:
        stream.write(metadata); stream.flush(); os.fsync(stream.fileno())
    os.link(temporary, folder / "service-exchange-finished.json", follow_symlinks=False)
    os.unlink(temporary)
    parent = os.open(folder,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
    try: os.fsync(parent)
    finally: os.close(parent)
finally:
    temporary.unlink(missing_ok=True)
print(json.dumps(output,sort_keys=True))
raise SystemExit(0 if status == 0 else 1)
' "$directory" "$target_sha" "$POLICY_TRANSACTION_TOKEN" "$@"
}

# Production CLI has fixed paths/URL. Only the existing disposable test mode
# injects the exported core's owned directory, loopback transport and UID.
service_credential_helper() {
  local action="$1" target_sha="$2" script="${3:--}" directory
  if [[ "${AGENT_HUB_DEPLOY_TEST_MODE:-0}" == 1 ]]; then
    directory="$(dirname "$POLICY_CREDENTIAL")"
    local adapter
    adapter="$(cat <<'PY'
import json, os, pathlib, sys
try:
    action, target, directory, base, script = sys.argv[1:]
    source = sys.stdin.read() if script == '-' else pathlib.Path(script).read_text()
    module = {'__name__': 'protected_service_credential_helper'}
    exec(compile(source, '<verified-service-credential-helper>', 'exec'), module)
    result = module['run'](target, directory=directory, base_url=base, owner_uid=os.getuid(),
                           action=action, post_health=action == 'exchange')
    print(json.dumps(result, sort_keys=True))
except Exception as error:
    result = {'error': getattr(error, 'code', 'credential_preparation_failed')}
    if getattr(error, 'request_id', None):
        result['id'] = 'deployment:' + error.request_id
    print(json.dumps(result, sort_keys=True))
    raise SystemExit(1) from None
PY
)"
    if [[ "$action" == exchange ]]; then
      tracked_service_exchange "$target_sha" "$script" -c "$adapter" "$action" "$target_sha" "$directory" "$POLICY_URL" "$script"
    else
      run_root env -u HUB2_TOKEN -u HUB_TOKEN -u HUB_CONFIG_FILE -u HUB2_CONFIG -u HUB2_SERVER \
        python3 -I -S -c "$adapter" "$action" "$target_sha" "$directory" "$POLICY_URL" "$script"
    fi
  elif [[ "$action" == preflight ]]; then
    run_root env -u HUB2_TOKEN -u HUB_TOKEN -u HUB_CONFIG_FILE -u HUB2_CONFIG -u HUB2_SERVER \
      python3 -I -S - preflight --target-sha "$target_sha"
  else
    tracked_service_exchange "$target_sha" "$script" "$script" exchange --target-sha "$target_sha" --post-health --port "${POLICY_URL##*:}"
  fi
}

preflight_service_credential() {
  # This source is pinned to the verified candidate object, not the old checkout.
  # Preflight is structural and must not authenticate against an older server
  # that cannot yet recognize service credentials.
  git -C "$REPO" show "$1:scripts/prepare-model-policy-service-credential.py" | service_credential_helper preflight "$1"
}

exchange_service_credential() {
  local target_sha="$1" directory
  [[ "$(git -C "$REPO" rev-parse HEAD)" == "$target_sha" ]] || return 1
  directory="$(policy_directory)"
  run_root install -d -m 700 "$directory"
  run_root install -m 600 "$REPO/scripts/prepare-model-policy-service-credential.py" "$directory/prepare-model-policy-service-credential.py"
  write_root_file "$directory/service-exchange-started" yes
  run_root sync -f "$directory"
  service_credential_helper exchange "$target_sha" "$directory/prepare-model-policy-service-credential.py"
}


service_exchange_rollback_safe() {
  local directory inspect issuance_url="$POLICY_URL"
  # Older prepared transactions predate both tokens and credential exchange.
  if [[ -z "$POLICY_TRANSACTION_TOKEN" ]]; then return 0; fi
  directory="$(policy_directory)" || return 1
  if ! run_root test -f "$directory/service-exchange-started"; then return 0; fi
  if ! run_root test -f "$directory/service-exchange-finished.json"; then
    printf 'ERROR: service exchange process outcome unconfirmed; retaining candidate and recovery state.\n' >&2
    return 1
  fi
  if run_root test -f "$TRANSACTION_DIR/candidate-port"; then
    local candidate_port
    candidate_port="$(read_root_file "$TRANSACTION_DIR/candidate-port")" || return 1
    [[ "$candidate_port" == 8791 || "$candidate_port" == 8792 ]] || return 1
    issuance_url="http://127.0.0.1:$candidate_port"
  fi
  inspect="$(cat <<'PY'
import json, os, pathlib, re, sys
identity = None
try:
    folder, target, token, test_mode, credential_dir, base = sys.argv[1:]
    module = {'__name__':'protected_service_credential_helper'}
    exec(compile(sys.stdin.read(),'<verified-service-credential-helper>','exec'),module)
    context = module['_TEST_OWNER'].set(os.getuid() if test_mode == '1' else 0)
    exchange = os.open(folder,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
    try:
        module['directory_check'](exchange,private=True)
        finished = module['parse'](module['read_private'](exchange,'service-exchange-finished.json'))
        module['require'](isinstance(finished,dict) and set(finished)=={'target_sha','transaction_token','exit_status'}
            and finished['target_sha']==target and finished['transaction_token']==token
            and type(finished['exit_status']) is int)
    finally:
        os.close(exchange)
    if test_mode == '1':
        location = pathlib.Path(credential_dir)
        module['require'](location.resolve()==location,'directory_untrusted')
        fd = os.open(location,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
        module['directory_check'](fd,private=True)
    else:
        fd = module['open_directory']()
    try:
        with module['locked'](fd):
            raw = module['read_private'](fd,module['INTENT'],optional=True)
            if raw is not None:
                intent = module['parse'](raw)
                module['require'](isinstance(intent,dict) and set(intent)=={
                    'schema','request_id','target_sha','base_url','label','purpose','prior_output_sha256','phase'})
                identity = module['request_id'](intent['request_id'])
                module['source_sha'](intent['target_sha'])
                allowed_bases = {base, 'http://127.0.0.1:8787', 'http://127.0.0.1:8791', 'http://127.0.0.1:8792'}
                module['require'](intent['schema']=='hub2-model-policy-service-intent-v1'
                    and intent['base_url'] in allowed_bases and intent['label']==module['LABEL']
                    and intent['purpose']=='model-policy' and intent['phase']=='issuance_started'
                    and (intent['prior_output_sha256'] is None or isinstance(intent['prior_output_sha256'],str)
                         and re.fullmatch('[0-9a-f]{64}',intent['prior_output_sha256'])))
                output = module['service'](module['read_private'](fd,module['OUTPUT']))
                received = module['service'](module['read_private'](fd,'model-policy-service-'+identity+'.received.json'))
                module['require'](output==received and output['target_sha']==intent['target_sha']
                    and output['credential']['id']=='deployment:'+identity)
    finally:
        os.close(fd)
    module['_TEST_OWNER'].reset(context)
except Exception:
    result = {'error':'service_issuance_unconfirmed'}
    if identity: result['id']='deployment:'+identity
    print(json.dumps(result,sort_keys=True))
    raise SystemExit(1) from None
PY
)"
  git -C "$REPO" show "$POLICY_SOURCE_SHA:scripts/prepare-model-policy-service-credential.py" | \
    run_root env -u HUB2_TOKEN -u HUB_TOKEN -u HUB_CONFIG_FILE -u HUB2_CONFIG -u HUB2_SERVER \
    python3 -I -S -c "$inspect" "$directory" "$POLICY_SOURCE_SHA" "$POLICY_TRANSACTION_TOKEN" \
      "${AGENT_HUB_DEPLOY_TEST_MODE:-0}" "$(dirname "$POLICY_CREDENTIAL")" "$issuance_url"
}

policy_directory() {
  [[ "$POLICY_TRANSACTION_TOKEN" =~ ^[0-9a-f]{32}$ ]] || return 1
  printf '%s/model-policy-%s\n' "$TRANSACTION_DIR" "$POLICY_TRANSACTION_TOKEN"
}

policy_recovery() {
  local action="$1" directory
  directory="$(policy_directory)" || return 1
  [[ "$POLICY_SOURCE_SHA" =~ ^[0-9a-f]{40}$ ]] || return 1
  validate_policy_credential || return 1
  run_root env -u HUB2_TOKEN -u HUB_TOKEN -u HUB_CONFIG_FILE -u HUB2_CONFIG -u HUB2_SERVER python3 "$directory/apply-model-policy.py" "$action" \
    --url "$POLICY_URL" --token-file "$POLICY_CREDENTIAL" \
    --file "$directory/candidates.json" --source-sha "$POLICY_SOURCE_SHA" \
    --receipt "$directory/receipt.json" --transaction-token "$POLICY_TRANSACTION_TOKEN"
}

# The protected helper (including versions already on the VM) fsyncs
# "applying" under this same lock BEFORE sending a mutation. A failed
# pre-write GET leaves "prepared". Fence delayed children with a terminal
# phase the old helper refuses. Never infer ownership from a policy GET.
cancel_unwritten_policy() {
  local directory
  directory="$(policy_directory)" || return 1
  validate_policy_credential || return 1
  run_root env -u HUB2_TOKEN -u HUB_TOKEN -u HUB_CONFIG_FILE -u HUB2_CONFIG -u HUB2_SERVER \
    python3 -I -S - "$directory" "$POLICY_SOURCE_SHA" "$POLICY_TRANSACTION_TOKEN" "$POLICY_URL" <<'PY_CANCEL'
import hashlib, pathlib, sys, types
try:
    folder, source, token, url = sys.argv[1:]
    root = pathlib.Path(folder)
    receipt = root / 'receipt.json'
    # Same private helper and validator used by policy_recovery rollback.
    path = root / 'apply-model-policy.py'
    raw = path.read_bytes()
    # Only these reviewed versions implement the pre-write fence above.
    if hashlib.sha256(raw).hexdigest() not in {
            'ed09f94b888a1fcb47ce4f52e4bed1748d3b040592174586ea5943f7c3f1d91f',
            '02fb62153dfc9478c5b7a2a418d793c07b476a39f34655214c6d3765373f3a72'}:
        raise ValueError()
    helper = {'__name__': 'protected_policy', '__file__': str(path)}
    exec(compile(raw, str(path), 'exec'), helper)
    with helper['lock'](receipt):
        helper['PHASES'].add('cancelled')
        data = helper['saved'](receipt)
        if (data.get('transaction_token') != token or data['source_sha'] != source
                or data['url'] != url or data['applied'] is not None
                or data['phase'] not in ('prepared', 'cancelled')
                or data['desired'] != helper['desired'](types.SimpleNamespace(file=root / 'candidates.json'))):
            raise ValueError()
        data['phase'] = 'cancelled'
        helper['save'](receipt, data)
        print('Protected prepared policy cancelled before mutation; no policy write.')
except Exception:
    raise SystemExit(1) from None
PY_CANCEL
}

apply_canonical_policy() {
  local directory
  directory="$(policy_directory)"
  run_root install -d -m 700 "$directory"
  run_root install -m 600 "$REPO/scripts/apply-model-policy.py" "$directory/apply-model-policy.py"
  run_root install -m 600 "$REPO/config/model-policy.json" "$directory/candidates.json"
  policy_recovery prepare
  # If the process/transport dies after this durable intent, only a validated
  # receipt can authorize recovery. Never infer ownership from policy equality.
  write_root_file "$TRANSACTION_DIR/policy-apply-started" yes
  run_root sync -f "$TRANSACTION_DIR"
  policy_recovery apply
}

publisher_directory() {
  [[ "$1" =~ ^[0-9a-f]{32}$ ]] || return 1
  printf '%s/publisher-%s\n' "$TRANSACTION_DIR" "$1"
}

slot_unit() {
  case "$1" in
    8787) printf '%s\n' agent-hub-hub2.service ;;
    8791|8792) printf 'agent-hub-hub2-slot-%s.service\n' "$1" ;;
    *) return 1 ;;
  esac
}

active_port() {
  local port=8787
  if [[ -n "$SLOT_ROOT" ]] && run_root test -f "$SLOT_ROOT/active-port"; then
    port="$(read_root_file "$SLOT_ROOT/active-port")" || return 1
  fi
  slot_unit "$port" >/dev/null || return 1
  printf '%s\n' "$port"
}

select_slot() {
  local port="$1"
  slot_unit "$port" >/dev/null || return 1
  run_root install -d -o root -g root -m 755 "$SLOT_ROOT" || return 1
  write_root_file "$SLOT_ROOT/.active-port" "$port" || return 1
  run_root chmod 644 "$SLOT_ROOT/.active-port" || return 1
  run_root mv -T -- "$SLOT_ROOT/.active-port" "$SLOT_ROOT/active-port" || return 1
  run_root sync -f "$SLOT_ROOT" || return 1
  POLICY_URL="http://127.0.0.1:$port"
}

ensure_legacy_boot_guard() {
  local directory="$UNIT_ROOT/agent-hub-hub2.service.d"
  run_root install -d -m 755 "$directory"
  printf '[Service]\nExecCondition=/usr/bin/grep -qx 8787 %s/active-port\n' "$SLOT_ROOT" |
    run_root tee "$directory/50-deploy-slot.conf" >/dev/null
  run_root systemctl daemon-reload
}

SLOT_ACTIVE_TIMEOUT_S=90

wait_for_slot() {
  local port="$1" goal="$2" body started="$SECONDS" unit timeout_s
  unit="$(slot_unit "$port")" || return 1
  if [[ "$goal" == active ]]; then
    timeout_s="${AGENT_HUB_SLOT_ACTIVE_TIMEOUT_S:-$SLOT_ACTIVE_TIMEOUT_S}"
  else
    timeout_s=45
  fi
  while ((SECONDS - started < timeout_s)); do
    run_root systemctl is-active --quiet "$unit" || return 1
    if [[ "$goal" == active ]]; then
      if curl -fsS --max-time 5 "http://127.0.0.1:$port/health" >/dev/null 2>&1; then
        printf 'Hub slot %s is healthy.\n' "$port"
        return 0
      fi
    elif body="$(curl -fsS --max-time 2 "http://127.0.0.1:$port/healthz" 2>/dev/null)" &&
      [[ "$body" == "{\"state\":\"standby\",\"port\":$port}" ]]; then
      printf 'Hub slot %s is ready for handoff.\n' "$port"
      return 0
    fi
    sleep 1
  done
  printf 'ERROR: Hub slot %s did not become %s within %s seconds.\n' "$port" "$goal" "$timeout_s" >&2
  return 1
}

start_public_probe() {
  local request_timeout=45
  PROBE_DIR="$(mktemp -d "$TMPDIR/hub-switch.XXXXXXXX")" || return 1
  (
    exec 9>&-
    # The standby listener queues requests until the old database owner
    # stops and the new runtime finishes recovery. Allow the same 45s baseline as public asset checks, then use the handoff
    # deadline without dropping any sample.
    local phase=baseline started rc status
    while :; do
      started=$SECONDS
      rc=0
      status="$(curl -sS --max-time "$request_timeout" --output /dev/null --write-out '%{http_code}' \
        -H 'Cache-Control: no-cache' "https://hub.dtcdev.click/health?deploy_probe=$(date +%s%N)" 2>/dev/null)" || rc=$?
      printf 'Hub public probe phase=%s http=%s curl_exit=%s elapsed_s=%s limit_s=%s\n' \
        "$phase" "${status:-000}" "$rc" "$((SECONDS-started))" "$request_timeout"
      # curl can report HTTP 200 on an incomplete body. Fail closed.
      if ((rc != 0)); then status=000; fi
      printf '%s\n' "${status:-000}" >> "$PROBE_DIR/status"
      phase=handoff
      request_timeout="${AGENT_HUB_SLOT_ACTIVE_TIMEOUT_S:-$SLOT_ACTIVE_TIMEOUT_S}"
      [[ ! -f "$PROBE_DIR/finish" ]] || break
      sleep 0.25
    done
  ) &
  PROBE_PID=$!
  # Allow the first bounded request to finish and publish its status.
  # Five polls per second, plus one second for scheduling and the file write.
  local attempt
  for ((attempt=1; attempt<=(request_timeout+1)*5; attempt++)); do
    if [[ -s "$PROBE_DIR/status" ]]; then
      [[ "$(head -n 1 "$PROBE_DIR/status")" == 200 ]]
      return
    fi
    sleep 0.2
  done
  printf 'ERROR: public probe could not establish a healthy baseline.\n' >&2
  return 1
}

finish_public_probe() {
  local samples bad bad_gateway
  touch "$PROBE_DIR/finish" || return 1
  wait "$PROBE_PID" || return 1
  PROBE_PID=""
  samples="$(wc -l < "$PROBE_DIR/status")"
  bad="$(awk '$0 != "200" { n++ } END { print n+0 }' "$PROBE_DIR/status")"
  bad_gateway="$(awk '$0 == "502" { n++ } END { print n+0 }' "$PROBE_DIR/status")"
  printf 'Public Hub switch probe: samples=%s HTTP_502=%s non_200=%s\n' "$samples" "$bad_gateway" "$bad"
  [[ "$samples" -ge 2 && "$bad" == 0 ]]
}

load_slot_site() {
  local site="$1" port="$2" fallback="$3" rendered upstream root_staged
  slot_unit "$port" >/dev/null && slot_unit "$fallback" >/dev/null || return 1
  rendered="$(mktemp "$TMPDIR/hub-slot-caddy.XXXXXXXX")" || return 1
  upstream="127.0.0.1:$port 127.0.0.1:$fallback"
  # A cold boot before ownership moves can use the enabled previous service.
  # The inactive slot starts as standby only while its /run marker exists.
  run_root cat "$site" | sed -E "s#reverse_proxy 127\.0\.0\.1:(8787|8791|8792)( 127\.0\.0\.1:(8787|8791|8792))? \{#reverse_proxy $upstream {#g" > "$rendered" || return 1
  if ! grep -Fq 'lb_try_duration' "$rendered"; then
    # The snapshot from the original single-unit deployment has no retry settings.
    sed -i '/reverse_proxy 127\.0\.0\.1:/a\\	lb_try_duration 90s\n\tlb_try_interval 100ms\n\tlb_policy first\n\tfail_duration 1s' "$rendered" || return 1
  fi
  grep -Fq "reverse_proxy $upstream {" "$rendered" || return 1
  run_root "$CADDY_BIN" validate --config "$rendered" --adapter caddyfile || return 1
  root_staged="$(run_root mktemp "${CADDY_SITE}.pending.XXXXXXXX")" || return 1
  if ! run_root install -o root -g root -m 644 "$rendered" "$root_staged" ||
      ! run_root mv -T -- "$root_staged" "$CADDY_SITE"; then
    run_root unlink "$root_staged" || true
    return 1
  fi
  unlink "$rendered" || return 1
  run_root sync -f "$(dirname "$CADDY_SITE")" || return 1
  validate_shared_caddyfile || return 1
  run_root systemctl reload caddy
}

start_standby_slot() {
  local port="$1" unit="$2"
  run_root install -d -o root -g root -m 755 "$RUNTIME_ROOT" || return 1
  run_root touch "$RUNTIME_ROOT/slot-$port" || return 1
  run_root systemctl start "$unit" || return 1
  wait_for_slot "$port" standby
}

clear_standby_slot() {
  local path="$RUNTIME_ROOT/slot-$1"
  if run_root test -f "$path"; then run_root unlink "$path"; fi
}

switch_slots() {
  local from="$1" to="$2" site="$3" from_unit to_unit
  from_unit="$(slot_unit "$from")" || return 1
  to_unit="$(slot_unit "$to")" || return 1
  run_root systemctl enable "$to_unit" || return 1
  load_slot_site "$site" "$to" "$from" || return 1
  # Reload only changes new connections. SIGTERM while Node is busy can
  # close its listen socket with older Caddy GETs still in the accept queue.
  # Send a fresh loopback request behind them before asking the owner to
  # stop. This is bounded and best effort so a dead slot cannot block rollback.
  # The public sampler stays active and rejects every failed transfer.
  local drain_start=$SECONDS
  if curl -fsS --max-time 35 --header 'Connection: close' "http://127.0.0.1:$from/health" >/dev/null; then
    printf 'Hub old slot %s processed post-reload health request after %ss\n' "$from" "$((SECONDS-drain_start))"
  else
    printf 'WARNING: old slot %s drain check failed after %ss; proceeding with handoff.\n' "$from" "$((SECONDS-drain_start))" >&2
  fi
  # Never let both Hub processes initialize or mutate the live databases.
  local handoff_start=$SECONDS
  run_root systemctl stop "$from_unit" || return 1
  printf 'Hub previous slot %s stopped after %ss\n' "$from" "$((SECONDS-handoff_start))"
  select_slot "$to" || return 1
  clear_standby_slot "$from" && clear_standby_slot "$to" || return 1
  if [[ "$to" == 8787 ]]; then run_root systemctl start "$to_unit" || return 1; fi
  wait_for_slot "$to" active
}

stage_candidate_slot() {
  local port="$1" sha="$2" token="$3" unit checkout old_file previous_checkout
  shift 3
  unit="$(slot_unit "$port")"
  checkout="$REPO/.local/releases/$sha-$token"
  old_file="$SLOT_ROOT/slot-$port.checkout"
  run_root systemctl stop "$unit" 2>/dev/null || ! run_root test -f "$old_file" || return 1
  if run_root test -f "$old_file"; then
    previous_checkout="$(read_root_file "$old_file")" || return 1
    [[ "${previous_checkout##*/}" =~ ^[0-9a-f]{40}-[0-9a-f]{32}$ &&
       "$previous_checkout" == "$REPO/.local/releases/${previous_checkout##*/}" ]] || return 1
    if [[ -d "$previous_checkout" ]]; then
      # The staged installer runs privileged (run_root) and leaves root-owned
      # build output inside the slot checkout; remove as root so one stale
      # checkout can never brick all future deploys. The path above is
      # strictly validated to a single $REPO/.local/releases/<sha>-<token> dir.
      run_root python3 -c 'import shutil, sys; shutil.rmtree(sys.argv[1])' "$previous_checkout" || return 1
    fi
  fi
  mkdir -p -m 750 "$REPO/.local/releases" || return 1
  write_root_file "$old_file" "$checkout" || return 1
  # The source-proof helpers require a real private .git directory and
  # standalone objects. A linked worktree would give them a gitdir indirection.
  (umask 022; git init --quiet "$checkout") || return 1
  git -C "$checkout" fetch --quiet --no-tags --depth=1 "$REPO" "$sha" || return 1
  git -C "$checkout" checkout --quiet --detach "$sha" || return 1
  TMPDIR="$TMPDIR" npm --prefix "$checkout" ci --omit=dev || return 1
  cp -p -- "$REPO/.dev.vars" "$checkout/.dev.vars" || return 1
  (cd "$checkout" && run_root bash deploy/vm/install-hub2-node.sh --stage-slot "$port" "$@") || return 1
  start_standby_slot "$port" "$unit"
}

# The previous slot's unit loads $checkout/.dev.vars (see --stage-slot in
# install-hub2-node.sh), not the canonical $REPO/.dev.vars that rollback
# restores. That checkout file predates any canonical edit made since the
# slot was staged (e.g. HUB_ADDITIONAL_ADMINS added after the slot was
# staged), so restarting the previous slot as-is serves stale config even
# though the restored canonical file is correct -- exactly what the
# ops-watchdog hub-additional-admins probe reports on the restored slot.
# Sync the restored canonical file into the slot checkout before the slot
# starts; if its process is somehow already running with a differing file,
# stop it first so the synced file is the one it loads (an edit under a
# running process is also rejected by the probe's mtime guard).
sync_slot_dev_vars() {
  local port="$1" unit="$2" checkout
  case "$port" in
    8791|8792) ;;
    *) return 0 ;;
  esac
  [[ -f "$REPO/.dev.vars" ]] || return 1
  run_root test -f "$SLOT_ROOT/slot-$port.checkout" || return 1
  checkout="$(read_root_file "$SLOT_ROOT/slot-$port.checkout")" || return 1
  [[ "${checkout##*/}" =~ ^[0-9a-f]{40}-[0-9a-f]{32}$ &&
     "$checkout" == "$REPO/.local/releases/${checkout##*/}" ]] || return 1
  if run_root cmp -s -- "$REPO/.dev.vars" "$checkout/.dev.vars"; then
    return 0
  fi
  if run_root systemctl is-active --quiet "$unit"; then
    run_root systemctl stop "$unit" || return 1
  fi
  run_root install -o alexey -g alexey -m 600 "$REPO/.dev.vars" "$checkout/.dev.vars" || return 1
  printf 'Synced restored Hub configuration into slot %s before starting it.\n' "$port"
}

rollback_slot_switch() {
  local previous next current previous_unit next_unit
  previous="$(read_root_file "$TRANSACTION_DIR/previous-port")" || return 1
  next="$(read_root_file "$TRANSACTION_DIR/candidate-port")" || return 1
  current="$(active_port)" || return 1
  previous_unit="$(slot_unit "$previous")" || return 1
  next_unit="$(slot_unit "$next")" || return 1
  if [[ "$current" == "$next" ]]; then
    if [[ "$previous" != 8787 ]]; then
      sync_slot_dev_vars "$previous" "$previous_unit" || return 1
      start_standby_slot "$previous" "$previous_unit" || return 1
    fi
    # Rollback must still restore service if the candidate is already unhealthy.
    cancel_public_probe
    if start_public_probe; then :; else cancel_public_probe; fi
    switch_slots "$next" "$previous" "$TRANSACTION_DIR/hub.caddy.previous" || return 1
    if [[ -n "$PROBE_PID" ]]; then finish_public_probe || {
      printf 'ERROR: rollback restored service but the public probe observed an interruption.\n' >&2
      return 1
    }; fi
  elif [[ "$current" == "$previous" ]]; then
    # Recovery after interruption before the active-port marker changed, including
    # a crash after the old process stopped. Restore the selected service first.
    if [[ "$previous" == 8787 ]]; then
      if ! run_root systemctl is-active --quiet "$previous_unit"; then
        run_root systemctl start "$previous_unit" || return 1
      fi
    else
      sync_slot_dev_vars "$previous" "$previous_unit" || return 1
      if ! run_root systemctl is-active --quiet "$previous_unit"; then
        run_root systemctl start "$previous_unit" || return 1
      fi
    fi
    wait_for_slot "$previous" active || return 1
    if run_root test -f "$TRANSACTION_DIR/edge-switch-started"; then
      load_slot_site "$TRANSACTION_DIR/hub.caddy.previous" "$previous" "$next" || return 1
    fi
    if run_root test -f "$SLOT_ROOT/slot-$next.checkout"; then
      run_root systemctl stop "$next_unit" 2>/dev/null || true
    fi
  else
    printf 'ERROR: active slot does not belong to this transaction.\n' >&2
    return 1
  fi
  clear_standby_slot "$next" || return 1
  if run_root test -f "$SLOT_ROOT/slot-$next.checkout"; then
    run_root systemctl disable "$next_unit" 2>/dev/null || ! run_root systemctl is-active --quiet "$next_unit"
  fi
}

wait_for_hub_health() {
  local attempt
  for ((attempt = 1; attempt <= 15; attempt++)); do
    if curl -fsS --max-time 3 http://127.0.0.1:8787/health >/dev/null 2>&1; then
      printf 'Hub health check passed on attempt %s/15.\n' "$attempt"
      return 0
    fi
    if ((attempt < 15)); then sleep 1; fi
  done
  printf 'ERROR: Hub API did not pass its local health check after 15 attempts.\n' >&2
  return 1
}

install_release_dependencies() {
  TMPDIR="$TMPDIR" npm --prefix "$REPO" ci --omit=dev
}

remove_transaction_state() {
  local token="${1:-}"
  if [[ -z "$token" ]]; then
    # Pending deploys created before transaction tokens still need recovery.
    run_root rm -rf -- "$TRANSACTION_DIR"
    return
  fi
  run_root python3 - "$TRANSACTION_DIR" "$token" <<'PY'
import fcntl
import os
from pathlib import Path
import re
import shutil
import sys

state = Path(sys.argv[1])
token = sys.argv[2]
if not re.fullmatch(r'[0-9a-f]{32}', token):
    raise SystemExit('invalid deploy transaction token')
retired = state.with_name(state.name + '.retired-' + token)
fd = os.open(state.parent / '.deploy-retire.lock', os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
with os.fdopen(fd, 'rb') as lock:
    fcntl.flock(lock, fcntl.LOCK_EX)
    if state.exists():
        if state.is_symlink() or (state / 'transaction-token').read_bytes() != (token + '\n').encode():
            raise SystemExit('refusing to retire a different deploy transaction')
        state.rename(retired)
        parent = os.open(state.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(parent)
        finally:
            os.close(parent)
    if retired.exists():
        shutil.rmtree(retired)
PY
}

restore_previous_release() {
  local previous_sha vars_present caddy_mode site_present legacy_snapshot restore_dir publication_token publisher_dir=''
  if ! run_root test -f "$TRANSACTION_DIR/prepared"; then
    printf 'No pending deploy transaction; nothing to roll back.\n'
    return 0
  fi
  cd "$REPO" || return 1

  previous_sha="$(read_root_file "$TRANSACTION_DIR/previous.sha")"
  [[ "$previous_sha" =~ ^[0-9a-f]{40}$ ]] \
    || { printf 'ERROR: rollback metadata has an invalid previous commit.\n' >&2; return 1; }
  git -C "$REPO" cat-file -e "${previous_sha}^{commit}" \
    || { printf 'ERROR: previous release commit is unavailable locally: %s\n' "$previous_sha" >&2; return 1; }

  service_exchange_rollback_safe || {
    printf 'ERROR: service issuance unconfirmed; candidate API and protected evidence retained for operator recovery.\n' >&2
    return 1
  }

  if ! run_root test -f "$TRANSACTION_DIR/schema-preflight.py"; then
    printf 'ERROR: rollback_schema_proof_missing; keep live databases unchanged and prepare a compatible rollback build.\n' >&2
    return 1
  fi
  run_root python3 "$TRANSACTION_DIR/schema-preflight.py" --repo "$REPO" \
    --previous "$previous_sha" --candidate "$previous_sha" --data-dir "$DB_DIR" --print-mode >/dev/null || return 1

  if run_root test -f "$TRANSACTION_DIR/policy-apply-started"       && ! run_root test -f "$TRANSACTION_DIR/policy-rolled-back"; then
    policy_recovery rollback || cancel_unwritten_policy || {
      printf 'ERROR: policy rollback unconfirmed; retaining candidate code and protected recovery state.\n' >&2
      return 1
    }
    write_root_file "$TRANSACTION_DIR/policy-rolled-back" yes || return 1
  fi

  if run_root test -f "$TRANSACTION_DIR/transaction-token"; then
    publication_token="$(read_root_file "$TRANSACTION_DIR/transaction-token")" || return 1
    publisher_dir="$(publisher_directory "$publication_token")" || return 1
  fi
  if [[ -n "$publisher_dir" ]] && run_root test -f "$publisher_dir/ready"; then
    # The prior revision may lack this helper. Keep the candidate copy with the
    # rollback receipt so retry also works after restoring the prior checkout.
    run_root python3 "$publisher_dir/scripts/publish-hub2-release.py" --root "$CLI_RELEASE_ROOT" \
      rollback --receipt "$TRANSACTION_DIR/cli-assets.json" --transaction-token "$publication_token" || return 1
  fi

  # Rollback is code/config-only: it never provisions, downgrades or restores
  # the OS Node runtime. CI provisioned Node24 before the transaction, so the
  # restored release (and its own installer, when it carries the runtime
  # guard) runs on the same provisioned Node24.
  printf 'Rollback runtime note: keeping the installed OS Node runtime; application rollback never restores or downgrades /usr/bin/node.\n'
  printf 'Rolling Hub2 back to %s\n' "$previous_sha"
  if run_root test -f "$TRANSACTION_DIR/candidate-port"; then
    git -C "$REPO" checkout --detach "$previous_sha" || return 1
  else
    git -C "$REPO" checkout --detach --force "$previous_sha" || return 1
    install_release_dependencies || return 1
  fi

  caddy_mode=full
  if run_root test -f "$TRANSACTION_DIR/caddy-mode"; then
    caddy_mode="$(read_root_file "$TRANSACTION_DIR/caddy-mode")"
  fi
  case "$caddy_mode" in
    full) ;;
    hub-only) ;;
    *) printf 'ERROR: rollback metadata has an invalid caddy mode.\n' >&2; return 1 ;;
  esac

  vars_present="$(read_root_file "$TRANSACTION_DIR/dev-vars-present")"
  case "$vars_present" in
    yes)
      run_root install -o alexey -g alexey -m 600 \
        "$TRANSACTION_DIR/dev.vars.previous" "$REPO/.dev.vars" || return 1
      ;;
    no)
      run_root rm -f -- "$REPO/.dev.vars" || return 1
      ;;
    *) printf 'ERROR: rollback metadata for .dev.vars is invalid.\n' >&2; return 1 ;;
  esac

  if run_root test -f "$TRANSACTION_DIR/candidate-port"; then
    rollback_slot_switch || return 1
    remove_transaction_state "${publication_token:-}" || return 1
    printf 'Rollback completed: previous Hub slot and protected configuration restored.\n'
    return 0
  fi

  # Always suppress edge writes from old installers, which may own Caddyfile.
  run_root bash "$REPO/deploy/vm/install-hub2-node.sh" --hub-only || return 1
  if run_root test -f "$TRANSACTION_DIR/cli-legacy-present"; then
    legacy_snapshot="$(read_root_file "$TRANSACTION_DIR/cli-legacy-present")" || return 1
    case "$legacy_snapshot" in
      yes)
        restore_dir="$(run_root mktemp -d "$TMPDIR/cli-rollback.XXXXXXXX")" || return 1
        run_root cp -a -- "$TRANSACTION_DIR/cli-legacy.previous" "$restore_dir/cli" || return 1
        run_root rm -rf -- "$LEGACY_CLI_DIR" || return 1
        run_root mv -T -- "$restore_dir/cli" "$LEGACY_CLI_DIR" || return 1
        run_root rmdir -- "$restore_dir" || return 1
        ;;
      no) run_root rm -rf -- "$LEGACY_CLI_DIR" || return 1 ;;
      *) printf 'ERROR: invalid legacy CLI rollback metadata.\n' >&2; return 1 ;;
    esac
  fi

  if [[ "$caddy_mode" == full ]]; then
    site_present="$(read_root_file "$TRANSACTION_DIR/hub-site-present")"
    case "$site_present" in
      yes)
        run_root install -o root -g root -m 644 \
          "$TRANSACTION_DIR/hub.caddy.previous" "$CADDY_SITE" || return 1
        ;;
      no) run_root rm -f -- "$CADDY_SITE" || return 1 ;;
      *) printf 'ERROR: invalid Hub site rollback metadata.\n' >&2; return 1 ;;
    esac
    validate_shared_caddyfile || return 1
    run_root systemctl reload caddy || return 1
  fi
  run_root systemctl restart agent-hub-hub2.service || return 1
  run_root systemctl is-active --quiet agent-hub-hub2.service || return 1
  wait_for_hub_health || return 1

  remove_transaction_state "${publication_token:-}" || return 1
  if [[ "$caddy_mode" == full ]]; then
    printf 'Rollback completed: previous Hub2 release, .dev.vars, and Hub site restored; shared Caddyfile untouched.\n'
  else
    printf 'Rollback completed: previous Hub2 release and .dev.vars restored; Caddy was left untouched.\n'
  fi
}

# Intake 9a03d59a: a green main candidate deploys when it is main's tip, or
# when it is on main and strictly newer than the live release. Requiring the
# exact tip starved production: while main advanced faster than CI, every green
# run skipped and the live release (and CLI manifest) froze. The deploy lock
# and the CI production queue serialize candidates, and the "newer than live"
# rule stops an older queued candidate from rolling the release backwards.
candidate_is_deployable() {
  local deploy_sha="$1" main_sha="$2" live_sha
  [[ "$deploy_sha" == "$main_sha" ]] && return 0
  git -C "$REPO" merge-base --is-ancestor "$deploy_sha" "$main_sha" 2>/dev/null || return 1
  live_sha="$(git -C "$REPO" rev-parse --verify HEAD 2>/dev/null)" || return 0
  [[ "$live_sha" != "$deploy_sha" ]] || return 1
  git -C "$REPO" merge-base --is-ancestor "$live_sha" "$deploy_sha" 2>/dev/null
}

apply_release() {
  local deploy_sha="$1" release_mode="$2" caddy_mode="$3" cli_mode="$4" provision_arg="${5:-}" qualified_previous_sha="${6:-}" previous_sha main_sha local_status publication_token schema_mode
  local -a asset_args=()
  local previous_port="" candidate_port=""
  [[ "$deploy_sha" =~ ^[0-9a-f]{40}$ ]] || fail "deploy SHA must be a full lowercase Git commit SHA"
  [[ "$release_mode" == bootstrap || "$release_mode" == active ]] \
    || fail "release mode must be bootstrap or active"
  [[ "$caddy_mode" == full || "$caddy_mode" == hub-only ]] \
    || fail "caddy mode must be full or hub-only"
  [[ "$cli_mode" == legacy || ( "$cli_mode" == matched-cli && "$release_mode" == active ) ]] \
    || fail "matched CLI publication requires an active deploy"
  [[ "$provision_arg" == "" || "$provision_arg" == provision-node24 ]] \
    || fail "the only optional trailing apply argument is provision-node24"
  if [[ "$provision_arg" == provision-node24 || -n "$qualified_previous_sha" ]]; then
    [[ "$qualified_previous_sha" =~ ^(none|[0-9a-f]{40})$ ]] \
      || fail "qualified previous release SHA must be 'none' or a full lowercase Git commit SHA"
  fi
  [[ -d "$REPO/.git" ]] || fail "Hub repository checkout is missing: $REPO"
  cd "$REPO" || fail "cannot enter Hub repository checkout: $REPO"
  [[ -f "$REPO/.dev.vars" ]] \
    || fail "refusing an unrollbackable deploy because the existing Hub release vars are missing"

  # This is inside the VM lock, after CI's earlier check and just before
  # preflight. Exit 78 means the transaction never started.
  git -C "$REPO" fetch --quiet --no-tags origin refs/heads/main
  main_sha="$(git -C "$REPO" rev-parse --verify FETCH_HEAD)"
  if ! candidate_is_deployable "$deploy_sha" "$main_sha"; then
    printf 'Skipping superseded candidate %s (main is %s; not newer than the live release).\n' "$deploy_sha" "$main_sha"
    return 78
  fi
  run_root test ! -e "$TRANSACTION_DIR" \
    || fail "an earlier deploy transaction is still pending; resolve its rollback first"
  if [[ -n "$SLOT_ROOT" ]]; then
    if [[ "$caddy_mode" == full ]]; then
      previous_port="$(active_port)"
      if [[ "$previous_port" == 8791 ]]; then candidate_port=8792; else candidate_port=8791; fi
      run_root test -f "$CADDY_SITE" || fail "staged deployment requires an existing Hub Caddy site"
    elif run_root test -f "$SLOT_ROOT/active-port"; then
      fail "the selected Hub slot requires a full deployment for the Caddy handoff"
    fi
  fi
  if [[ "$release_mode" == active ]]; then preflight_service_credential "$deploy_sha"; fi
  local_status="$(git -C "$REPO" status --porcelain --untracked-files=all)"
  [[ -z "$local_status" ]] \
    || fail "refusing deployment because the VM checkout has uncommitted files"

  previous_sha="$(git -C "$REPO" rev-parse HEAD)"
  [[ "$previous_sha" =~ ^[0-9a-f]{40}$ ]] || fail "current VM revision is not a full commit SHA"
  git -C "$REPO" merge-base --is-ancestor "$previous_sha" "$deploy_sha" \
    || fail "requested deploy commit does not advance the live revision: $previous_sha"
  if [[ -n "$qualified_previous_sha" && "$qualified_previous_sha" != "$previous_sha" ]]; then
    fail "current VM revision $previous_sha does not match the Node24-qualified previous release $qualified_previous_sha; refusing to provision or mutate before re-qualifying $previous_sha on Node24"
  fi

  mkdir -p "$TMPDIR"
  chmod 750 "$TMPDIR"
  if [[ "$caddy_mode" == full ]]; then
    CANDIDATE_CADDY="$(mktemp "$TMPDIR/hub-caddy-site.XXXXXX")"
    git -C "$REPO" show "${deploy_sha}:deploy/hub.caddy" > "$CANDIDATE_CADDY" \
      || fail "requested revision has no deploy/hub.caddy"
    validate_hub_caddyfile "$CANDIDATE_CADDY" \
      || fail "candidate Hub site must validate and retain the Hub upstream"
  fi

  if [[ "$caddy_mode" == full ]]; then
    validate_shared_caddyfile || fail "shared Caddyfile must import /etc/caddy/sites/*.caddy; aws-infra owns that migration"
  fi

  SCHEMA_PREFLIGHT="$(mktemp "$TMPDIR/hub-schema-preflight.XXXXXX")"
  git -C "$REPO" show "${deploy_sha}:scripts/schema-rollback-preflight.py" > "$SCHEMA_PREFLIGHT" \
    || fail "candidate has no reviewed schema rollback preflight"
  chmod 600 "$SCHEMA_PREFLIGHT"
  schema_mode="$(run_root python3 "$SCHEMA_PREFLIGHT" --repo "$REPO" \
    --previous "$previous_sha" --candidate "$deploy_sha" --data-dir "$DB_DIR" --print-mode)" \
    || fail "candidate cannot be safely rolled back against the current databases"
  [[ "$schema_mode" == defer || "$schema_mode" == apply ]] || fail "invalid schema preflight result"
  printf 'Schema rollback preflight passed; migration mode=%s.\n' "$schema_mode"

  # Runtime phase, still under this transaction's single deploy lock, after
  # all read-only Caddy/schema preconditions and before any candidate checkout,
  # npm dependency mutation, transaction state or unit/config write. When CI
  # passed the provision-node24 token, the staged candidate provisioner runs
  # here so package and application effects share one lock owner; a competing
  # transaction cannot acquire the lock between package verification and the
  # app stage. The guard afterwards binds every later stage to the provisioned
  # runtime. Existing schema-transaction fixtures run in test mode without a
  # runtime fixture and without the token, so those paths stay unchanged.
  if [[ "$provision_arg" == provision-node24 ]]; then
    provision_node24_runtime "$deploy_sha"
  fi
  if [[ "${AGENT_HUB_DEPLOY_TEST_MODE:-0}" == 1 && -z "${AGENT_HUB_NODE24_TEST_SERVICE_NODE:-}" ]]; then
    printf 'Node24 runtime guard skipped: test mode without a AGENT_HUB_NODE24_TEST_SERVICE_NODE fixture.\n'
  else
    require_node24_runtime
  fi

  run_root install -d -o root -g root -m 700 "$TRANSACTION_DIR"
  publication_token="$(python3 -c 'import secrets; print(secrets.token_hex(16))')"
  POLICY_TRANSACTION_TOKEN="$publication_token"
  POLICY_SOURCE_SHA="$deploy_sha"
  write_root_file "$TRANSACTION_DIR/transaction-token" "$publication_token"
  run_root install -o root -g root -m 600 "$SCHEMA_PREFLIGHT" "$TRANSACTION_DIR/schema-preflight.py"
  write_root_file "$TRANSACTION_DIR/schema-mode" "$schema_mode"
  if [[ "$caddy_mode" == full ]]; then
    if run_root test -f "$CADDY_SITE"; then
      run_root cp -p -- "$CADDY_SITE" "$TRANSACTION_DIR/hub.caddy.previous"
      write_root_file "$TRANSACTION_DIR/hub-site-present" yes
    else
      write_root_file "$TRANSACTION_DIR/hub-site-present" no
    fi
  fi
  write_root_file "$TRANSACTION_DIR/previous.sha" "$previous_sha"
  write_root_file "$TRANSACTION_DIR/target.sha" "$deploy_sha"
  write_root_file "$TRANSACTION_DIR/caddy-mode" "$caddy_mode"
  if [[ -n "$candidate_port" ]]; then
    write_root_file "$TRANSACTION_DIR/previous-port" "$previous_port"
    write_root_file "$TRANSACTION_DIR/candidate-port" "$candidate_port"
  fi
  if [[ "$release_mode" == active ]]; then write_root_file "$TRANSACTION_DIR/policy-required" yes; fi
  if [[ -f "$REPO/.dev.vars" ]]; then
    run_root cp -p -- "$REPO/.dev.vars" "$TRANSACTION_DIR/dev.vars.previous"
    write_root_file "$TRANSACTION_DIR/dev-vars-present" yes
  else
    write_root_file "$TRANSACTION_DIR/dev-vars-present" no
  fi

  on_apply_error() {
    local original_status=$?
    trap - ERR
    if ! run_root test -f "$TRANSACTION_DIR/prepared"; then
      remove_transaction_state "$publication_token" || true
      exit "$original_status"
    fi
    printf 'ERROR: deploy failed; restoring the previous Hub2 release and protected configuration.\n' >&2
    if restore_previous_release; then
      printf 'Automatic rollback succeeded.\n' >&2
    else
      printf 'CRITICAL: automatic rollback failed; protected recovery state remains at %s.\n' \
        "$TRANSACTION_DIR" >&2
    fi
    exit "$original_status"
  }
  trap on_apply_error ERR
  if [[ "$cli_mode" == matched-cli ]]; then
    write_root_file "$TRANSACTION_DIR/cli-assets-required" yes
    if ! run_root test -L "$CLI_RELEASE_ROOT/current"; then
      if run_root test -L "$LEGACY_CLI_DIR"; then
        printf 'ERROR: legacy CLI directory is a symlink.\n' >&2
        false
      elif run_root test -d "$LEGACY_CLI_DIR"; then
        run_root cp -a -- "$LEGACY_CLI_DIR" "$TRANSACTION_DIR/cli-legacy.previous"
        write_root_file "$TRANSACTION_DIR/cli-legacy-present" yes
      elif run_root test -e "$LEGACY_CLI_DIR"; then
        printf 'ERROR: legacy CLI path is not a directory.\n' >&2
        false
      else
        write_root_file "$TRANSACTION_DIR/cli-legacy-present" no
      fi
    fi
  fi
  write_root_file "$TRANSACTION_DIR/prepared" yes
  if [[ "$cli_mode" == matched-cli ]]; then run_root sync -f "$TRANSACTION_DIR"; fi

  if [[ "$cli_mode" == matched-cli ]]; then asset_args+=(--keep-cli-assets); fi
  if [[ -n "$candidate_port" ]]; then
    if ! run_root test -f "$SLOT_ROOT/active-port"; then
      select_slot "$previous_port"
      ensure_legacy_boot_guard
    fi
    stage_candidate_slot "$candidate_port" "$deploy_sha" "$publication_token" \
      --release-mode "$release_mode" --schema-migrations "$schema_mode" "${asset_args[@]}"
    git -C "$REPO" fetch --quiet --no-tags origin refs/heads/main
    main_sha="$(git -C "$REPO" rev-parse --verify FETCH_HEAD)"
    if ! candidate_is_deployable "$deploy_sha" "$main_sha"; then
      printf 'Skipping superseded candidate %s (main is %s; not newer than the live release).\n' "$deploy_sha" "$main_sha"
      trap - ERR
      restore_previous_release || return 1
      return 78
    fi
    start_public_probe
    write_root_file "$TRANSACTION_DIR/edge-switch-started" yes
    run_root sync -f "$TRANSACTION_DIR"
    switch_slots "$previous_port" "$candidate_port" "$CANDIDATE_CADDY"
    finish_public_probe
    git -C "$REPO" checkout --detach "$deploy_sha"
    run_root install -o alexey -g alexey -m 600 \
      "$REPO/.local/releases/$deploy_sha-$publication_token/.dev.vars" "$REPO/.dev.vars"
  else
    git -C "$REPO" checkout --detach --force "$deploy_sha"
    install_release_dependencies
    if [[ "$caddy_mode" == full ]]; then
      run_root bash "$REPO/deploy/vm/install-hub2-node.sh" --release-mode "$release_mode" --schema-migrations "$schema_mode" "${asset_args[@]}"
    else
      run_root bash "$REPO/deploy/vm/install-hub2-node.sh" --release-mode "$release_mode" --hub-only --schema-migrations "$schema_mode" "${asset_args[@]}"
    fi
    run_root systemctl is-active --quiet agent-hub-hub2.service
    wait_for_hub_health
  fi
  run_root python3 "$TRANSACTION_DIR/schema-preflight.py" --repo "$REPO" \
    --previous "$previous_sha" --candidate "$deploy_sha" --data-dir "$DB_DIR" --print-mode >/dev/null
  if [[ "$release_mode" == active ]]; then
    exchange_service_credential "$deploy_sha"
    apply_canonical_policy
  fi
  write_root_file "$TRANSACTION_DIR/applied" "$(date -u '+%Y-%m-%dT%H:%M:%SZ')"
  trap - ERR
  if [[ "$schema_mode" == defer ]]; then
    printf 'Compatible bridge installed without the new schema migrations; a subsequent verified deploy can enable them.\n'
  fi
  printf 'Hub2 candidate %s installed; rollback state retained until public smoke checks pass.\n' "$deploy_sha"
}

publish_cli_release() {
  local deploy_sha="$1" digest="$2" publication_token publisher_dir
  [[ "$deploy_sha" =~ ^[0-9a-f]{40}$ && "$digest" =~ ^[0-9a-f]{64}$ ]] \
    || fail "publication requires a full commit and CI manifest SHA-256"
  run_root test -f "$TRANSACTION_DIR/applied" || fail "no applied Hub2 deploy to publish"
  run_root test -f "$TRANSACTION_DIR/cli-assets-required" || fail "the applied deploy did not request matched CLI assets"
  [[ "$(read_root_file "$TRANSACTION_DIR/target.sha")" == "$deploy_sha" && "$(git -C "$REPO" rev-parse HEAD)" == "$deploy_sha" ]] \
    || fail "publication commit must match the applied Hub2 deploy"
  local port attempt health_body="" healthy=0 health_rc=0
  port="$(active_port)"
  for ((attempt = 1; attempt <= 15; attempt++)); do
    run_root systemctl is-active --quiet "$(slot_unit "$port")"
    if health_body="$(curl -fsS --max-time 5 "http://127.0.0.1:$port/health" 2>/dev/null)" &&
      [[ -n "$health_body" ]]; then
      health_rc=0
      python3 -c '
import json, sys
try:
    health = json.loads(sys.argv[1])
except ValueError:
    sys.exit(1)
if not isinstance(health, dict):
    sys.exit(1)
if health.get("ok") is True and health.get("service") == "hub2":
    sys.exit(0)
sys.exit(2)
' "$health_body" 2>/dev/null || health_rc=$?
      if ((health_rc == 0)); then
        healthy=1
        break
      elif ((health_rc == 2)); then
        # Valid JSON response from /health that is not active hub2 (e.g. bootstrap mode).
        break
      fi
    fi
    if ((attempt < 15)); then sleep 1; fi
  done
  [[ "$healthy" == 1 ]] || fail "the active Hub2 API must be healthy before release publication"

  publication_token="$(read_root_file "$TRANSACTION_DIR/transaction-token")"
  publisher_dir="$(publisher_directory "$publication_token")"
  if ! run_root test -f "$publisher_dir/ready"; then
    run_root install -d -m 700 "$publisher_dir/scripts"
    run_root install -m 600 -t "$publisher_dir/scripts" \
      "$REPO/scripts/"{publish-hub2-release.py,build-hub2-release.py,hub2-self-update.py}
    # Rollback can fence a delayed publisher even before it writes a receipt.
    write_root_file "$publisher_dir/ready" yes
    run_root sync -f "$TRANSACTION_DIR"
  fi
  run_root python3 "$publisher_dir/scripts/publish-hub2-release.py" --root "$CLI_RELEASE_ROOT" \
    stage --bundle "$TMPDIR/ci-cli-release-$deploy_sha" --commit "$deploy_sha" --manifest-sha256 "$digest"
  run_root python3 "$publisher_dir/scripts/publish-hub2-release.py" --root "$CLI_RELEASE_ROOT" \
    activate --commit "$deploy_sha" --manifest-sha256 "$digest" --receipt "$TRANSACTION_DIR/cli-assets.json" \
    --transaction-token "$publication_token"
}

commit_release() {
  local target_sha current_sha publication_token='' publisher_dir
  run_root test -f "$TRANSACTION_DIR/prepared" \
    || fail "no pending deploy transaction to finalize"
  run_root test -f "$TRANSACTION_DIR/target.sha" \
    || fail "pending deploy transaction is missing its target commit"
  target_sha="$(read_root_file "$TRANSACTION_DIR/target.sha")"
  current_sha="$(git -C "$REPO" rev-parse HEAD)"
  [[ "$target_sha" == "$current_sha" ]] \
    || fail "current revision does not match the pending deploy transaction"
  if run_root test -f "$TRANSACTION_DIR/transaction-token"; then
    publication_token="$(read_root_file "$TRANSACTION_DIR/transaction-token")"
  fi
  if run_root test -f "$TRANSACTION_DIR/cli-assets-required"; then
    publisher_dir="$(publisher_directory "$publication_token")"
    run_root test -f "$publisher_dir/ready" || fail "the matched CLI assets were not published"
    run_root test -f "$TRANSACTION_DIR/cli-assets.json" || fail "the matched CLI assets were not published"
  fi
  if run_root test -f "$TRANSACTION_DIR/policy-required"; then
    run_root test -f "$TRANSACTION_DIR/policy-apply-started" || fail "canonical policy application was not verified"
    # The helper seals a durable committed fence under its receipt lock. Any
    # later finalization failure is forward-only: retain candidate and retry
    # commit, rather than permit a delayed privileged rollback to undo policy.
    policy_recovery commit || fail "canonical policy could not be committed; recovery state retained"
  fi
  if run_root test -f "$TRANSACTION_DIR/cli-assets-required"; then
    run_root python3 "$publisher_dir/scripts/publish-hub2-release.py" --root "$CLI_RELEASE_ROOT" \
      commit --receipt "$TRANSACTION_DIR/cli-assets.json" --transaction-token "$publication_token" \
      || fail "the matched CLI assets were not published or are no longer active"
  fi
  if run_root test -f "$TRANSACTION_DIR/previous-port"; then
    local previous_unit
    previous_unit="$(slot_unit "$(read_root_file "$TRANSACTION_DIR/previous-port")")"
    run_root systemctl disable "$previous_unit" || fail "could not retire the previous Hub slot"
  fi
  remove_transaction_state "$publication_token"
  printf 'Public smokes passed; deploy rollback state released for %s.\n' "$target_sha"
}

operation="${1:-}"
if [[ "$operation" =~ ^(apply|publish|rollback|commit)$ ]]; then
  [[ -d "$REPO/.git" ]] || fail "Hub repository checkout is missing: $REPO"
  mkdir -p "$TMPDIR"
  exec 9>>"$TMPDIR/.deploy-transaction.lock"
  flock -n 9 || fail "another Hub2 deploy transaction operation is running"
  # Capture identity once. A privileged child surviving this shell must never
  # read a later same-SHA transaction's token/receipt from the reused directory.
  if run_root test -f "$TRANSACTION_DIR/transaction-token"; then
    POLICY_TRANSACTION_TOKEN="$(read_root_file "$TRANSACTION_DIR/transaction-token")"
    POLICY_SOURCE_SHA="$(read_root_file "$TRANSACTION_DIR/target.sha")"
  fi
  if [[ -n "$SLOT_ROOT" ]]; then
    serving_port="$(active_port)" || fail "invalid active Hub slot"
    POLICY_URL="http://127.0.0.1:$serving_port"
  fi
  # Bash defers these traps while waiting for a synchronous child. In
  # particular, an SSH disconnect must not release the lock while sudo's
  # installer or publisher is still writing.
  trap 'exit 129' HUP
  trap 'exit 130' INT
  trap 'exit 143' TERM
fi
case "$operation" in
  apply)
    [[ $# -ge 3 && $# -le 7 ]] \
      || fail "usage: $0 apply <full-commit-sha> <bootstrap|active> [full|hub-only] [legacy|matched-cli] [provision-node24] [qualified-previous-sha|none]"
    apply_release "$2" "$3" "${4:-full}" "${5:-legacy}" "${6:-}" "${7:-}"
    ;;
  rollback)
    [[ $# == 1 ]] || fail "usage: $0 rollback"
    restore_previous_release
    ;;
  publish)
    [[ $# == 3 ]] || fail "usage: $0 publish <full-commit-sha> <CI-manifest-sha256>"
    publish_cli_release "$2" "$3"
    ;;
  commit)
    [[ $# == 1 ]] || fail "usage: $0 commit"
    commit_release
    ;;
  current-sha)
    # Read-only deployed-release identity for the forward Node24
    # compatibility probe. Takes no deploy lock: it never mutates anything.
    [[ $# == 1 ]] || fail "usage: $0 current-sha"
    [[ -d "$REPO/.git" ]] || { printf 'none\n'; exit 0; }
    deployed_sha="$(git -C "$REPO" rev-parse HEAD 2>/dev/null)" || deployed_sha="none"
    [[ "$deployed_sha" =~ ^[0-9a-f]{40}$ ]] || deployed_sha="none"
    printf '%s\n' "$deployed_sha"
    ;;
  *)
    fail "operation must be apply, publish, rollback, commit, or current-sha"
    ;;
esac
