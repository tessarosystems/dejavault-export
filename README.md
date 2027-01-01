# DejaVault Export

[![CI](https://github.com/tessarosystems/dejavault-export/actions/workflows/ci.yml/badge.svg)](https://github.com/tessarosystems/dejavault-export/actions/workflows/ci.yml)
[![License: Apache 2.0](https://img.shields.io/badge/license-Apache%202.0-blue.svg)](https://github.com/tessarosystems/dejavault-export/blob/main/LICENSE)

DejaVault Export is a free, open source command that saves the configuration of a Cisco Meraki
organization to a folder of JSON files. It talks to the Meraki Dashboard API with your API key and
sends only GET requests, so it reads your configuration and never changes anything in your dashboard.

It reads 256 configuration sections across organization settings, networks, configuration templates
and devices, which is the same list of settings the DejaVault backup service reads. It
also saves the organization's change log for the last 365 days, which is as far back as Meraki keeps it.
The files are written with sorted keys and stable names, so if you keep the folder in git, the diff
between two runs shows exactly what changed.

## Install

You need Python 3.10 or later. The simplest way to install a command line tool like this one is
[pipx](https://pipx.pypa.io/), which keeps it in its own environment:

```sh
pipx install git+https://github.com/tessarosystems/dejavault-export
dejavault-export --version
```

If you prefer a plain virtual environment, `pip install .` from a checkout works too.

## Make a read only API key

A Meraki API key carries the permissions of the dashboard administrator who created it. If you make
the key as an administrator with read only access, Meraki itself refuses any change made with it,
which means the key cannot be used to alter your network even if it leaks.

1. In the Meraki dashboard, open Organization, then Administrators, and add an administrator with
   organization access set to Read only. Use a mailbox you control, because Meraki sends it an invitation.
2. Make sure API access is turned on for the organization. You find the setting under Organization,
   then Settings (newer dashboards show it under Organization, then API and webhooks).
3. Sign in to the dashboard as the read only administrator, open My profile, and generate an API key
   in the API access section. Meraki shows the key once, so copy it straight into your password manager.

## Run

The key is read from the `MERAKI_DASHBOARD_API_KEY` environment variable. If the variable is not set
and you are at a terminal, the command asks for the key and does not show it as you type. If you press
Ctrl+D, the command gives up and exits with code 2. On macOS, Linux and in the container it also gives
up after five minutes without an answer, so a run with a terminal but nobody at it never waits
forever; on Windows the prompt waits until you answer or press Ctrl+C. There is no
option that takes the key on the command line, because command lines end up in shell history and
process lists. The key is never written to disk and never logged.

List the organizations the key can read:

```sh
dejavault-export
```

Export one of them:

```sh
dejavault-export --org 123456
```

Export only some networks (by id or exact name), into a folder you choose:

```sh
dejavault-export --org 123456 --networks "L_123456789012345678,Main Office" --out ./meraki-config
```

| Option | What it does |
| --- | --- |
| `--org ID` | The organization to export. Without it, the organizations the key can read are listed. |
| `--networks LIST` | Export only these networks and configuration templates, as comma separated ids or exact names. Organization settings are always exported. |
| `--out FOLDER` | Where to write the export. The default is `./meraki-export-<org>-<UTC timestamp>`. |
| `--base-url URL` | The API address of a regional Meraki cloud. The default is `https://api.meraki.com/api/v1`. |
| `--include-secrets` | Keep secrets in clear. Without it they are replaced with `<redacted>`. |
| `--no-changelog` | Skip the change log. |
| `--verbose` | Log every request to standard error. Credentials are replaced with `<redacted>` in the log. |

If your organization lives on a regional cloud, pass its address, for example
`--base-url https://api.meraki.ca/api/v1` for Canada, `https://api.meraki.cn/api/v1` for China,
`https://api.meraki.in/api/v1` for India or `https://api.gov-meraki.com/api/v1` for the United States
FedRAMP cloud.

If you reach the internet through a proxy, set `HTTPS_PROXY` (or `ALL_PROXY`) and the command uses it,
unless `NO_PROXY` names the API host. A SOCKS proxy (`ALL_PROXY=socks5://...`) also needs httpx's
SOCKS support, which you add with `pip install "httpx[socks]"`, or with
`pipx inject dejavault-export "httpx[socks]"` if you installed with pipx. If the proxy inspects TLS
with a company certificate authority, point `SSL_CERT_FILE` (or `SSL_CERT_DIR`) at it. Certificate checks are never turned off.

You can point `--out` at the same folder on every run. When the folder already holds an earlier
export, the command replaces the export's own files and leaves anything else (such as a `.git`
folder) alone. It refuses to write into a folder that holds other files.

### How fast it goes

The command sends at most 5 requests a second, which is half of the 10 a second Meraki allows each
organization, so it leaves room for your other tools. When Meraki answers 429 (too many requests), the
command waits for the time Meraki gives in `Retry-After` and tries again, up to six times. Every request
has a timeout. An organization with nine networks, one template and eight devices took about three
minutes and 881 calls in our test, and the summary at the end of each run tells you how many calls it
made and how long it took.

## Run with Docker

If you would rather not install Python, the same command comes as a container image for 64 bit Intel
and ARM machines. It is on GitHub Container Registry as `ghcr.io/tessarosystems/dejavault-export`,
tagged with its version (such as `1.1.0`), with its major and minor version (such as `1.1`), and as
`latest`. The same image is on Docker Hub as `tessarosystems/dejavault-export`.

```sh
cd ~/meraki-exports
docker run --rm -it -e MERAKI_DASHBOARD_API_KEY --user "$(id -u):$(id -g)" -v "$PWD:/out" \
  ghcr.io/tessarosystems/dejavault-export --org 123456
```

The container starts in its `/out` folder, so `-v "$PWD:/out"` puts the export into the folder you
ran the command from. Writing `-e MERAKI_DASHBOARD_API_KEY` without a value passes the variable from
your shell, so the key never appears on the command line. If the variable is not set, `-it` gives the
container a terminal, and the command asks for the key without showing it as you type. Leave out
`-it` when nobody is there to type, such as in a scheduled job, and set the variable instead; without
a terminal the command exits with code 2 straight away when the variable is missing.

The export's files are readable only by the user who writes them, so `--user "$(id -u):$(id -g)"`
runs the command as your own user and the files are yours. Without it, the command runs as the image's
own user (uid 10001), and on Linux you could not read the files, or the container could not write into
your folder at all. In PowerShell on Windows, use `-v "${PWD}:/out"` and leave out `--user`, because
Docker Desktop gives the files in a mounted Windows folder to your own user.

Every option described above works the same way in the container. A folder given to `--out` must be
inside `/out`, such as `--out /out/meraki-config`, or it stays inside the container and is lost when it
exits. To use a proxy, pass its variable too, for example `-e HTTPS_PROXY`.

## What you get

```
meraki-export-123456-20261129T150000Z/
  manifest.json
  changelog.json
  organization/
    getOrganization.json
    getOrganizationAdmins.json
    getOrganizationDevices.json
    ...
  networks/
    L_123456789012345678/
      getNetworkApplianceFirewallL3FirewallRules.json
      getNetworkApplianceVlans.json
      getNetworkWirelessSsids.json
      getNetworkWirelessSsidFirewallL3FirewallRules/
        0.json
        1.json
      ...
  templates/
    L_987654321098765432/
      ...
  devices/
    Q2XX-XXXX-XXXX/
      getDevice.json
      getDeviceSwitchPorts.json
      ...
```

Each file is named after the Meraki API operation that read it, so you can look it up in Cisco's API
documentation. A section that Meraki keeps once per item, such as the firewall rules of each SSID, is a
folder holding one file per item, named by the item's id.

`manifest.json` records every section the export tried, with one of these statuses:

| Status | Meaning |
| --- | --- |
| `read` | Meraki answered and the file was written. |
| `not_available` | The setting does not apply here. Meraki answered 404, or answered 400 with a message saying the feature is not supported or not enabled on this network or device, or the read needs a license the organization does not hold. Any other 400 counts as `failed`. |
| `failed` | Meraki answered with another error, or did not answer. The HTTP status and Meraki's message are recorded. |
| `covered` | The section reads one item at a time, and the list it comes from already holds every field of every item, so it was not read again. A section is only covered where its list was read; where the list failed or does not apply, the section takes the list's status. |

The manifest also lists the networks, templates and devices, how many API calls the run made, how long
it took, and which SSID slots were skipped. A slot that is switched off and still has its default name
("Unconfigured SSID 5") holds only defaults, so the settings under it are not read.

## Secrets

Some sections hold secrets: wireless PSKs and identity PSKs, RADIUS shared secrets, SNMP community
strings and passphrases, VPN and BGP passwords, webhook shared secrets, and a few more. The tool knows
where each one sits from Meraki's OpenAPI specification, and also redacts a short list of field names
such as `psk`, `password` and `secret` wherever they appear. In the change log, an entry whose label
names a secret has both its old and new values redacted. All of these become `<redacted>` unless you
pass `--include-secrets`.

If you pass `--include-secrets`, the folder holds passwords to your network in clear text, so store it
the way you store your other credentials. On macOS and Linux the output folder and every file in it
are readable only by your user, and the folder's permissions are set again on every run. On Windows
the folder takes the permissions of the folder you create it in, so choose one only you can open.

## What it does not do

* It does not restore anything. It never sends a write, so it cannot put a setting back into Meraki.
* It does not run on a schedule. If you want daily exports, run it from cron or a scheduled task and
  commit the folder to git.
* It keeps no history beyond the one export it writes. Git can give you history, but only for the runs
  you keep.
* It cannot rebuild a deleted network. Putting a network back means creating it, claiming its devices,
  binding templates and writing hundreds of settings in an order Meraki accepts, and none of that is a
  read.
* It cannot save secrets Meraki never returns. Meraki accepts some secrets, such as RADIUS server
  secrets on an SSID and PPPoE passwords, but never sends them back in an answer, so no export can
  hold them.

DejaVault (https://tessarosystems.com/dejavault/meraki-backup) is the paid service from the same
company. It keeps a history of every change and can restore settings or a whole deleted network.

## Exit codes

| Code | Meaning |
| --- | --- |
| 0 | The export finished, and every section was read, not available, or covered by its list. Listing organizations also returns 0. |
| 1 | The export finished, but at least one section (or the change log) failed. `manifest.json` names each one. |
| 2 | A usage problem: a bad option, no API key (none in the environment, and no answer at the prompt, which gives up after five minutes on macOS, Linux and in the container), an unknown network in `--networks`, or an output folder that cannot be used or written to (a full disk, a missing permission). |
| 3 | Meraki rejected the API key, or the key cannot read the chosen organization. |
| 4 | The Meraki API could not be reached, answered in a way the export cannot continue from, or the command hit an unexpected error. It prints one line; add `--verbose` to see the full trace. |
| 130 | You interrupted the run. The folder is incomplete and has no manifest. |

## How it stays read only

All requests go through one function, and that function raises an error for any method other than GET
before anything is sent. The HTTP transport underneath checks the same thing a second time. The test
suite proves that POST, PUT, PATCH and DELETE are refused at both layers. The key is sent only over
HTTPS, and only to the host you chose with `--base-url`. When that host is on one of Meraki's API
domains (`meraki.com`, `meraki.ca`, `meraki.cn`, `meraki.in` and `gov-meraki.com`), the key may also go to
another host under that same domain, because Meraki can send a request on to one of its own servers.
The command refuses to follow a paging link or redirect anywhere else. Each request carries the `User-Agent` header `DejaVaultExport/1.0 TessaroSystems`.

## Development

```sh
python3 -m venv .venv && . .venv/bin/activate
pip install -e '.[dev]'
pytest
ruff check .
```

The tests use a fake Meraki API and make no network calls. The read list in
`src/dejavault_export/data/sections.json` comes from Tessaro Systems' own analysis of Cisco's OpenAPI
specification. A test checks every operation and path in it against the GET operations of Cisco's MIT
licensed Meraki Python library, release 4.7.0, which `scripts/extract_sdk_operations.py` extracted into
`tests/fixtures`. Two reads are newer than that release, so the test takes their paths from the
specification. See NOTICE and CONTRIBUTING.md.

## Security

Please report a security problem to security@tessarosystems.com rather than in a public issue. See
SECURITY.md for what to include.

## License

Apache License 2.0. See LICENSE and NOTICE.

Not affiliated with or endorsed by Cisco. Cisco and Meraki are registered trademarks of Cisco Systems, Inc.
and/or its affiliates.
