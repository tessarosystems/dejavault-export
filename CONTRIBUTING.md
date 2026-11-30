# Contributing

Thank you for helping. Bug reports, fixes and new tests are welcome as GitHub issues and pull requests.
Please report a security problem by email instead, as SECURITY.md describes.

## Ground rules

1. The tool only reads. A change that sends anything other than a GET request to the Meraki API will
   not be accepted, and the tests that prove this must keep passing.
2. The API key comes only from the `MERAKI_DASHBOARD_API_KEY` variable or the hidden prompt, and it
   is never written, printed or logged.
3. Never put a real API key, serial number, organization id, network id, address or password in a
   test, an example or an issue. Use obviously fake values such as `Q2XX-XXXX-XXXX` and `123456`.
4. Keep output stable: sorted keys, `UTF-8` text, `\n` line ends, and file names that do not change between
   runs, so git diffs stay clean.

## Working on the code

```sh
python3 -m venv .venv && . .venv/bin/activate
pip install -e '.[dev]'
pytest
ruff check .
```

The tests use a fake Meraki API (`tests/conftest.py`) and make no network calls. Every change needs a
test that fails without it.

## The read list

`src/dejavault_export/data/sections.json` is maintained by Tessaro Systems and updated when Cisco
publishes a new version of the Dashboard API. If you think a section is missing or wrong, open an
issue naming the API operation. `tests/test_sections.py` checks every operation and path in the list
against the GET operations of a pinned release of Cisco's MIT licensed Meraki Python library, kept in
`tests/fixtures` and produced by `scripts/extract_sdk_operations.py`.

## Licensing

By sending a contribution you agree that it is licensed under the Apache License 2.0, as the rest of
the project is.
