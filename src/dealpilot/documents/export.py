"""An approved follow-up as a file that opens as a draft in a mail app. The rep sends it."""

from email.message import EmailMessage
from email.policy import SMTP
from email.utils import formataddr

from dealpilot.documents.content import EmailContent


def to_eml(email: EmailContent) -> bytes:
    message = EmailMessage(policy=SMTP)
    # EmailMessage refuses line breaks in headers, so an edited subject can't add recipients.
    message["From"] = formataddr((email.sender.name, email.sender.email))
    message["To"] = ", ".join(formataddr((p.name, p.email)) for p in email.to)
    message["Subject"] = email.subject
    message["X-Unsent"] = "1"  # Outlook opens the file as a draft instead of a received mail
    message.set_content(email.body)
    return message.as_bytes()
