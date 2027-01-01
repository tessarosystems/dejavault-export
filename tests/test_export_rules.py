# Copyright 2026 Tessaro Systems LLC
# SPDX-License-Identifier: Apache-2.0
"""The 400 messages measured on a lab organization, and how each is classified."""

import pytest

from dejavault_export.client import ApiError
from dejavault_export.export import FAILED, NOT_AVAILABLE, status_of

MEASURED_NOT_APPLICABLE = [
    "This endpoint only supports MX devices with wireless capabilities",
    "This endpoint only supports MS networks",
    "Unsupported for networks without a failover capable MX",
    "Unsupported for configuration templates",
    "Intrusion detection is not supported by this network",
    "Advanced Malware Protection (AMP) is not supported by this network",
    "This device does not support SIM configurations.",
    "VLANs are not enabled for this network",
    "Single LAN settings are only available for networks with VLANs disabled",
    "HTTPS inspection is unavailable for this organization.",
    "Storm control is not supported on this network.",
    "This endpoint only supports MS and MR networks",
    "This endpoint is not supported for switches in switch stack",
    "This endpoint currently only supports camera, MT, or wireless networks",
    "This organization does not support Dashboard branding",
    "Unsupported for template networks",
    "This endpoint does not support template networks.",
    "This network does not support NetFlow traffic reporting",
    "Radio settings are not supported on this device",
    "Device does not support N-Uplinks",
    "Cameras are not supported by this endpoint",
    "Event not found or network not authorized",
    "No appliance linked to this network",
    "Missing SSE configuration on Meraki Dashboard",
    "Network must have BLE advertising enabled in unique mode",
]


@pytest.mark.parametrize("message", MEASURED_NOT_APPLICABLE)
def test_measured_400_messages_are_not_available(message):
    assert status_of(ApiError(400, [message], "/x"))[0] == NOT_AVAILABLE


@pytest.mark.parametrize("message", ["'perPage' must be an integer", "Invalid device type for this request",
                                     "Something went wrong", "t0 requires an ISO 8601 timestamp",
                                     "startingAfter token not found", "Network not found",
                                     "This request requires a valid parameter"])
def test_other_400_messages_fail(message):
    assert status_of(ApiError(400, [message], "/x"))[0] == FAILED


def test_a_400_with_no_message_fails_and_a_404_is_not_available():
    assert status_of(ApiError(400, [], "/x"))[0] == FAILED
    assert status_of(ApiError(404, [], "/x"))[0] == NOT_AVAILABLE
    assert status_of(ApiError(500, ["not supported"], "/x"))[0] == FAILED


@pytest.mark.parametrize("message", ["This endpoint requires a Meraki Insight license",
                                     "This feature requires firmware 18.1 or later",
                                     "Requires an appliance in the network", "requires VLANs to be enabled"])
def test_requires_counts_only_for_licenses_firmware_appliances_networks_and_enabled(message):
    assert status_of(ApiError(400, [message], "/x"))[0] == NOT_AVAILABLE
