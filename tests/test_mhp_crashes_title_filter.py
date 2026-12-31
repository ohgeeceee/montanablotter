"""Regression tests for the MHP crash-title predicate.

The news feed is mostly announcements, awards and safety tips. Only titles
that describe a crash/collision should become crash_incidents rows; the
bare "traffic" match used to turn "Traffic Safety Tips" into a fake crash.
"""

from services.ingestion.fetchers.mhp_crashes import _is_crash_title


def test_real_crash_titles_accepted():
    assert _is_crash_title(
        "Six-Year-Old Pedestrian Struck by Vehicle in Morning Crash Near Missoula"
    )
    assert _is_crash_title("MHP Sergeant Involved in Head-On Collision")
    assert _is_crash_title("Suspect Apprehended in Fatal Hit and Run")
    assert _is_crash_title(
        "Fatal Motor Vehicle Crash Involving Big Horn County Sheriff"
    )


def test_non_crash_titles_rejected():
    assert not _is_crash_title(
        "Montana Highway Patrol Offers Back To School Traffic Safety Tips To Keep Kids Safe"
    )
    assert not _is_crash_title(
        "MHP Traffic Stop Leads to Seizure of 28 lbs. of Meth, Federal Convictions & Disbandment of Drug Smuggling Ring"
    )
    assert not _is_crash_title(
        "MHP provides details on officer involved critical incident in Big Timber"
    )
    assert not _is_crash_title("Montana Highway Patrol commissions seven new troopers")