# Copyright 2026 Tessaro Systems LLC
# SPDX-License-Identifier: Apache-2.0
import json
import os
import signal
import stat

import httpx
import pytest
from conftest import FAKE_COMMUNITY, FAKE_KEY, FAKE_PSK, FAKE_RADIUS, ORG, read_json

from dejavault_export import cli


@pytest.fixture
def env_key(monkeypatch):
    monkeypatch.setenv(cli.ENV_KEY, FAKE_KEY)


def run(fake, *args):
    return cli.main(list(args), transport=fake.transport(), sleep=lambda s: None)


def all_text(folder):
    return "\n".join(p.read_text(encoding="utf-8") for p in folder.rglob("*.json"))


def test_there_is_no_option_for_the_key(env_key, fake, capsys):
    for flag in ("--api-key", "--key", "--token", "--apikey"):
        with pytest.raises(SystemExit) as e:
            run(fake, flag, FAKE_KEY)
        assert e.value.code == 2
    assert "api-key" not in cli.parser().format_help().lower()
    assert fake.requests == []


def test_abbreviated_options_are_not_accepted(env_key, fake):
    with pytest.raises(SystemExit):
        run(fake, "--include", "--org", ORG)


def test_no_key_exits_2(monkeypatch, fake, capsys):
    monkeypatch.delenv(cli.ENV_KEY, raising=False)
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    assert run(fake, "--org", ORG) == 2
    assert fake.requests == []


def test_hidden_prompt_is_used_when_no_variable(monkeypatch, fake, capsys):
    monkeypatch.delenv(cli.ENV_KEY, raising=False)
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("getpass.getpass", lambda prompt: FAKE_KEY)
    assert run(fake) == 0
    assert fake.requests[0].headers["Authorization"] == f"Bearer {FAKE_KEY}"
    assert FAKE_KEY not in capsys.readouterr().out


def test_without_org_lists_organizations(env_key, fake, capsys):
    assert run(fake) == 0
    out = capsys.readouterr().out
    assert ORG in out and "Example Org" in out


def test_rejected_key_exits_3(env_key, fake, tmp_path):
    fake.routes[f"/organizations/{ORG}"] = fake.error(401, "Invalid API key")
    assert run(fake, "--org", ORG, "--out", str(tmp_path / "x")) == 3
    fake.routes[f"/organizations/{ORG}"] = fake.error(404, "Not found")
    assert run(fake, "--org", ORG, "--out", str(tmp_path / "x")) == 3


def test_full_export(env_key, fake, tmp_path, capsys):
    out = tmp_path / "export"
    code = run(fake, "--org", ORG, "--out", str(out), "--verbose")
    captured = capsys.readouterr()
    assert code == 1, "one section answers 500, so the run reports a failure"
    assert fake.methods() == {"GET"}

    manifest = read_json(out / "manifest.json")
    c = manifest["counts"]
    assert c["read"] > 0 and c["not_available"] > 0 and c["failed"] == 1 and c["covered"] > 0
    assert sum(c.values()) == len(manifest["sections"])
    failed = [e for e in manifest["sections"] if e["status"] == "failed"]
    assert failed[0]["operationId"] == "getNetworkApplianceFirewallL3FirewallRules"
    assert failed[0]["httpStatus"] == 500
    stp = next(e for e in manifest["sections"] if e["operationId"] == "getNetworkSwitchStp")
    assert stp["status"] == "not_available" and stp["httpStatus"] == 400
    assert manifest["apiCalls"] == len(fake.requests)
    assert manifest["unconfiguredSsidSlotsSkipped"] == {"N_1": ["1"]}
    assert manifest["changeLog"]["entries"] == 3, "every entry once, oldest included, boundary repeats dropped"
    assert [e["ts"][:10] for e in read_json(out / "changelog.json")] == ["2026-11-28", "2026-11-27", "2026-11-26"]

    # Layout: one folder per org, network, template and device; items as files in a folder.
    assert (out / "organization" / "getOrganization.json").exists()
    assert (out / "organization" / "getOrganizationDevices.json").exists()
    assert (out / "networks" / "N_1" / "getNetworkWirelessSsids.json").exists()
    assert (out / "networks" / "N_1" / "getNetworkWirelessSsidFirewallL3FirewallRules" / "0.json").exists()
    assert not (out / "networks" / "N_1" / "getNetworkWirelessSsidFirewallL3FirewallRules" / "1.json").exists()
    assert (out / "devices" / "Q2XX-XXXX-0002" / "getDeviceSwitchPorts.json").exists()
    assert (out / "templates").exists() or manifest["templates"]
    # Sections of products a network lacks are never asked for.
    assert not any(r.url.path.endswith("/networks/N_2/wireless/ssids") for r in fake.requests)
    assert not any(e["target"] == "N_2" and "Wireless" in e["operationId"] for e in manifest["sections"])

    # Sorted keys so runs diff cleanly.
    text = (out / "networks" / "N_1" / "getNetworkWirelessSsids.json").read_text(encoding="utf-8")
    assert text == json.dumps(json.loads(text), sort_keys=True, indent=2, ensure_ascii=False) + "\n"

    # Secrets are redacted by default, in sections and in the change log.
    everything = all_text(out)
    for secret in (FAKE_PSK, FAKE_RADIUS, FAKE_COMMUNITY, "old-fake-psk", "new-fake-psk"):
        assert secret not in everything
    assert read_json(out / "networks" / "N_1" / "getNetworkWirelessSsids.json")[0]["psk"] == "<redacted>"
    assert read_json(out / "organization" / "getOrganizationSnmp.json")["v2CommunityString"] == "<redacted>"
    assert read_json(out / "changelog.json")[0]["newValue"] == "<redacted>"
    assert manifest["secretsIncluded"] is False

    # The key is nowhere: not in files, not in the summary, not in the verbose log.
    assert FAKE_KEY not in everything
    assert FAKE_KEY not in captured.out and FAKE_KEY not in captured.err
    assert "GET" in captured.err and "<redacted>" in captured.err


def test_include_secrets_keeps_them(env_key, fake, tmp_path):
    out = tmp_path / "export"
    run(fake, "--org", ORG, "--out", str(out), "--include-secrets")
    assert read_json(out / "networks" / "N_1" / "getNetworkWirelessSsids.json")[0]["psk"] == FAKE_PSK
    policies = read_json(out / "networks" / "N_2" / "getNetworkSwitchAccessPolicies.json")
    assert policies[0]["radiusServers"][0]["secret"] == FAKE_RADIUS
    assert read_json(out / "changelog.json")[0]["newValue"] == "new-fake-psk"
    assert read_json(out / "manifest.json")["secretsIncluded"] is True


def test_clean_run_exits_0(env_key, fake, tmp_path):
    del fake.routes["/networks/N_1/appliance/firewall/l3FirewallRules"]
    assert run(fake, "--org", ORG, "--out", str(tmp_path / "export"), "--no-changelog") == 0
    assert read_json(tmp_path / "export" / "manifest.json")["changeLog"] is None


def test_networks_filter(env_key, fake, tmp_path):
    out = tmp_path / "export"
    run(fake, "--org", ORG, "--out", str(out), "--networks", "Warehouse")
    manifest = read_json(out / "manifest.json")
    assert [n["id"] for n in manifest["networks"]] == ["N_2"]
    assert manifest["templates"] == []
    assert not (out / "networks" / "N_1").exists()
    assert (out / "devices" / "Q2XX-XXXX-0002").exists()
    assert not (out / "devices" / "Q2XX-XXXX-0001").exists()
    assert (out / "organization" / "getOrganizationSnmp.json").exists()
    assert not any("/networks/N_1/" in r.url.path for r in fake.requests)


def test_unknown_network_exits_2(env_key, fake, tmp_path):
    assert run(fake, "--org", ORG, "--out", str(tmp_path / "export"), "--networks", "Nowhere") == 2


def test_refuses_a_folder_holding_other_files(env_key, fake, tmp_path):
    out = tmp_path / "busy"
    out.mkdir()
    (out / "notes.txt").write_text("mine", encoding="utf-8")
    assert run(fake, "--org", ORG, "--out", str(out)) == 2
    assert (out / "notes.txt").read_text(encoding="utf-8") == "mine"


def test_second_export_into_the_same_folder_replaces_its_own_files(env_key, fake, tmp_path):
    out = tmp_path / "repo"
    run(fake, "--org", ORG, "--out", str(out))
    (out / ".git").mkdir()
    (out / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    stale = out / "networks" / "N_9" / "getNetworkSettings.json"
    stale.parent.mkdir(parents=True)
    stale.write_text("{}", encoding="utf-8")
    run(fake, "--org", ORG, "--out", str(out))
    assert (out / ".git" / "HEAD").exists()
    assert not stale.exists()
    assert (out / "manifest.json").exists()


def test_default_out_name():
    from datetime import datetime, timezone
    p = cli.default_out("123456", datetime(2026, 11, 29, 15, 0, 0, tzinfo=timezone.utc))
    assert p.name == "meraki-export-123456-20261129T150000Z"


# ---- review fixes ----

POSIX = os.name == "posix"


@pytest.mark.skipif(not POSIX, reason="POSIX permissions; on Windows the folder's own ACLs apply")
def test_output_folder_is_0700_on_every_run_and_files_are_0600(env_key, fake, tmp_path):
    out = tmp_path / "export"
    run(fake, "--org", ORG, "--out", str(out))
    assert stat.S_IMODE(out.stat().st_mode) == 0o700
    out.chmod(0o755)  # opened up on purpose, to prove the next run closes it again
    run(fake, "--org", ORG, "--out", str(out))
    assert stat.S_IMODE(out.stat().st_mode) == 0o700
    files = list(out.rglob("*.json"))
    assert files and all(stat.S_IMODE(p.stat().st_mode) == 0o600 for p in files)
    folders = [p for p in out.rglob("*") if p.is_dir()]
    assert all(stat.S_IMODE(p.stat().st_mode) == 0o700 for p in folders)


def test_files_are_utf8_with_lf_line_ends(env_key, fake, tmp_path):
    fake.json("/networks/N_1/appliance/vlans", [{"id": 1, "name": "Café ünïcode", "subnet": "192.168.1.0/24"}])
    out = tmp_path / "export"
    run(fake, "--org", ORG, "--out", str(out))
    raw = (out / "networks" / "N_1" / "getNetworkApplianceVlans.json").read_bytes()
    assert b"\r\n" not in raw and raw.endswith(b"\n")
    assert "Café ünïcode" in raw.decode("utf-8")


def test_a_folder_that_cannot_be_written_exits_2_with_one_line(env_key, fake, tmp_path, capsys):
    blocker = tmp_path / "file"
    blocker.write_text("x", encoding="utf-8")
    assert run(fake, "--org", ORG, "--out", str(blocker / "export")) == 2
    err = capsys.readouterr().err.strip().splitlines()
    assert len(err) == 1 and err[0].startswith("Could not write the export")
    assert "Traceback" not in "\n".join(err)


def test_unexpected_errors_exit_4_with_one_line_and_no_secrets(env_key, tmp_path, capsys):
    def boom(request):
        msg = f"surprise {request.headers.get('Authorization')}"
        raise RuntimeError(msg)
    code = cli.main(["--org", ORG, "--out", str(tmp_path / "x")], transport=httpx.MockTransport(boom),
                    sleep=lambda s: None)
    err = capsys.readouterr().err
    assert code == 4
    assert len(err.strip().splitlines()) == 1 and "Traceback" not in err
    assert FAKE_KEY not in err

    code = cli.main(["--org", ORG, "--out", str(tmp_path / "x"), "--verbose"], transport=httpx.MockTransport(boom),
                    sleep=lambda s: None)
    err = capsys.readouterr().err
    assert code == 4 and "Traceback" in err and FAKE_KEY not in err


def test_an_invalid_url_exits_4_with_one_line(env_key, tmp_path, capsys):
    def bad(request):
        raise httpx.InvalidURL("Invalid URL")
    assert cli.main(["--org", ORG, "--out", str(tmp_path / "x")], transport=httpx.MockTransport(bad),
                    sleep=lambda s: None) == 4
    assert len(capsys.readouterr().err.strip().splitlines()) == 1


def test_a_bad_base_url_exits_2(env_key, capsys):
    assert cli.main(["--base-url", "http://api.meraki.com/api/v1"]) == 2


def test_400_is_not_available_only_when_meraki_says_the_feature_does_not_apply(env_key, fake, tmp_path):
    fake.routes["/networks/N_2/switch/mtu"] = fake.error(400, "Invalid device type for this request: wrong param")
    fake.routes["/networks/N_2/switch/stormControl"] = fake.error(400, "Storm control is not supported on MS120")
    fake.routes["/networks/N_2/switch/settings"] = fake.response(400, {})
    out = tmp_path / "export"
    run(fake, "--org", ORG, "--out", str(out))
    by = {(e["target"], e["operationId"]): e for e in read_json(out / "manifest.json")["sections"]}
    assert by[("N_2", "getNetworkSwitchMtu")]["status"] == "failed"
    assert by[("N_2", "getNetworkSwitchStormControl")]["status"] == "not_available"
    assert by[("N_2", "getNetworkSwitchSettings")]["status"] == "failed", "a bare 400 says nothing about the feature"
    assert by[("N_2", "getNetworkSwitchStp")]["status"] == "not_available"
    assert by[("N_1", "getNetworkApplianceVpnBgp")]["httpStatus"] == 404
    assert by[("N_1", "getNetworkApplianceVpnBgp")]["status"] == "not_available"


@pytest.mark.parametrize(("status", "expected"), [(200, "covered"), (500, "failed"), (404, "not_available")])
def test_covered_takes_the_list_status(env_key, fake, tmp_path, status, expected):
    if status != 200:
        fake.routes["/networks/N_1/wireless/ssids"] = fake.error(status, "list trouble")
    out = tmp_path / "export"
    run(fake, "--org", ORG, "--out", str(out))
    entry = next(e for e in read_json(out / "manifest.json")["sections"]
                 if e["target"] == "N_1" and e["operationId"] == "getNetworkWirelessSsid")
    assert entry["status"] == expected
    if status != 200:
        assert "getNetworkWirelessSsids" in entry["reason"]


def test_change_log_walk_through_prev_with_meraki_paging(env_key, fake, tmp_path):
    out = tmp_path / "export"
    run(fake, "--org", ORG, "--out", str(out))
    log = read_json(out / "manifest.json")["changeLog"]
    assert log["status"] == "read" and log["entries"] == 3


def test_a_socks_proxy_without_socks_support_exits_2_with_one_line(env_key, monkeypatch, capsys):
    for var in ("HTTPS_PROXY", "https_proxy", "NO_PROXY", "no_proxy", "all_proxy"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("ALL_PROXY", "socks5://127.0.0.1:1080")
    import builtins
    real_import = builtins.__import__

    def no_socksio(name, *args, **kwargs):
        if name == "socksio" or name.startswith("socksio."):
            raise ImportError("No module named 'socksio'")
        return real_import(name, *args, **kwargs)
    monkeypatch.setattr(builtins, "__import__", no_socksio)
    assert cli.main([]) == 2
    err = capsys.readouterr().err.strip().splitlines()
    assert len(err) == 1 and "httpx[socks]" in err[0] and "Traceback" not in err[0]


@pytest.mark.skipif(
    not hasattr(signal, "SIGALRM"),
    reason="no SIGALRM on Windows, so the prompt has no time limit there (README)",
)
def test_hidden_prompt_gives_up_after_its_timeout(monkeypatch, fake, capsys):
    import time
    monkeypatch.delenv(cli.ENV_KEY, raising=False)
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr(cli, "PROMPT_TIMEOUT", 0.2)

    def nobody_types(prompt):
        time.sleep(5)
        return FAKE_KEY
    monkeypatch.setattr("getpass.getpass", nobody_types)
    started = time.monotonic()
    code = run(fake, "--org", ORG)
    assert code == 2 and time.monotonic() - started < 3
    assert "No key was typed within" in capsys.readouterr().err
    assert fake.requests == []


@pytest.mark.parametrize("error", [EOFError, KeyboardInterrupt])
def test_hidden_prompt_end_of_input_exits_2(monkeypatch, fake, error):
    monkeypatch.delenv(cli.ENV_KEY, raising=False)
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)

    def eof(prompt):
        raise error
    monkeypatch.setattr("getpass.getpass", eof)
    assert run(fake, "--org", ORG) == 2
