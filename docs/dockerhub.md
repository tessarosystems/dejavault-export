<!-- Docker Hub short description (under 100 characters): Read only configuration export for Cisco Meraki, to JSON files that diff cleanly in git -->

# DejaVault Export

DejaVault Export is a free, open source command that saves the configuration of a Cisco Meraki
organization to a folder of JSON files. It talks to the Meraki Dashboard API with your API key and
sends only GET requests, so it reads your configuration and never changes anything in your dashboard.

It reads 253 configuration sections across organization settings, networks, configuration templates
and devices, and it saves the organization's change log for the last 365 days. Every file is written
with sorted keys, so if you keep the folder in git, the diff between two runs shows what changed.
Secrets such as wireless passwords, RADIUS secrets and SNMP communities are replaced with
`<redacted>` unless you ask for them.

## Run it

Make a read only API key in the Meraki dashboard first, as the README explains. Then run the image
from the folder where you want the export to land:

```sh
read -rs MERAKI_DASHBOARD_API_KEY && export MERAKI_DASHBOARD_API_KEY
docker run --rm -it -e MERAKI_DASHBOARD_API_KEY --user "$(id -u):$(id -g)" -v "$PWD:/out" \
  tessarosystems/dejavault-export --org 123456
```

Run it without `--org` to list the organizations your key can read, and with `--help` to see every
option. The container starts in `/out`, so the mounted folder receives the export. Writing
`-e MERAKI_DASHBOARD_API_KEY` without a value passes the variable from your shell, so the key never
appears on the command line, and the command never writes the key to disk or logs it. If the
variable is not set, `-it` lets the command ask for the key without showing it, and the prompt gives
up after five minutes with exit code 2. In a scheduled job, leave out `-it` and set the variable.

The export's files are readable only by the user who writes them, so `--user "$(id -u):$(id -g)"`
makes them yours. Without it, the command runs as the image's own user (uid 10001), which on Linux
means you could not read the files. In PowerShell on Windows, use `-v "${PWD}:/out"` and leave out
`--user`.

## Tags

Each release is tagged with its version (such as `1.0.1`), its major and minor version (such as `1.0`)
and `latest`. The image is built for linux/amd64 and linux/arm64 from a Python base image pinned by
digest, runs as a user without root rights, and carries provenance and an SBOM. The same image is on
GitHub Container Registry as `ghcr.io/tessarosystems/dejavault-export`.

## What it does not do

It does not restore anything, run on a schedule or keep history beyond the export it writes, and it
cannot rebuild a deleted network or save secrets that Meraki never returns. DejaVault
(https://tessarosystems.com/dejavault/meraki-backup) is the paid service from the same company that
keeps history and restores.

## Source, license and security

The source, documentation and exit codes are at https://github.com/tessarosystems/dejavault-export.
The tool is licensed under the Apache License 2.0. Please report a security problem to
security@tessarosystems.com.

Not affiliated with or endorsed by Cisco. Cisco and Meraki are registered trademarks of Cisco
Systems, Inc. and/or its affiliates.
