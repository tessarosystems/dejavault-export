# Changelog

## 1.0.0 (2026-11-29)

The first version. It exports 253 configuration sections of a Cisco Meraki organization, its networks,
configuration templates and devices to JSON files with sorted keys, writes a manifest that marks each
section read, not available, failed or covered by its list, and saves the change log for the last 365
days. It sends only GET requests, reads the key from the environment or a hidden prompt, redacts
secrets unless `--include-secrets` is passed, and stays under 5 requests a second. The read list comes
from the Meraki Dashboard API OpenAPI specification version 1.75.0. It honors `HTTPS_PROXY`, `NO_PROXY` and
`SSL_CERT_FILE`, writes files readable only by their owner on macOS and Linux, and its read list is
checked against release 4.7.0 of Cisco's Meraki Python library.
