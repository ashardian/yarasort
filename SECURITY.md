# Security policy

## Supported versions

Security fixes are expected to target the latest published YaraSort release. Older releases may not receive fixes.

## Reporting a vulnerability

Please do not publish exploitable details in a public issue. Use GitHub's private vulnerability reporting feature for this repository if it is enabled. If it is not enabled, open a minimal issue asking the maintainer to provide a private reporting channel; do not include exploit steps or private user data in that issue.

## Security-sensitive areas

YaraSort reads and moves local files. Reports involving path traversal, symlink handling, overwrite behavior, permission changes, journal exposure, command execution, unsafe configuration parsing, or unauthorized file access should be treated as high priority.

## Data-safety expectations

YaraSort is not a backup utility. Its move journal is not yet a durable write-ahead log, so it cannot guarantee automatic recovery from every power loss or process crash. Users should maintain independent backups before bulk file operations.
