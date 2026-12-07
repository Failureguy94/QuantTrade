"""Outgoing email backends, without sending anything."""

import io
import json
import urllib.error

import pytest

from app.core.config import Settings
from app.core.email import (
    BrevoEmailSender,
    ConsoleEmailSender,
    Email,
    EmailDeliveryError,
    SmtpEmailSender,
    build_email_sender,
)


def settings(**overrides) -> Settings:
    return Settings(_env_file=None, **overrides)


def test_the_backend_follows_the_setting():
    assert isinstance(build_email_sender(settings()), ConsoleEmailSender)
    smtp = settings(email_backend="smtp", smtp_host="smtp.example.com")
    assert isinstance(build_email_sender(smtp), SmtpEmailSender)
    brevo = settings(email_backend="brevo", brevo_api_key="k", email_from="Q <q@example.com>")
    assert isinstance(build_email_sender(brevo), BrevoEmailSender)


class FakeResponse:
    status = 201

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


async def test_brevo_posts_the_message_with_the_key(monkeypatch):
    sent = []

    def urlopen(request, timeout):
        sent.append(request)
        return FakeResponse()

    monkeypatch.setattr("urllib.request.urlopen", urlopen)
    sender = BrevoEmailSender(
        settings(
            email_backend="brevo",
            brevo_api_key="xkeysib-test",
            email_from="QuantTrade <q@example.com>",
        )
    )
    await sender.send(Email(to="user@example.com", subject="Hello", body="Body text"))

    (request,) = sent
    assert request.full_url == "https://api.brevo.com/v3/smtp/email"
    assert request.get_method() == "POST"
    assert request.get_header("Api-key") == "xkeysib-test"
    assert json.loads(request.data) == {
        "sender": {"email": "q@example.com", "name": "QuantTrade"},
        "to": [{"email": "user@example.com"}],
        "subject": "Hello",
        "textContent": "Body text",
    }


async def test_brevo_refusals_are_reported_without_the_key(monkeypatch):
    def urlopen(request, timeout):
        body = io.BytesIO(b'{"code":"unauthorized","message":"Sender not valid"}')
        raise urllib.error.HTTPError(request.full_url, 400, "Bad Request", {}, body)

    monkeypatch.setattr("urllib.request.urlopen", urlopen)
    sender = BrevoEmailSender(
        settings(email_backend="brevo", brevo_api_key="xkeysib-secret", email_from="q@example.com")
    )
    with pytest.raises(EmailDeliveryError, match="Sender not valid") as caught:
        await sender.send(Email(to="user@example.com", subject="Hi", body="."))
    assert "xkeysib-secret" not in str(caught.value)
    assert "name" not in sender.payload(Email("a@example.com", "s", "b"))["sender"]
