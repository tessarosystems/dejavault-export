# Copyright 2026 Tessaro Systems LLC
# SPDX-License-Identifier: Apache-2.0
import json

from dejavault_export.redact import REDACTED, redact, redact_change


def test_path_redacts_each_row_of_a_list_answer():
    rows = [{"number": 0, "psk": "fake-one"}, {"number": 1, "psk": None}, {"number": 2}]
    out = redact(rows, ["psk"])
    assert out[0]["psk"] == REDACTED
    assert out[1]["psk"] is None
    assert "psk" not in out[2]
    assert rows[0]["psk"] == "fake-one", "the input is not changed"


def test_nested_paths_and_lists_inside():
    data = {"radiusServers": [{"host": "10.0.0.1", "secret": "s1"}, {"host": "10.0.0.2", "secret": "s2"}],
            "md5AuthenticationKey": {"id": 1, "passphrase": "p"}}
    out = redact(data, ["radiusServers[].secret", "md5AuthenticationKey.passphrase"])
    assert [s["secret"] for s in out["radiusServers"]] == [REDACTED, REDACTED]
    assert out["radiusServers"][0]["host"] == "10.0.0.1"
    assert out["md5AuthenticationKey"] == {"id": 1, "passphrase": REDACTED}


def test_list_leaf_redacts_every_element():
    out = redact({"defaultDestinations": {"httpServerIds": ["aWQx", "aWQy"], "emails": ["a@example.com"]}},
                 ["defaultDestinations.httpServerIds[]"])
    assert out["defaultDestinations"]["httpServerIds"] == [REDACTED, REDACTED]
    assert out["defaultDestinations"]["emails"] == ["a@example.com"]


def test_wrapped_items_paths():
    out = redact({"items": [{"uri": "https://user:fake@example.com"}], "meta": {}}, ["items[].uri"])
    assert out["items"][0]["uri"] == REDACTED


def test_known_secret_key_names_are_redacted_anywhere():
    data = {"a": {"b": [{"sharedSecret": "x", "password": "y", "passwordRequired": True}]}, "communityString": "c"}
    out = redact(data)
    row = out["a"]["b"][0]
    assert row["sharedSecret"] == REDACTED and row["password"] == REDACTED
    assert row["passwordRequired"] is True
    assert out["communityString"] == REDACTED


def test_empty_and_boolean_values_are_kept():
    out = redact({"psk": "", "secret": False, "password": None}, ["psk"])
    assert out == {"psk": "", "secret": False, "password": None}


def test_change_log_secret_label_redacts_both_values():
    entry = {"label": "WPA2 PSK", "oldValue": "old-fake", "newValue": "new-fake", "page": "SSIDs"}
    out = redact_change(entry)
    assert out["oldValue"] == REDACTED and out["newValue"] == REDACTED
    assert out["page"] == "SSIDs"


def test_change_log_json_values_are_masked_by_key():
    entry = {"label": "SNMP", "oldValue": '{"v2CommunityString": "fake", "v2cEnabled": true}', "newValue": "x"}
    out = redact_change(entry)
    assert "fake" not in out["oldValue"]
    assert out["newValue"] == "x"


def test_change_log_plain_entries_are_kept():
    entry = {"label": "VLAN name", "oldValue": "A", "newValue": "B"}
    assert redact_change(entry) == entry


# ---- review fixes ----

def _paths(op):
    from dejavault_export.sections import load
    return next(s for s in load().sections if s.operationId == op).secretPaths


def test_row_relative_paths_reach_rows_wrapped_in_items():
    data = {"items": [{"network": {"id": "N_1"}, "url": "https://fake.example/receiver?token=x", "name": "R"}],
            "meta": {"page": 1}}
    out = redact(data, _paths("getOrganizationWirelessLocationScanningReceivers"))
    assert out["items"][0]["url"] == REDACTED
    assert out["items"][0]["name"] == "R"
    assert out["meta"] == {"page": 1}


def test_ssid_profiles_splash_urls_in_wrapped_rows():
    row = {"ssid": {"splash": {"captivePortal": {"external": {"url": "https://fake.example/portal"}},
                               "redirect": {"override": {"url": "https://fake.example/after"}}}}}
    out = redact({"items": [row], "meta": {}}, _paths("getOrganizationWirelessSsidsProfiles"))
    splash = out["items"][0]["ssid"]["splash"]
    assert splash["captivePortal"]["external"]["url"] == REDACTED
    assert splash["redirect"]["override"]["url"] == REDACTED


def test_items_paths_still_apply_from_the_root():
    out = redact({"items": [{"uri": "https://fake"}]}, ["items[].uri"])
    assert out["items"][0]["uri"] == REDACTED


def test_secret_names_match_by_suffix_without_case_or_underscores():
    data = {"radius_secret": "a", "Secret": "b", "accessToken": "c", "authenticationKey": "d", "v3AuthPass": "e",
            "privPass": "f", "md5_api_key": "g", "hasPassword": "keep", "secretEnabled": "keep",
            "passwordRequired": True, "isSecret": False, "api": {"key": "h"}, "key": "keep"}
    out = redact(data)
    for k in ("radius_secret", "Secret", "accessToken", "authenticationKey", "v3AuthPass", "privPass", "md5_api_key"):
        assert out[k] == REDACTED, k
    assert out["api"]["key"] == REDACTED
    assert out["hasPassword"] == "keep" and out["secretEnabled"] == "keep" and out["key"] == "keep"
    assert out["passwordRequired"] is True and out["isSecret"] is False


def test_lists_of_scalars_under_a_secret_name_are_masked():
    out = redact({"psk": ["one", "two"], "secrets": [{"name": "x"}], "tokens": ["t"]})
    assert out["psk"] == [REDACTED, REDACTED]
    assert out["secrets"] == [{"name": "x"}], "a list of objects is looked into, not replaced"
    assert out["tokens"] == [REDACTED]


def test_json_inside_a_string_is_redacted():
    inner = json.dumps({"psk": "fake", "name": "Staff"})
    out = redact({"payload": inner, "text": "plain"})
    assert "fake" not in out["payload"] and json.loads(out["payload"])["name"] == "Staff"
    assert out["text"] == "plain"


def test_change_log_plain_text_naming_a_secret_is_redacted_whole():
    for value in ("psk: hunter2", "Password=hunter2", "shared secret: hunter2", "radius_secret = x"):
        out = redact_change({"label": "SSID settings", "oldValue": value, "newValue": "name: Staff"})
        assert out["oldValue"] == REDACTED, value
        assert out["newValue"] == "name: Staff"


def test_change_log_nested_json_and_scalar_lists():
    value = json.dumps({"config": json.dumps({"sharedSecret": "fake"}), "psks": ["a", "b"], "name": "x"})
    out = json.loads(redact_change({"label": "Webhook", "oldValue": value, "newValue": ""})["oldValue"])
    assert "fake" not in out["config"]
    assert out["psks"] == [REDACTED, REDACTED]
    assert out["name"] == "x"


# ---- second review ----

def test_change_log_cut_json_with_a_quoted_secret_key_is_redacted():
    out = redact_change({"label": "SSID", "oldValue": '{"psk":"abc", "name": "Sta', "newValue": "x"})
    assert out["oldValue"] == REDACTED
    out = redact_change({"label": "SSID", "oldValue": "{'password': 'abc', trunc", "newValue": "x"})
    assert out["oldValue"] == REDACTED


def test_name_rule_leaves_numbers_and_unrelated_plurals_alone():
    out = redact({"numDifferentPasswords": 3, "passwords": "keep", "secrets": "x", "psks": ["a"], "tokens": "t",
                  "psk": 1234, "secret": ["a", "b"], "password": ["a", 1]})
    assert out["numDifferentPasswords"] == 3
    assert out["passwords"] == "keep", "plurals are limited to psks, tokens and secrets"
    assert out["secrets"] == REDACTED and out["psks"] == [REDACTED] and out["tokens"] == REDACTED
    assert out["psk"] == 1234, "by name, only text is redacted"
    assert out["secret"] == [REDACTED, REDACTED]
    assert out["password"] == ["a", 1], "a mixed list is not a list of strings"


def test_path_rule_still_redacts_any_scalar():
    assert redact({"psk": 1234}, ["psk"])["psk"] == REDACTED
