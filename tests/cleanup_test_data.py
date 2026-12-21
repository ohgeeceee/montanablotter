import imaplib
import os
import shutil
import sqlite3
import sys

sys.path.insert(0, "/opt/montanablotter")
import config

DB = "/opt/montanablotter/blotter.db"
con = sqlite3.connect(DB)
cur = con.cursor()
cur.execute(
    "DELETE FROM support_tickets WHERE sender_handle LIKE 'support-test@%' OR summary LIKE 'TEST%'"
)
print("deleted test tickets:", cur.rowcount)
con.commit()
con.close()

attachment_root = "/opt/montanablotter/support_attachments"
if os.path.isdir(attachment_root):
    for name in os.listdir(attachment_root):
        if name.startswith("support-test-"):
            shutil.rmtree(os.path.join(attachment_root, name), ignore_errors=True)
            print("removed attachment dir:", name)

mail = imaplib.IMAP4_SSL(config.IMAP_SERVER, int(config.IMAP_PORT), timeout=30)
mail.login(config.EMAIL_USER, config.EMAIL_PASSWORD)

folders = [
    "INBOX",
    "INBOX.Support.Pending",
    "INBOX.Support.Replied",
    "INBOX.Support.Ignored",
    "INBOX.Support.Processing",
]
for folder in folders:
    try:
        mail.select(folder)
    except Exception:
        continue
    status, data = mail.uid("SEARCH", None, 'SUBJECT "TEST"')
    if status != "OK" or not data or not data[0]:
        continue
    nums = data[0].split()
    print(f"{folder}: moving {len(nums)} test message(s) to Trash")
    for num in nums:
        try:
            mail.uid("COPY", num, "INBOX.Trash")
            mail.uid("STORE", num, "+FLAGS", "\\Deleted")
            mail.expunge()
        except Exception as exc:
            print("  failed", num, exc)

mail.logout()
print("cleanup done")