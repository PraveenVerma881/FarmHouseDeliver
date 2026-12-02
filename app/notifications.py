"""Email and SMS delivery for durable order notification jobs."""
from __future__ import annotations

import asyncio
import base64
import os
import smtplib
import urllib.parse
import urllib.request
import urllib.error
from email.message import EmailMessage


class NotificationProviderError(RuntimeError):
    pass


def configured_channels() -> list[str]:
    channels=[]
    if os.getenv("SMTP_HOST") and os.getenv("SMTP_FROM"):
        channels.append("email")
    if os.getenv("TWILIO_ACCOUNT_SID") and os.getenv("TWILIO_AUTH_TOKEN") and os.getenv("TWILIO_FROM"):
        channels.append("sms")
    return channels


def _copy(event_type: str, order_id: str) -> tuple[str, str]:
    short=order_id[-8:]
    label=event_type.removeprefix("order.").replace("_"," ").title()
    if event_type.startswith("vendor."):
        subject=f"FarmFresh supply request {short}: {label}"
        body=f"FarmFresh supply request {short} update: {label}. Sign in to view the request."
    elif event_type.startswith("driver."):
        subject=f"FarmFresh delivery job {short}: {label}"
        body=f"FarmFresh delivery job {short} update: {label}. Sign in to view the job."
    else:
        subject=f"FarmFresh order {short}: {label}"
        body=f"Your FarmFresh order {short} update: {label}. Sign in to view order details."
    return subject,body


def _send_email(recipient: str, subject: str, body: str) -> None:
    message=EmailMessage()
    message["Subject"]=subject
    message["From"]=os.environ["SMTP_FROM"]
    message["To"]=recipient
    message.set_content(body)
    with smtplib.SMTP(os.environ["SMTP_HOST"],int(os.getenv("SMTP_PORT","587")),timeout=10) as client:
        client.starttls()
        if os.getenv("SMTP_USERNAME"):
            client.login(os.environ["SMTP_USERNAME"],os.environ["SMTP_PASSWORD"])
        client.send_message(message)


def _send_sms(recipient: str, body: str) -> None:
    account=os.environ["TWILIO_ACCOUNT_SID"]
    data=urllib.parse.urlencode({"To":recipient,"From":os.environ["TWILIO_FROM"],"Body":body}).encode()
    req=urllib.request.Request(f"https://api.twilio.com/2010-04-01/Accounts/{account}/Messages.json",data=data)
    token=base64.b64encode(f"{account}:{os.environ['TWILIO_AUTH_TOKEN']}".encode()).decode()
    req.add_header("Authorization",f"Basic {token}")
    with urllib.request.urlopen(req,timeout=10) as response:
        if response.status>=300:
            raise NotificationProviderError("SMS provider rejected notification")


async def deliver_order_notification(channel: str, recipient: str, event_type: str, order_id: str) -> None:
    subject,body=_copy(event_type,order_id)
    try:
        if channel=="email":
            await asyncio.to_thread(_send_email,recipient,subject,body)
        elif channel=="sms":
            await asyncio.to_thread(_send_sms,recipient,body)
        else:
            raise NotificationProviderError("Unsupported notification channel")
    except smtplib.SMTPAuthenticationError as exc:
        raise NotificationProviderError("SMTP authentication failed; check SMTP_USERNAME and SMTP_PASSWORD") from exc
    except smtplib.SMTPRecipientsRefused as exc:
        raise NotificationProviderError("SMTP rejected the recipient address") from exc
    except smtplib.SMTPException as exc:
        raise NotificationProviderError(f"SMTP delivery failed ({type(exc).__name__})") from exc
    except urllib.error.HTTPError as exc:
        raise NotificationProviderError(f"Twilio rejected the request (HTTP {exc.code})") from exc
    except urllib.error.URLError as exc:
        reason = type(exc.reason).__name__ if exc.reason else "connection error"
        raise NotificationProviderError(f"Could not connect to notification provider ({reason})") from exc
    except (KeyError, ValueError) as exc:
        raise NotificationProviderError(f"Notification provider configuration is incomplete or invalid ({type(exc).__name__})") from exc
    except Exception as exc:
        raise NotificationProviderError(f"Notification provider failed ({type(exc).__name__})") from exc
