import argparse
import getpass
import webbrowser

from notifications import NotificationError, authorize_mail


def local_consent(url):
    print("Opening Microsoft sign-in. Sign in as M365_SENDER and approve Mail.Send.")
    print("After the redirect, paste the complete address below, only in this local terminal.")
    print("The redirected page may be blank. Do not share its URL, authorization code or tokens.")
    if not webbrowser.open(url):
        raise NotificationError("Could not open the browser. Configure a default browser and try again.")
    return getpass.getpass("Redirected URL (hidden): ").strip()


def main():
    parser = argparse.ArgumentParser(description="Authorize optional O365 notifications for the current Windows user. Sends no email.")
    parser.parse_args()
    try:
        authorize_mail(local_consent)
    except (NotificationError, KeyboardInterrupt, EOFError) as error:
        print(str(error) if isinstance(error, NotificationError) else "Authorization cancelled.")
        return 1
    print("Email authorization saved with Windows protection. No email was sent.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())