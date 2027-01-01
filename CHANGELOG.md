# Changelog

## 1.1.0 (2027-01-01)

The read list now follows version 1.77.0 of the Meraki Dashboard API specification and holds 256
sections. The three new ones are HTTPS inspection on the security appliances, the VRF mappings of site to site VPN hubs,
and the organization's certificate authorities. An organization without one of these features is
marked not available for it in the manifest, as with every other section.

## 1.0.1 (2026-11-30)

The command is also published as a container image for linux/amd64 and linux/arm64, on GitHub
Container Registry as `ghcr.io/tessarosystems/dejavault-export`. The image runs as a user without root rights, starts in `/out`, and
is built from a Python base image pinned by digest, installs its dependencies from `constraints.txt`
pinned with hashes, and carries provenance and an SBOM. The README
explains how to run it so the files land in your own folder and belong to your own user. The hidden
key prompt now gives up after five minutes without an answer on macOS, Linux and in the container, and
exits with code 2, so a run with a
terminal but nobody at it never hangs.

## 1.0.0 (2026-11-29)

The first version. It exports 253 configuration sections of a Cisco Meraki organization, its networks,
configuration templates and devices to JSON files with sorted keys, writes a manifest that marks each
section read, not available, failed or covered by its list, and saves the change log for the last 365
days. It sends only GET requests, reads the key from the environment or a hidden prompt, redacts
secrets unless `--include-secrets` is passed, and stays under 5 requests a second. The read list comes
from the Meraki Dashboard API OpenAPI specification version 1.75.0. It honors `HTTPS_PROXY`, `NO_PROXY` and
`SSL_CERT_FILE`, writes files readable only by their owner on macOS and Linux, and its read list is
checked against release 4.7.0 of Cisco's Meraki Python library.
