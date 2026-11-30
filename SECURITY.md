# Security

## Reporting a problem

Please email security@tessarosystems.com if you find a security problem in DejaVault Export, and do
not open a public issue for it. Tell us the version you ran (`dejavault-export --version`), what you
did, what happened, and what you expected. We will reply as soon as we can, and we will tell
you when a fix is released.

Never send us a real Meraki API key or an export that holds your configuration. If a report needs an
example, replace keys, serials, organization ids and addresses with obviously fake values.

## What the tool promises

1. It sends only GET requests to the Meraki Dashboard API. Any other method is refused before it is sent.
2. It reads the API key only from the `MERAKI_DASHBOARD_API_KEY` environment variable or a hidden
   prompt. It never accepts the key as an option, never writes it to disk and never logs it.
3. It sends the key only to the Meraki domain given by `--base-url`, and only over HTTPS.
4. It replaces secrets in the export with `<redacted>` unless `--include-secrets` is passed.

A way to break any of these promises is a security problem, and we want to hear about it.

## Supported versions

Fixes go into the latest release only.
