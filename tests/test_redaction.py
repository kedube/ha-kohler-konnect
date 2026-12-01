"""What a product's diagnostics keep out: identity, location, secrets, and owner names."""

from __future__ import annotations


def test_names_the_owner_chose_are_redacted_from_a_products_replies():
    from homeassistant.components.diagnostics import REDACTED

    from custom_components.kohler_konnect.redaction import redact_report

    report = {
        "replies": {
            "state": {"logicalName": "Master Bath", "deviceLogicalName": "Upstairs"},
            "profiles": [{"logicalname": "Sam", "mode": 2}],
        }
    }

    cleaned = redact_report(report, ())

    assert cleaned["replies"]["state"] == {
        "logicalName": REDACTED,
        "deviceLogicalName": REDACTED,
    }
    assert cleaned["replies"]["profiles"] == [{"logicalname": REDACTED, "mode": 2}]
