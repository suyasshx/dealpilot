"""An approved follow-up as a file that opens as a draft in a mail app. The rep sends it."""

from email.headerregistry import Address
from email.message import EmailMessage
from email.policy import SMTP, SMTPUTF8

from dealpilot.documents.content import EmailContent, Person


def _address(person: Person) -> Address:
    username, _, domain = person.email.rpartition("@")
    return Address(person.name, username, domain)


def to_eml(email: EmailContent) -> bytes:
    plain = all(p.email.isascii() for p in (email.sender, *email.to))
    message = EmailMessage(policy=SMTP if plain else SMTPUTF8)
    # EmailMessage refuses line breaks in headers, so an edited subject can't add recipients.
    message["From"] = _address(email.sender)
    message["To"] = [_address(p) for p in email.to]
    message["Subject"] = email.subject
    message["X-Unsent"] = "1"  # Outlook opens the file as a draft instead of a received mail
    message.set_content(email.body)
    return message.as_bytes()
