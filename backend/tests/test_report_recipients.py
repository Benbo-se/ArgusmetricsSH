"""A report can go to up to five people, each mailed on their own (#218)."""
import pytest

from app.services.email_reports_service import (
    EmailReportsService, MAX_RECIPIENTS, normalise_recipients, report_recipients,
)


@pytest.mark.parametrize(
    "typed, stored",
    [
        ("a@example.com", "a@example.com"),
        ("a@example.com, b@example.org", "a@example.com, b@example.org"),
        ("a@example.com;b@example.org\nc@example.net", "a@example.com, b@example.org, c@example.net"),
        ("  a@EXAMPLE.com  ", "a@example.com"),
        ("a@example.com, A@example.com", "a@example.com"),
        ("", None),
        (None, None),
        (" , ; ", None),
    ],
)
def test_a_list_is_stored_one_way(typed, stored):
    assert normalise_recipients(typed) == stored


@pytest.mark.parametrize(
    "typed, says",
    [
        ("not-an-address", "not-an-address is not an email address"),
        ("a@example.com, nope", "nope is not an email address"),
        (", ".join(f"p{i}@example.com" for i in range(MAX_RECIPIENTS + 1)), "at most 5"),
    ],
)
def test_what_cannot_be_mailed_is_refused_with_a_sentence(typed, says):
    with pytest.raises(ValueError) as refused:
        normalise_recipients(typed)
    assert says in str(refused.value)


def test_the_stored_list_reads_back_as_addresses():
    assert report_recipients("a@example.com, b@example.org") == ["a@example.com", "b@example.org"]
    assert report_recipients(None) == []


def _configure(owner_client, website, recipient):
    return owner_client.put(
        f"/api/v1/websites/{website['id']}/email-reports",
        json={"enabled": True, "frequency": "weekly", "recipient": recipient, "day": 1},
    )


def test_the_settings_store_several(owner_client, db, website):
    saved = _configure(owner_client, website, "a@example.com; b@example.org a@example.com")
    assert saved.status_code == 200, saved.text
    assert saved.json()["email_reports_recipient"] == "a@example.com, b@example.org"


def test_the_settings_refuse_six(owner_client, website):
    refused = _configure(owner_client, website, ", ".join(f"p{i}@example.com" for i in range(6)))
    assert refused.status_code == 422
    assert "at most 5" in refused.text


def test_the_settings_refuse_a_bad_address_by_name(owner_client, website):
    refused = _configure(owner_client, website, "a@example.com, nope")
    assert refused.status_code == 422
    assert "nope is not an email address" in refused.text


def test_the_other_endpoint_takes_a_list_too(owner_client, db, website):
    saved = owner_client.post(
        "/api/v1/email-reports/configure",
        json={"website_id": website["id"], "enabled": True, "frequency": "weekly",
              "recipient": "a@example.com,b@example.org", "day": 1},
    )
    assert saved.status_code == 200, saved.text
    assert saved.json()["config"]["recipient"] == "a@example.com, b@example.org"


def test_each_recipient_gets_a_mail_of_their_own(owner_client, db, website, monkeypatch):
    from app.services import email_service as email_module

    sent = []
    monkeypatch.setattr(
        email_module.email_service, "send_email",
        lambda to, subject, html_content, **kw: sent.append(to) or True,
    )
    assert _configure(owner_client, website, "a@example.com, b@example.org").status_code == 200
    assert EmailReportsService(db).send_report(website["id"]) is True
    assert sent == ["a@example.com", "b@example.org"], "one mail per address, nobody sees the others"


def test_a_failed_recipient_fails_the_send(owner_client, db, website, monkeypatch):
    from app.services import email_service as email_module

    monkeypatch.setattr(
        email_module.email_service, "send_email",
        lambda to, subject, html_content, **kw: to != "b@example.org",
    )
    assert _configure(owner_client, website, "a@example.com, b@example.org").status_code == 200
    assert EmailReportsService(db).send_report(website["id"]) is False


def test_the_settings_field_takes_a_list(owner_client, website):
    page = owner_client.get(f"/dashboard/website/{website['id']}/settings").text
    field = page.split("data-report-recipients")[0].rsplit("<input", 1)[1]
    assert "multiple" in field
    assert "Up to five addresses" in page
