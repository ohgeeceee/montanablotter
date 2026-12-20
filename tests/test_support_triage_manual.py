import sys

sys.path.insert(0, "/opt/montanablotter")

import support_triage as st

st.ensure_support_tickets()
print("counties:", len(st.MONTANA_COUNTIES))

print("\n-- lookup booking --")
print(st.lookup_record(booking_id="20261891"))

print("\n-- lookup name --")
print(st.lookup_record(name="Alvear"))
print(st.lookup_record(name="Alvear", county="Flathead"))
print(st.lookup_record(county="Hill"))

print("\n-- entities --")
for text in [
    "I'm asking about my brother, John Smith, in Hill County. Booking 20261891.",
    "Please correct the spelling of Jane Doe in Cascade County. She was released.",
    "Do you offer API access for bail bondsmen in Cascade County?",
]:
    print(st.extract_entities(text))

cases = [
    ("Removal", "Please remove my name from the site. I have a court order."),
    ("Correction", "This is wrong. My name is misspelled and I was released yesterday."),
    ("Legal", "My lawyer says I'm suing you for defamation."),
    ("B2B", "Do you offer API access for bail bondsmen in Cascade County?"),
    ("Bug", "The search page is broken on my phone."),
    ("FAQ", "How often is the roster updated?"),
    ("FAQ person", "Is John Smith in jail in Hill County?"),
    ("Spam", "Casino bonus click here to win"),
    ("Threat", "I know where you live. Come out."),
    ("Mailing list", "Please remove me from your mailing list."),
]
print("\n-- classification --")
for label, text in cases:
    c = st.classify(text, "", has_attachments=False)
    print(f"{label:14} -> {c['category']:20} {c['urgency']:6} auto={c['auto_reply_eligible']} | {c['reason']}")

print("\n-- draft word counts --")
for cat in ["removal_request", "factual_correction", "b2b_inquiry", "bug_report", "general_faq"]:
    print(cat, len(st.draft_reply(cat).split()))