# Native macOS inference service

This directory defines, but does not claim to deploy, one native `llama-server` process for the
private inference endpoint. The host holds one selected model weight file and ephemeral request
context only. It must not receive member records, application storage, prompt logs, a second always-on
model server, or public ingress.

The checked template is deliberately inert. Installation replaces path, address, and port
placeholders; it never inserts a token, key, certificate, or model identifier. `llama-server`
reports the model identifier, and clients use that exact value. Do not add or pass a model-alias
option.

## Files and prerequisites

- `org.memberintelligence.llama-server.plist` is the system `launchd` template.
- `validate_service.py` validates both the inert template and a rendered plist without contacting a
  server.
- `smoke.py` checks verified TLS, authenticated health and completion requests, unauthenticated
  rejection, and single-model discovery without printing any response body.

Build a reviewed, pinned llama.cpp revision natively with OpenSSL support. Do not download a model
at service start:

```bash
cmake -S <reviewed-llama.cpp-checkout> -B <build-directory> -DLLAMA_OPENSSL=ON
cmake --build <build-directory> --config Release --target llama-server
```

Record the selected revision for the later #575 evidence run. Before installation, a Mac
administrator must create the hidden local user and group `_mipinference` under the site's account
policy. They must have no password, login shell, home directory, Secure Token, sudo rule, or
membership in `admin`. Verify the boundary rather than assuming it:

```bash
id _mipinference
if id -Gn _mipinference | tr ' ' '\n' | grep -qx admin; then
  echo '_mipinference must not be an administrator' >&2
  exit 1
fi
dscl . -read /Users/_mipinference UserShell NFSHomeDirectory
```

Use these fixed locations. The model filename is an operator choice, not a logical model name:

```text
/usr/local/libexec/mip-inference/llama-server
/usr/local/var/mip-inference/models/<selected-model-file>.gguf
/usr/local/etc/mip-inference/tls.crt
/usr/local/etc/mip-inference/tls.key
/usr/local/etc/mip-inference/api-token
/Library/LaunchDaemons/org.memberintelligence.llama-server.plist
```

Install the reviewed binary and already-obtained model with root-owned, service-readable
permissions. Obtain the certificate and key through the operator PKI; its SAN must cover the
approved private interface address. None of these files belongs in this repository.

```bash
sudo install -d -o root -g wheel -m 0755 /usr/local/libexec/mip-inference
sudo install -d -o root -g _mipinference -m 0750 \
  /usr/local/var/mip-inference/models /usr/local/etc/mip-inference
sudo install -o root -g wheel -m 0555 <built-llama-server> \
  /usr/local/libexec/mip-inference/llama-server
sudo install -o root -g _mipinference -m 0440 <selected-model-file>.gguf \
  /usr/local/var/mip-inference/models/<selected-model-file>.gguf
sudo install -o root -g _mipinference -m 0440 <issued-certificate.pem> \
  /usr/local/etc/mip-inference/tls.crt
sudo install -o root -g _mipinference -m 0440 <issued-private-key.pem> \
  /usr/local/etc/mip-inference/tls.key
umask 077
mip_token_staging=$(mktemp /private/tmp/mip-inference-token.XXXXXX)
trap 'rm -f "$mip_token_staging"' EXIT
openssl rand -hex 32 >"$mip_token_staging"
sudo install -o root -g _mipinference -m 0440 "$mip_token_staging" \
  /usr/local/etc/mip-inference/api-token
rm -f "$mip_token_staging"
trap - EXIT
```

The token file contains one token on one line. The service reads it with `--api-key-file`, so the
credential is neither in the plist nor in the process argument list. Distribute the same token and
private CA certificate to the application host through the approved secret channel. Never paste a
token into a command line, ticket, log, or evidence file.

## Render, validate, and install

Set `mip_private_bind` to the exact address on the approved private interface. Do not use a DNS
wildcard, loopback, `0.0.0.0`, `::`, or a public address. The validator accepts only RFC1918 IPv4 or
unique-local IPv6. Confirm the address belongs to this Mac and that the network ACL permits the
application mini only.

```bash
mip_repo_root=$(git rev-parse --show-toplevel)
mip_template="$mip_repo_root/ops/inference/macos/org.memberintelligence.llama-server.plist"
mip_rendered=$(mktemp /private/tmp/org.memberintelligence.llama-server.plist.XXXXXX)
trap 'rm -f "$mip_rendered"' EXIT
mip_private_bind='<approved-private-interface-address>'
mip_port='8443'

ifconfig | grep -F "$mip_private_bind" >/dev/null
cp "$mip_template" "$mip_rendered"
/usr/libexec/PlistBuddy -c \
  'Set :ProgramArguments:0 /usr/local/libexec/mip-inference/llama-server' "$mip_rendered"
/usr/libexec/PlistBuddy -c \
  'Set :ProgramArguments:2 /usr/local/var/mip-inference/models/<selected-model-file>.gguf' \
  "$mip_rendered"
/usr/libexec/PlistBuddy -c "Set :ProgramArguments:4 $mip_private_bind" "$mip_rendered"
/usr/libexec/PlistBuddy -c "Set :ProgramArguments:6 $mip_port" "$mip_rendered"
/usr/libexec/PlistBuddy -c \
  'Set :ProgramArguments:8 /usr/local/etc/mip-inference/tls.crt' "$mip_rendered"
/usr/libexec/PlistBuddy -c \
  'Set :ProgramArguments:10 /usr/local/etc/mip-inference/tls.key' "$mip_rendered"
/usr/libexec/PlistBuddy -c \
  'Set :ProgramArguments:12 /usr/local/etc/mip-inference/api-token' "$mip_rendered"

plutil -lint "$mip_rendered"
python3 "$mip_repo_root/ops/inference/macos/validate_service.py" --rendered "$mip_rendered"
sudo install -o root -g wheel -m 0644 "$mip_rendered" \
  /Library/LaunchDaemons/org.memberintelligence.llama-server.plist
```

Before every start, recheck file ownership and permissions. Refuse to start if any check fails:

```bash
sudo -u _mipinference test -x /usr/local/libexec/mip-inference/llama-server
sudo -u _mipinference test -r \
  /usr/local/var/mip-inference/models/<selected-model-file>.gguf
sudo -u _mipinference test -r /usr/local/etc/mip-inference/tls.crt
sudo -u _mipinference test -r /usr/local/etc/mip-inference/tls.key
sudo -u _mipinference test -r /usr/local/etc/mip-inference/api-token
test "$(stat -f '%OLp' /usr/local/etc/mip-inference/tls.key)" = 440
test "$(stat -f '%OLp' /usr/local/etc/mip-inference/api-token)" = 440
```

`--log-disable` plus `/dev/null` stdout/stderr paths prevents request bodies and prompts from
entering persistent service logs. `--no-webui`, `--no-slots`, and `--no-cache-prompt` remove
unneeded prompt-bearing surfaces; `--offline` prevents runtime downloads. Keep these flags intact.
Use `launchctl print` and the body-silent smoke instead of enabling request logging. If debugging
requires foreground logs, first stop all traffic and use synthetic input only.

## Start, verify, and operate

```bash
sudo launchctl bootstrap system \
  /Library/LaunchDaemons/org.memberintelligence.llama-server.plist
sudo launchctl print system/org.memberintelligence.llama-server

python3 "$mip_repo_root/ops/inference/macos/smoke.py" \
  --base-url "https://$mip_private_bind:$mip_port" \
  --ca-certificate <private-ca-certificate.pem> \
  --token-file /usr/local/etc/mip-inference/api-token
```

The smoke exits successfully only after an authenticated TLS health request, a 401/403 for an
unauthenticated completion, exact single-model ID discovery, and an authenticated completion. It
does not print or persist response bodies. Configure MIP with `local/<server_model_id>` using the
exact `server_model_id` printed by the passing smoke; `local/` is the adapter's transport namespace,
not a model alias. Upstream `llama-server` deliberately leaves `/health` public; the bearer header
on that call is therefore not an authorization assertion. The private bind and network ACL limit
health visibility, while the unauthenticated completion check proves the model operation is gated.

Normal operations are:

```bash
# Stop
sudo launchctl bootout system/org.memberintelligence.llama-server

# Start an already-installed definition
sudo launchctl bootstrap system \
  /Library/LaunchDaemons/org.memberintelligence.llama-server.plist

# Restart after replacing a certificate, key, or token file atomically
sudo launchctl kickstart -k system/org.memberintelligence.llama-server

# Status (never prints request bodies)
sudo launchctl print system/org.memberintelligence.llama-server
```

After a token or certificate rotation, rerun the smoke and update the application-host secret or CA
through the approved secret channel. A failed smoke is a stop condition; do not route traffic.

## Loopback rehearsal before production hardware exists

This procedure validates an SSL-enabled local build, authentication, and the smoke client on any
test Mac. It is not deployment or benchmark evidence. Supply an already-present test GGUF; do not
download one in this procedure. All generated credentials are temporary and removed on exit.

```bash
mip_repo_root=$(git rev-parse --show-toplevel)
mip_loopback_dir=$(mktemp -d /private/tmp/mip-inference-loopback.XXXXXX)
umask 077
trap 'test -z "${mip_loopback_pid:-}" || kill "$mip_loopback_pid" 2>/dev/null || true; rm -rf "$mip_loopback_dir"' EXIT
openssl req -x509 -newkey rsa:2048 -nodes -days 1 \
  -subj '/CN=localhost' -addext 'subjectAltName=DNS:localhost,IP:127.0.0.1' \
  -keyout "$mip_loopback_dir/tls.key" -out "$mip_loopback_dir/tls.crt" >/dev/null 2>&1
openssl rand -hex 32 >"$mip_loopback_dir/api-token"
chmod 0600 "$mip_loopback_dir/api-token" "$mip_loopback_dir/tls.key"

<built-llama-server> \
  --model <test-model-file>.gguf \
  --host 127.0.0.1 --port 18443 \
  --ssl-cert-file "$mip_loopback_dir/tls.crt" \
  --ssl-key-file "$mip_loopback_dir/tls.key" \
  --api-key-file "$mip_loopback_dir/api-token" \
  --no-webui --no-slots --no-cache-prompt --offline --log-disable \
  >/dev/null 2>&1 &
mip_loopback_pid=$!

# Model loading can take time. Repeat only this command until it passes or the process exits.
python3 "$mip_repo_root/ops/inference/macos/smoke.py" \
  --base-url https://127.0.0.1:18443 \
  --ca-certificate "$mip_loopback_dir/tls.crt" \
  --token-file "$mip_loopback_dir/api-token"
```

## Rollback

Before replacing a working plist or binary, copy those two non-secret files into a root-only,
date-stamped directory under `/usr/local/var/mip-inference/rollback/`. Do not copy the token, TLS
key, certificate, model, request, or response there. To roll back, stop the service, reinstall the
reviewed prior binary and plist, validate the restored plist, start it, and rerun the smoke:

```bash
sudo launchctl bootout system/org.memberintelligence.llama-server
sudo install -o root -g wheel -m 0555 <prior-llama-server> \
  /usr/local/libexec/mip-inference/llama-server
sudo install -o root -g wheel -m 0644 <prior-rendered-plist> \
  /Library/LaunchDaemons/org.memberintelligence.llama-server.plist
plutil -lint /Library/LaunchDaemons/org.memberintelligence.llama-server.plist
python3 "$mip_repo_root/ops/inference/macos/validate_service.py" --rendered \
  /Library/LaunchDaemons/org.memberintelligence.llama-server.plist
sudo launchctl bootstrap system \
  /Library/LaunchDaemons/org.memberintelligence.llama-server.plist
```

On a first installation with no prior version, rollback means `bootout` and removal of only the
installed plist. Keep the issue open and report the failure; never describe this template or the
loopback rehearsal as proof that the Mac Studio is deployed.
