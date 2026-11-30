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
from pathlib import Path

from . import __version__
from .client import DEFAULT_BASE_URL, REDACTED, ApiError, ReadOnlyClient, WriteRefused
from .export import FAILED, Exporter, ExportError, safe_name
from .sections import load

ENV_KEY = "MERAKI_DASHBOARD_API_KEY"
# How long the hidden prompt waits for the key before giving up (exit code 2), so a run with a
# terminal but nobody at it, such as `docker run -it` under a scheduler, never hangs.
PROMPT_TIMEOUT = 300.0


class PromptTimeout(Exception):
    """Nobody typed the key in time."""

EPILOG = """\
The API key is read from the MERAKI_DASHBOARD_API_KEY environment variable. If it is not set and
this is an interactive terminal, you are asked for it without it showing on screen; the prompt
gives up after 5 minutes, or on Ctrl+D, and the command exits with code 2. The key is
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


class KeyFilter(logging.Filter):
    """Removes the key from any log line, should one ever be formatted into a message."""

    def __init__(self, key: str):
        super().__init__()
        self.key = key

    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        if self.key and self.key in message:
            record.msg = message.replace(self.key, REDACTED)
            record.args = None
        return True


def parser() -> argparse.ArgumentParser:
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


def _prompt(timeout: float) -> str | None:
    """The hidden prompt. It returns None on end of input (Ctrl+D), Ctrl+C, or after `timeout`
    seconds without an answer (on systems with SIGALRM, which Windows lacks)."""
    timed = hasattr(signal, "setitimer") and timeout > 0
    if timed:
        def expired(signum, frame):
            raise PromptTimeout
        previous = signal.signal(signal.SIGALRM, expired)
        signal.setitimer(signal.ITIMER_REAL, timeout)
    try:
        return getpass.getpass("Meraki Dashboard API key (input hidden): ").strip() or None
    except PromptTimeout:
        print(f"\nNo key was typed within {int(timeout)} seconds.", file=sys.stderr)
        return None
    except (EOFError, KeyboardInterrupt):
        return None
    finally:
        if timed:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, previous)


def read_key() -> str | None:
    key = os.environ.get(ENV_KEY, "").strip()
    if key:
        return key
    if sys.stdin.isatty():
        return _prompt(PROMPT_TIMEOUT)
    return None


def default_out(org_id: str, now: datetime | None = None) -> Path:
    stamp = (now or datetime.now(timezone.utc)).strftime("%Y%m%dT%H%M%SZ")
    return Path.cwd() / f"meraki-export-{safe_name(org_id)}-{stamp}"


def list_orgs(client: ReadOnlyClient) -> int:
    try:
        orgs = client.get("/organizations")
    except ApiError as e:
        if e.status == 401:
            print("Meraki rejected the API key (HTTP 401).", file=sys.stderr)
            return 3
        print(f"Could not list organizations: {e}", file=sys.stderr)
        return 4
    print("Organizations this key can read. Run again with --org <id> to export one.")
    for o in sorted(orgs or [], key=lambda o: str(o.get("name", ""))):
        print(f"  {o.get('id')}  {o.get('name')}")
    return 0


def main(argv: list[str] | None = None, *, transport=None, sleep=None) -> int:
    args = parser().parse_args(argv)
    key = read_key()
    if not key:
        print(f"No API key. Set {ENV_KEY}, or run in a terminal to be asked for it.", file=sys.stderr)
        return 2
    logger = logging.getLogger("dejavault_export")
    handler = logging.StreamHandler(sys.stderr)
    handler.addFilter(KeyFilter(key))
    handler.setFormatter(logging.Formatter("%(levelname)s %(message)s"))
    logger.handlers = [handler]
    logger.propagate = False
    logger.setLevel(logging.DEBUG if args.verbose else logging.WARNING)
    scrub = handler.filters[0]

    def one_line(message: str) -> str:
        text = " ".join(str(message).split())
        return text.replace(scrub.key, REDACTED) if scrub.key else text

    try:
        kwargs = {"transport": transport}
        if sleep is not None:
            kwargs["sleep"] = sleep
        client = ReadOnlyClient(key, args.base_url, **kwargs)
    except ImportError as e:
        # A SOCKS proxy (ALL_PROXY=socks5://...) needs httpx's optional SOCKS support.
        print(one_line(f"The proxy needs a package that is not installed ({e}). For SOCKS, run: "
                       'pip install "httpx[socks]"'), file=sys.stderr)
        return 2
    except Exception as e:  # noqa: BLE001 (a bad --base-url or proxy setting: one line, exit 2)
        print(one_line(f"Cannot use these settings: {type(e).__name__}: {e}"), file=sys.stderr)
        return 2
    del key
    try:
        with client:
            if not args.org:
                return list_orgs(client)
            out = args.out or default_out(args.org)
            exporter = Exporter(client, load(), args.org, out, include_secrets=args.include_secrets,
                                networks=args.networks.split(",") if args.networks else None,
                                changelog=not args.no_changelog)
            manifest = exporter.run()
    except ExportError as e:
        print(str(e), file=sys.stderr)
        return e.code
    except WriteRefused as e:
        print(f"Internal error: {e}", file=sys.stderr)
        return 4
    except KeyboardInterrupt:
        print("Interrupted. The output folder is incomplete and has no manifest.", file=sys.stderr)
        return 130
    except OSError as e:
        where = f" ({e.filename})" if e.filename else ""
        print(one_line(f"Could not write the export{where}: {e.strerror or e}"), file=sys.stderr)
        return 2
    except Exception as e:  # noqa: BLE001 (one line, never a traceback full of request details)
        if args.verbose:
            print(traceback.format_exc().replace(scrub.key, REDACTED) if scrub.key else traceback.format_exc(),
                  file=sys.stderr)
        print(one_line(f"Unexpected error: {type(e).__name__}: {e}"), file=sys.stderr)
        return 4
    c = manifest["counts"]
    print(f"Exported organization {manifest['organization']['id']} to {out}")
    print(f"  {c['read']} read, {c['not_available']} not available, {c['failed']} failed, "
          f"{c['covered']} covered by their lists")
    log = manifest["changeLog"]
    if log:
        print(f"  change log: {log['entries']} entries" if log["status"] == "read" else f"  change log: {log['status']}")
    print(f"  {manifest['apiCalls']} API calls in {manifest['durationSeconds']} seconds")
    if not manifest["secretsIncluded"]:
        print("  secrets are replaced with <redacted> (use --include-secrets to keep them)")
    failed = any(e["status"] == FAILED for e in manifest["sections"]) or (log or {}).get("status") == FAILED
    return 1 if failed else 0
