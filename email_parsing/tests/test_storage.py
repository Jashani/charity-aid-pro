from __future__ import annotations

import json

import httpx
import pytest

from email_parsing import config, storage

SOURCE_ID = storage.FIELD_IDS["Source ID"]


@pytest.fixture
def airtable(monkeypatch):
    """Fake Airtable API. Returns the list of create payloads it received."""
    created: list[dict] = []
    state = {"existing": []}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "GET" and path.endswith(config.AIRTABLE_OPPORTUNITIES_TABLE):
            params = request.url.params
            assert "msg-123#" in params["filterByFormula"]
            # Reads use field IDs, so a renamed field does not break the duplicate check.
            assert SOURCE_ID in params["filterByFormula"]
            assert params["returnFieldsByFieldId"] == "true"
            assert params["fields[]"] == SOURCE_ID
            return httpx.Response(200, json={"records": [
                {"id": f"rec{i}", "fields": {SOURCE_ID: sid}}
                for i, sid in enumerate(state["existing"])
            ]})
        if request.method == "POST":
            created.append(json.loads(request.content))
            return httpx.Response(200, json={"records": []})
        return httpx.Response(404)

    client = httpx.Client(base_url="https://api.airtable.test/v0/app", transport=httpx.MockTransport(handler))
    monkeypatch.setattr(storage, "_client", lambda: client)
    yield created, state


def test_opp_to_fields_maps_values(airtable, opportunity, parsed_email):
    opportunity.contact_email = "not an email"
    opportunity.gating = {
        "status": "passed",
        "geography": {"pass": True, "reasoning": "Kent"},
        "score": {"pass": True, "activity_score": 70, "audience_score": 90, "reasoning": "Good fit"},
    }
    opportunity.final_score = 82

    fields = storage.opp_to_fields(opportunity, parsed_email, "msg-123#0")

    assert fields["Opportunity"] == "Community Wellbeing Fund – Example Trust"
    assert fields["Status"] == "New"
    assert fields["Score"] == 82
    assert fields["Deadline"] == "2026-07-01"
    assert fields["Funding Type"] == "Trust & Foundation"
    assert fields["Amount Min"] == 10000
    assert fields["Amount Max"] == 25000
    assert fields["Activity Score"] == 70
    assert fields["Score Reasoning"] == "Good fit"
    for removed in ("Organisation", "Tags", "Gating", "Dismissal Reason", "Amount"):
        assert removed not in fields
    assert fields["Email From"] == "alerts@example.org"
    assert fields["Source ID"] == "msg-123#0"
    # Invalid email and empty values are left out.
    assert "Contact Email" not in fields
    assert "Notes" not in fields


def test_opp_to_fields_keeps_unparseable_deadline_in_notes(airtable, opportunity, parsed_email):
    opportunity.deadline = "end of March"
    fields = storage.opp_to_fields(opportunity, parsed_email, "msg-123#0")
    assert "Deadline" not in fields
    assert fields["Notes"] == "Deadline as written: end of March"


def test_opp_to_fields_unknown_deadline_left_blank(airtable, opportunity, parsed_email):
    opportunity.deadline = "unknown"
    fields = storage.opp_to_fields(opportunity, parsed_email, "msg-123#0")
    assert "Deadline" not in fields
    assert "Notes" not in fields


def test_unknown_programme_left_blank(airtable, opportunity, parsed_email):
    opportunity.program_name = "Unknown"
    fields = storage.opp_to_fields(opportunity, parsed_email, "msg-123#0")
    assert fields["Opportunity"] == "Example Trust"
    assert "Programme" not in fields


def test_store_creates_only_new_records(airtable, opportunity, parsed_email):
    created, state = airtable
    second = opportunity.model_copy(update={"program_name": "Second Fund"})
    parsed_email.opportunities = [opportunity, second]
    state["existing"] = ["msg-123#0"]

    assert storage.store_parsed_email(parsed_email) == 1

    assert len(created) == 1
    assert created[0]["typecast"] is True
    [record] = created[0]["records"]
    # Writes use field IDs: the Dec 2026 rename of "Opportunity" rejected every
    # record written by name.
    assert record["fields"][SOURCE_ID] == "msg-123#1"
    assert record["fields"][storage.FIELD_IDS["Opportunity"]] == "Second Fund – Example Trust"
    assert all(key.startswith("fld") for key in record["fields"])


def test_every_written_field_has_an_id(opportunity, parsed_email):
    """A field written without an ID entry would crash every run that writes it.

    Every optional value is set, so opp_to_fields returns every label it can write.
    """
    opportunity.amount_typical = 15000
    opportunity.contact_name = "Jo Bloggs"
    opportunity.contact_email = "jo@example.org"
    opportunity.notes = "note"
    opportunity.final_score = 82
    opportunity.scored_at = parsed_email.parsed_at
    opportunity.gating = {"score": {"activity_score": 70, "audience_score": 90, "reasoning": "Good fit"}}
    fields = storage.opp_to_fields(opportunity, parsed_email, "msg-123#0")
    assert set(fields) == set(storage.FIELD_IDS)


def test_store_batches_by_ten(airtable, opportunity, parsed_email):
    created, _ = airtable
    parsed_email.opportunities = [opportunity] * 12

    assert storage.store_parsed_email(parsed_email) == 12
    assert [len(c["records"]) for c in created] == [10, 2]


def test_store_no_opportunities_makes_no_requests(airtable, parsed_email):
    created, _ = airtable
    parsed_email.opportunities = []
    assert storage.store_parsed_email(parsed_email) == 0
    assert created == []


def test_email_already_stored(airtable):
    _, state = airtable
    assert storage.email_already_stored("msg-123") is False
    state["existing"] = ["msg-123#0"]
    assert storage.email_already_stored("msg-123") is True
