#!/usr/bin/env python3
"""Install the local OpenSSH restrictions; requires macOS administrator access."""

import argparse
import datetime
import hashlib
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile


POLICY = """HostKeyAlgorithms -*ecdsa*
PubkeyAcceptedAlgorithms -*ecdsa*
HostbasedAcceptedAlgorithms -*ecdsa*
CASignatureAlgorithms -*ecdsa*
KexAlgorithms -*nistp256*
"""
HEADER = "# Local OpenSSH policy: exclude ECDSA and NIST P-256.\n"
CLIENT = HEADER + "Host *\n" + "".join(
    "    " + line + "\n" for line in POLICY.splitlines()
) + "\n"
SERVER = HEADER + POLICY + "\n" + """HostKey /etc/ssh/ssh_host_ed25519_key
HostKey /etc/ssh/ssh_host_rsa_key
"""
TARGETS = {
    Path("/etc/ssh/ssh_config.d/00-no-ecdsa.conf"): CLIENT.encode(),
    Path("/etc/ssh/sshd_config.d/00-no-ecdsa.conf"): SERVER.encode(),
}
FIELDS = {"hostkeyalgorithms", "pubkeyacceptedalgorithms",
          "hostbasedacceptedalgorithms", "casignaturealgorithms", "kexalgorithms"}


def checked(args):
    result = subprocess.run(args, capture_output=True, text=True, timeout=15,
                            stdin=subprocess.DEVNULL)
    if result.returncode:
        raise RuntimeError("command failed: " + " ".join(args) + "\n" + result.stderr)
    return result.stdout


def validate_policy(output):
    parsed = {}
    for line in output.splitlines():
        key, _, value = line.partition(" ")
        parsed.setdefault(key.lower(), []).append(value)
    if FIELDS - parsed.keys():
        raise RuntimeError("effective configuration is missing algorithm lists")
    for key in FIELDS:
        for value in parsed[key]:
            if "ecdsa" in value.lower() or "nistp256" in value.lower():
                raise RuntimeError("forbidden algorithm in " + key)
    return parsed


def atomic_write(path, data, mode=0o644, uid=0, gid=0):
    descriptor, temporary = tempfile.mkstemp(prefix=".ssh-policy-", dir=str(path.parent))
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
            os.fchmod(stream.fileno(), mode)
            os.fchown(stream.fileno(), uid, gid)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--user", required=True, help="local account for effective server checks")
    args = parser.parse_args()
    if os.geteuid() != 0:
        parser.error("administrator access is required")
    checked(["/usr/sbin/sshd", "-t"])
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    backup = Path("/var/root/ssh-policy-backups") / stamp
    backup.mkdir(parents=True, mode=0o700)
    state = {}
    for target in TARGETS:
        if target.is_symlink():
            raise RuntimeError("refusing symlink: " + str(target))
        if not target.parent.is_dir():
            raise RuntimeError("missing OpenSSH include directory: " + str(target.parent))
        if target.exists():
            metadata = target.stat()
            data = target.read_bytes()
            saved = backup / (target.parent.name + ".before")
            saved.write_bytes(data)
            saved.chmod(0o600)
            state[target] = (data, stat.S_IMODE(metadata.st_mode),
                             metadata.st_uid, metadata.st_gid)
        else:
            state[target] = None
    manifest = {str(target): {
        "existed": original is not None,
        "sha256_before": hashlib.sha256(original[0]).hexdigest() if original else None,
        "sha256_after": hashlib.sha256(TARGETS[target]).hexdigest(),
    } for target, original in state.items()}
    (backup / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    changed = []
    try:
        for target, data in TARGETS.items():
            atomic_write(target, data)
            changed.append(target)
        checked(["/usr/sbin/sshd", "-t"])
        base = validate_policy(checked(["/usr/sbin/sshd", "-T"]))
        validate_policy(checked(["/usr/sbin/sshd", "-T", "-C",
                                "user=" + args.user + ",host=localhost,addr=127.0.0.1"]))
        validate_policy(checked(["/usr/bin/ssh", "-G", "-F", "/etc/ssh/ssh_config",
                                "ssh-policy-audit.invalid"]))
        expected = {"/etc/ssh/ssh_host_ed25519_key", "/etc/ssh/ssh_host_rsa_key"}
        if set(base.get("hostkey", [])) != expected:
            raise RuntimeError("unexpected server host-key paths")
    except BaseException:
        for target in reversed(changed):
            original = state[target]
            if original is None:
                target.unlink()
            else:
                atomic_write(target, *original)
        raise
    print("Installed and validated local SSH server / system-client policy.")
    print("Existing server host-key files were preserved.")
    print("System configuration backup: " + str(backup))
    print("No running sessions were terminated; new socket-activated connections read this policy.")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        print("Installation failed: " + str(exc), file=sys.stderr)
        sys.exit(1)
