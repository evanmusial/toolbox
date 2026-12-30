# Local OpenSSH policy audit

These tools exclude ECDSA signatures and NIST P-256 key exchange from macOS
OpenSSH. Existing RSA and Ed25519 identity keys remain usable. P-384/P-521
ECDH, Curve25519, and the default X25519 hybrid exchanges remain permitted.

Run the read-only audit as your normal user after macOS/OpenSSH updates or
configuration changes:

```sh
python3 utilities/ssh-policy/audit.py --live
```

The audit checks the managed files, the default client policy, each concrete
host alias found in the user configuration and its includes, server algorithm
policy, and active/old trust files. With `--live`, it probes only localhost:
Ed25519/RSA host keys must match the existing local public keys, ECDSA host
keys and each supported P-256 key exchange must fail, and the default client
must complete an allowed transport handshake. It does not log in or modify
`known_hosts`. Exit status is nonzero on drift or an incomplete check. Omit
`--live` when Remote Login is intentionally disabled.

Unprivileged server expansion uses a temporary Ed25519 validation key that
is deleted immediately. This checks policy, not readability of the real
private host keys. Installation separately runs privileged `sshd -t` and
`sshd -T` with the real host keys. Wildcard/conditional client configurations
need representative additional host and connection contexts beyond the
concrete aliases checked here.

`install_system.py --user <local-account>` installs the two root-owned policy
files under `/etc/ssh/{ssh_config.d,sshd_config.d}`. Run it with administrator
access. It snapshots prior files under `/var/root/ssh-policy-backups`, writes
atomically, validates syntax and effective algorithms, and rolls back its
writes on validation failure. It preserves all host private keys and does
not terminate existing sessions. User configuration and trust cleanup are
performed separately with their own backups.

This is a reusable manual audit, not a scheduled job. OpenSSH command-line
overrides, alternate configuration files, and independent SSH implementations
can bypass these configuration defaults. `ssh -Q` lists compiled-in support;
use `ssh -G` and `sshd -T` to inspect the effective policy.
