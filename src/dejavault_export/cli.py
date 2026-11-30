# Copyright 2026 Tessaro Systems LLC
# SPDX-License-Identifier: Apache-2.0
"""The dejavault-export command.

Exit codes are listed in EPILOG below and in the README.
"""

from __future__ import annotations

import argparse
import getpass
import logging
import os
import signal
import sys
import traceback
from datetime import datetime, timezone
from http import HTTPStatus
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import __version__
from .client import DEFAULT_BASE_URL, REDACTED, ApiError, ReadOnlyClient, WriteRefusedError
from .export import EXIT_API, EXIT_AUTH, EXIT_USAGE, FAILED, Exporter, ExportError, ExportOptions, safe_name
from .sections import load

if TYPE_CHECKING:
    from collections.abc import Callable
    from types import FrameType

    import httpx

ENV_KEY = "MERAKI_DASHBOARD_API_KEY"
# How long the hidden prompt waits for the key before giving up (exit code 2), so a run with a
# terminal but nobody at it, such as `docker run -it` under a scheduler, never hangs.
PROMPT_TIMEOUT = 300.0


EXIT_OK, EXIT_FAILED, EXIT_INTERRUPTED = 0, 1, 130


class PromptTimeoutError(Exception):
    """Nobody typed the key in time."""


EPILOG = """\
The API key is read from the MERAKI_DASHBOARD_API_KEY environment variable. If it is not set and
this is an interactive terminal, you are asked for it without it showing on screen; the prompt
gives up on Ctrl+D, or after 5 minutes on macOS, Linux and in the container, and the command
exits with code 2. The key is
never accepted as an option, never written to disk and never logged.

HTTPS_PROXY (or ALL_PROXY) and NO_PROXY are honored; a SOCKS proxy needs
pip install "httpx[socks]". SSL_CERT_FILE or SSL_CERT_DIR add a CA, as a
proxy that inspects TLS needs.

exit codes:
  0    finished; every section was read, not available here, or covered by its list
  1    finished, but at least one section failed (see manifest.json)
  2    usage problem: bad option, no API key, or an output folder that cannot be used or written
  3    the key was rejected, or it cannot read the organization
  4    the API could not be reached or answered unexpectedly, or another unexpected error
  130  interrupted
"""


def _out(message: str) -> None:
    print(message)  # noqa: T201 (the command's results)


def _err(message: str) -> None:
    print(message, file=sys.stderr)  # noqa: T201 (the command's errors)


class KeyFilter(logging.Filter):
    """Removes the key from any log line, should one ever be formatted into a message."""

    def __init__(self, key: str) -> None:
        """Remember the key to remove."""
        super().__init__()
        self.key = key

    def filter(self, record: logging.LogRecord) -> bool:
        """Replace the key in the record's message; never drop the record."""
        message = record.getMessage()
        if self.key and self.key in message:
            record.msg = message.replace(self.key, REDACTED)
            record.args = None
        return True


    def scrub(self, text: str) -> str:
        """Return the text with the key replaced and its whitespace folded onto one line."""
        text = " ".join(str(text).split())
        return text.replace(self.key, REDACTED) if self.key else text


def parser() -> argparse.ArgumentParser:
    """Build the command line parser. There is deliberately no option that takes the key."""
    p = argparse.ArgumentParser(
        prog="dejavault-export",
        description="Export a Cisco Meraki organization's configuration to a folder of JSON files, "
                    "using only read (GET) requests.",
        epilog=EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        allow_abbrev=False,
    )
    p.add_argument("--org", help="the organization id to export; without it, the organizations the key can read are listed")
    p.add_argument("--networks", help="export only these networks or templates (comma separated ids or exact names)")
    p.add_argument("--out", type=Path, help="output folder (default ./meraki-export-<org>-<UTC timestamp>)")
    p.add_argument("--base-url", default=DEFAULT_BASE_URL,
                   help=f"API base URL for a regional Meraki cloud (default {DEFAULT_BASE_URL})")
    p.add_argument("--include-secrets", action="store_true",
                   help="keep secrets (PSKs, RADIUS secrets, SNMP communities) in clear instead of <redacted>")
    p.add_argument("--no-changelog", action="store_true", help="do not save the organization's change log")
    p.add_argument("--verbose", action="store_true", help="log each request (credentials are never shown)")
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    return p


def _expired(_signum: int, _frame: FrameType | None) -> None:
    raise PromptTimeoutError


def _prompt(timeout: float) -> str | None:
    """Ask for the key without showing it.

    Return None on end of input (Ctrl+D), Ctrl+C, or after `timeout` seconds without an answer (on
    systems with SIGALRM, which Windows lacks).
    """
    timed = hasattr(signal, "setitimer") and timeout > 0
    if timed:
        previous = signal.signal(signal.SIGALRM, _expired)
        signal.setitimer(signal.ITIMER_REAL, timeout)
    try:
        return getpass.getpass("Meraki Dashboard API key (input hidden): ").strip() or None
    except PromptTimeoutError:
        _err(f"\nNo key was typed within {int(timeout)} seconds.")
        return None
    except (EOFError, KeyboardInterrupt):
        return None
    finally:
        if timed:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, previous)


def read_key() -> str | None:
    """Return the key from MERAKI_DASHBOARD_API_KEY, or from the hidden prompt at a terminal."""
    key = os.environ.get(ENV_KEY, "").strip()
    if key:
        return key
    if sys.stdin.isatty():
        return _prompt(PROMPT_TIMEOUT)
    return None


def default_out(org_id: str, now: datetime | None = None) -> Path:
    """Return ./meraki-export-<org>-<UTC timestamp>."""
    stamp = (now or datetime.now(timezone.utc)).strftime("%Y%m%dT%H%M%SZ")
    return Path.cwd() / f"meraki-export-{safe_name(org_id)}-{stamp}"


def list_orgs(client: ReadOnlyClient) -> int:
    """Print the organizations the key can read."""
    try:
        orgs = client.get("/organizations")
    except ApiError as e:
        if e.status == HTTPStatus.UNAUTHORIZED:
            _err("Meraki rejected the API key (HTTP 401).")
            return EXIT_AUTH
        _err(f"Could not list organizations: {e}")
        return EXIT_API
    _out("Organizations this key can read. Run again with --org <id> to export one.")
    for o in sorted(orgs or [], key=lambda o: str(o.get("name", ""))):
        _out(f"  {o.get('id')}  {o.get('name')}")
    return EXIT_OK


def _logging(key_filter: KeyFilter, *, verbose: bool) -> None:
    """Send the tool's log to standard error through the key filter."""
    logger = logging.getLogger("dejavault_export")
    handler = logging.StreamHandler(sys.stderr)
    handler.addFilter(key_filter)
    handler.setFormatter(logging.Formatter("%(levelname)s %(message)s"))
    logger.handlers = [handler]
    logger.propagate = False
    logger.setLevel(logging.DEBUG if verbose else logging.WARNING)


def _client(key: str, base_url: str, key_filter: KeyFilter, transport: httpx.BaseTransport | None,
            sleep: Callable[[float], None] | None) -> ReadOnlyClient | int:
    """Build the client, or return exit code 2 with one line for settings it cannot use."""
    kwargs: dict[str, Any] = {"transport": transport}
    if sleep is not None:
        kwargs["sleep"] = sleep
    try:
        return ReadOnlyClient(key, base_url, **kwargs)
    except ImportError as e:
        # A SOCKS proxy (ALL_PROXY=socks5://...) needs httpx's optional SOCKS support.
        _err(key_filter.scrub(f"The proxy needs a package that is not installed ({e}). For SOCKS, run: "
                              'pip install "httpx[socks]"'))
    except Exception as e:  # noqa: BLE001 (a bad --base-url or proxy setting: one line, exit 2)
        _err(key_filter.scrub(f"Cannot use these settings: {type(e).__name__}: {e}"))
    return EXIT_USAGE


def _export(client: ReadOnlyClient, args: argparse.Namespace) -> int:
    """List the organizations, or export the chosen one and print its summary."""
    with client:
        if not args.org:
            return list_orgs(client)
        out = args.out or default_out(args.org)
        options = ExportOptions(include_secrets=args.include_secrets,
                                networks=args.networks.split(",") if args.networks else None,
                                changelog=not args.no_changelog)
        manifest = Exporter(client, load(), args.org, out, options).run()
    return _summary(manifest, out)


def _summary(manifest: dict[str, Any], out: Path) -> int:
    """Print what the export did; exit code 1 when a section or the change log failed."""
    c = manifest["counts"]
    _out(f"Exported organization {manifest['organization']['id']} to {out}")
    _out(f"  {c['read']} read, {c['not_available']} not available, {c['failed']} failed, "
         f"{c['covered']} covered by their lists")
    log = manifest["changeLog"]
    if log:
        _out(f"  change log: {log['entries']} entries" if log["status"] == "read" else f"  change log: {log['status']}")
    _out(f"  {manifest['apiCalls']} API calls in {manifest['durationSeconds']} seconds")
    if not manifest["secretsIncluded"]:
        _out("  secrets are replaced with <redacted> (use --include-secrets to keep them)")
    failed = any(e["status"] == FAILED for e in manifest["sections"]) or (log or {}).get("status") == FAILED
    return EXIT_FAILED if failed else EXIT_OK


def _guarded(run: Callable[[], int], key_filter: KeyFilter, *, verbose: bool) -> int:
    """Run the export, turning every way it can stop into one line and an exit code."""
    try:
        return run()
    except ExportError as e:
        _err(str(e))
        return e.code
    except WriteRefusedError as e:
        _err(f"Internal error: {e}")
    except KeyboardInterrupt:
        _err("Interrupted. The output folder is incomplete and has no manifest.")
        return EXIT_INTERRUPTED
    except OSError as e:
        where = f" ({e.filename})" if e.filename else ""
        _err(key_filter.scrub(f"Could not write the export{where}: {e.strerror or e}"))
        return EXIT_USAGE
    except Exception as e:  # noqa: BLE001 (one line, never a traceback full of request details)
        if verbose:
            trace = traceback.format_exc()
            _err(trace.replace(key_filter.key, REDACTED) if key_filter.key else trace)
        _err(key_filter.scrub(f"Unexpected error: {type(e).__name__}: {e}"))
    return EXIT_API


def main(argv: list[str] | None = None, *, transport: httpx.BaseTransport | None = None,
         sleep: Callable[[float], None] | None = None) -> int:
    """Run the command; `transport` and `sleep` let tests use a fake API without waiting."""
    args = parser().parse_args(argv)
    key = read_key()
    if not key:
        _err(f"No API key. Set {ENV_KEY}, or run in a terminal to be asked for it.")
        return EXIT_USAGE
    key_filter = KeyFilter(key)
    _logging(key_filter, verbose=args.verbose)
    client = _client(key, args.base_url, key_filter, transport, sleep)
    del key
    if isinstance(client, int):
        return client
    return _guarded(lambda: _export(client, args), key_filter, verbose=args.verbose)
