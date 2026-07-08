import os
import smtplib
from email.mime.text import MIMEText

SMTP_HOST = os.environ.get("SMTP_HOST", "smtp.gmail.com")
SMTP_PORT = int(os.environ.get("SMTP_PORT", "587"))
SENDER_EMAIL = os.environ.get("EMAIL_ADDRESS", "")
SENDER_PASSWORD = os.environ.get("EMAIL_PASSWORD", "")


def send_email(to_email, subject, body):
    if not SENDER_EMAIL or not SENDER_PASSWORD:
        print(f"[DEMO MODE - no SMTP configured] Would send to {to_email}:\nSubject: {subject}\n{body}\n")
        return False
    msg = MIMEText(body)
    msg["Subject"] = subject
    msg["From"] = SENDER_EMAIL
    msg["To"] = to_email
    try:
        with smtplib.SMTP(SMTP_HOST, SMTP_PORT) as server:
            server.starttls()
            server.login(SENDER_EMAIL, SENDER_PASSWORD)
            server.sendmail(SENDER_EMAIL, [to_email], msg.as_string())
        return True
    except Exception as e:
        print(f"Email send failed: {e}")
        return False


def send_match_alert(to_email, name, matched_title):
    send_email(
        to_email, "CampusConnect: possible match for your Lost & Found post",
        f"Hi {name},\n\nWe found a possible match for your post: \"{matched_title}\".\n"
        f"Log in to CampusConnect to check it out.\n\n— CampusConnect"
    )


def send_login_alert(to_email, name):
    send_email(
        to_email, "New login to your CampusConnect account",
        f"Hi {name},\n\nA new login to your account just happened. If this wasn't you, "
        f"change your password immediately.\n\n— CampusConnect"
    )
