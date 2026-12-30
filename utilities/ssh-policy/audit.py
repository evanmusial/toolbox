#!/usr/bin/env python3
"""Read-only checks for local OpenSSH ECDSA / NIST P-256 exclusions."""

import argparse
import base64
import glob
import os
from pathlib import Path
import re
import shlex
import struct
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
CLIENT_POLICY = HEADER + "Host *\n" + "".join(
    "    " + line + "\n" for line in POLICY.splitlines()
) + "\n"
SERVER_POLICY = HEADER + POLICY + "\n" + """HostKey /etc/ssh/ssh_host_ed25519_key
HostKey /etc/ssh/ssh_host_rsa_key
"""
FIELDS = {
    "hostkeyalgorithms", "pubkeyacceptedalgorithms",
    "hostbasedacceptedalgorithms", "casignaturealgorithms", "kexalgorithms",
}
SYSTEM_CLIENT = Path("/etc/ssh/ssh_config.d/00-no-ecdsa.conf")
SYSTEM_SERVER = Path("/etc/ssh/sshd_config.d/00-no-ecdsa.conf")
SERVER_KEYS = {
    "/etc/ssh/ssh_host_ed25519_key", "/etc/ssh/ssh_host_rsa_key",
}


def run(args, timeout=12):
    return subprocess.run(args, stdin=subprocess.DEVNULL, capture_output=True,
                          text=True, timeout=timeout)


def settings(output):
    result = {}
    for line in output.splitlines():
        key, _, value = line.partition(" ")
        result.setdefault(key.lower(), []).append(value.strip())
    return result


def ecdsa_entry(line):
    """Inspect the public key's encoded type, including authorized_keys options."""
    if not line.strip() or line.lstrip().startswith("#"):
        return False
    for kind, encoded in zip(line.split(), line.split()[1:]):
        if "ecdsa" not in kind:
            continue
        try:
            blob = base64.b64decode(encoded, validate=True)
            size = struct.unpack(">I", blob[:4])[0]
            if blob[4:4 + size].decode("ascii") == kind:
                return True
        except (ValueError, UnicodeError, struct.error):
            pass
    return False


def host_aliases(path, seen=None):
    seen = set() if seen is None else seen
    path = path.resolve()
    if path in seen or not path.is_file():
        return set()
    seen.add(path)
    result = set()
    for line in path.read_text().splitlines():
        words = shlex.split(line, comments=True)
        if not words:
            continue
        if words[0].lower() == "host":
            result.update(h for h in words[1:]
                          if not any(c in h for c in "*?[]!"))
        elif words[0].lower() == "include":
            for pattern in words[1:]:
                expanded = Path(os.path.expandvars(os.path.expanduser(pattern)))
                if not expanded.is_absolute():
                    expanded = Path.home() / ".ssh" / expanded
                for match in glob.glob(str(expanded)):
                    result.update(host_aliases(Path(match), seen))
    return result


class Audit:
    def __init__(self):
        self.failures = 0

    def check(self, label, passed, detail=""):
        print(("PASS " if passed else "FAIL ") + label +
              (": " + detail if detail else ""))
        if not passed:
            self.failures += 1
        return passed

    def algorithms(self, label, result):
        parsed = settings(result.stdout)
        missing = FIELDS - parsed.keys()
        forbidden = [key + "=" + name for key in FIELDS
                     for value in parsed.get(key, [])
                     for name in value.split(",")
                     if "ecdsa" in name.lower() or "nistp256" in name.lower()]
        passed = result.returncode == 0 and not missing and not forbidden
        affected = sorted({item.partition("=")[0] for item in forbidden})
        detail = ((str(len(forbidden)) + " forbidden entries in " + ", ".join(affected))
                  if forbidden else "") or (
            "missing " + ", ".join(sorted(missing)) if missing else
            "all five algorithm lists exclude ECDSA / P-256")
        if result.returncode:
            detail = "command exit " + str(result.returncode)
        self.check(label, passed, detail)
        return parsed

    def managed_file(self, path, expected, prefix=False, root=False):
        try:
            contents = path.read_text()
            metadata = path.stat()
            passed = contents.startswith(expected) if prefix else contents == expected
            passed = passed and not path.is_symlink() and not metadata.st_mode & 0o022
            if root:
                passed = passed and metadata.st_uid == 0
            self.check("managed policy " + str(path), passed)
        except OSError as exc:
            self.check("managed policy " + str(path), False, str(exc))

    def live(self, port):
        host = "127.0.0.1"
        scan = run(["/usr/bin/ssh-keyscan", "-T", "4", "-p", str(port),
                    "-t", "ed25519,rsa", host])
        expected = {}
        for stem in ("ed25519", "rsa"):
            words = Path("/etc/ssh/ssh_host_" + stem + "_key.pub").read_text().split()
            expected[words[0]] = words[1]
        scanned = {}
        for line in scan.stdout.splitlines():
            if line.lstrip().startswith("#"):
                continue
            words = line.split()
            if len(words) >= 3:
                scanned[words[1]] = words[2]
        if not self.check("live Ed25519 / RSA host keys", scanned == expected,
                          "match the existing local public host keys" if scanned == expected
                          else "listener unavailable or unexpected host keys"):
            return
        rejected = run(["/usr/bin/ssh-keyscan", "-T", "4", "-p", str(port),
                        "-t", "ecdsa", host])
        self.check("live ECDSA host-key rejection", not any(
            ecdsa_entry(line) for line in rejected.stdout.splitlines()
        ))
        common = ["/usr/bin/ssh", "-vv", "-p", str(port),
                  "-oBatchMode=yes", "-oConnectTimeout=4", "-oConnectionAttempts=1",
                  "-oPreferredAuthentications=none", "-oIdentityFile=none",
                  "-oIdentityAgent=none", "-oStrictHostKeyChecking=yes",
                  "-oGlobalKnownHostsFile=/dev/null", "-oUpdateHostKeys=no"]
        supported = run(["/usr/bin/ssh", "-Q", "kex"])
        p256 = [name for name in supported.stdout.splitlines() if "nistp256" in name]
        self.check("P-256 negative-test coverage", supported.returncode == 0 and bool(p256))
        for kex in p256:
            probe = run(common + ["-F", "/dev/null",
                        "-oUserKnownHostsFile=/dev/null", "-oKexAlgorithms=" + kex,
                        "-oHostKeyAlgorithms=ssh-ed25519", host, "/usr/bin/true"])
            self.check("live key-exchange rejection " + kex,
                       probe.returncode == 255 and
                       "no matching key exchange method found" in probe.stderr.lower())
        with tempfile.TemporaryDirectory(prefix="ssh-policy-known-hosts-") as directory:
            trusted = Path(directory) / "known_hosts"
            endpoint = host if port == 22 else "[" + host + "]:" + str(port)
            trusted.write_text("".join(endpoint + " " + kind + " " + key + "\n"
                                       for kind, key in expected.items()))
            probe = run(common + ["-oUserKnownHostsFile=" + str(trusted),
                                  host, "/usr/bin/true"])
            selected = re.findall(r"kex: (?:host key )?algorithm: (\S+)", probe.stderr)
            passed = len(selected) >= 2 and "SSH2_MSG_NEWKEYS received" in probe.stderr
            passed = passed and all("ecdsa" not in name and "nistp256" not in name
                                    for name in selected)
            self.check("live default client / server handshake", passed,
                       ", ".join(selected))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true",
                        help="also probe this Mac's loopback SSH listener (no login)")
    args = parser.parse_args()
    if os.geteuid() == 0:
        parser.error("run as your normal user; user SSH configuration must not run as root")
    audit = Audit()
    home = Path.home()
    audit.managed_file(SYSTEM_CLIENT, CLIENT_POLICY, root=True)
    audit.managed_file(SYSTEM_SERVER, SERVER_POLICY, root=True)
    audit.managed_file(home / ".ssh/config", CLIENT_POLICY, prefix=True)
    for name in ("authorized_keys", "known_hosts", "known_hosts.old"):
        path = home / ".ssh" / name
        if not path.exists():
            print("SKIP absent " + str(path))
            continue
        entries = [str(i) for i, line in enumerate(path.read_text().splitlines(), 1)
                   if ecdsa_entry(line)]
        audit.check("ECDSA entries in " + name, not entries,
                    "lines " + ", ".join(entries) if entries else "none")
    aliases = host_aliases(home / ".ssh/config")
    for host in sorted(aliases | {"ssh-policy-audit.invalid"}):
        audit.algorithms("client " + host, run(["/usr/bin/ssh", "-G", host]))
    audit.algorithms("system client defaults", run([
        "/usr/bin/ssh", "-G", "-F", "/etc/ssh/ssh_config", "ssh-policy-audit.invalid",
    ]))
    # A temporary Ed25519 key permits unprivileged policy expansion. It is never
    # installed, offered to a listener, or substituted for a real server key.
    with tempfile.TemporaryDirectory(prefix="ssh-policy-parse-") as directory:
        key = Path(directory) / "temporary_ed25519"
        generated = run(["/usr/bin/ssh-keygen", "-q", "-t", "ed25519", "-N", "",
                         "-f", str(key)])
        if not audit.check("server policy validation key", generated.returncode == 0):
            return 1
        result = run(["/usr/sbin/sshd", "-T", "-h", str(key), "-C",
                      "user=" + home.name + ",host=localhost,addr=127.0.0.1"])
        server = audit.algorithms("server effective policy", result)
        hostkeys = set(server.get("hostkey", [])) - {str(key)}
        audit.check("server host-key paths", hostkeys == SERVER_KEYS,
                    ", ".join(sorted(hostkeys)))
        if args.live and result.returncode == 0:
            audit.live(int(server.get("port", ["22"])[0]))
    print("\n" + ("Audit failed: " + str(audit.failures) + " check(s)."
                   if audit.failures else "Audit passed."))
    return 1 if audit.failures else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        print("FAIL audit could not complete: " + str(exc), file=sys.stderr)
        sys.exit(2)
