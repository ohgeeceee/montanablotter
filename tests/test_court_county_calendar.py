"""Parser tests for county-published district court calendar PDFs."""

import unittest

from services.court.county_calendar_scraper import (
    _parse_calendar,
    _parse_date,
    _parse_time,
)


class CountyCalendarParserTests(unittest.TestCase):
    def test_parse_calendar_reads_hearing_blocks(self) -> None:
        text = (
            'As of 12/24/2026 2:29 PM Hearings/Appts on 12/28/2026 '
            'for Judge Knisely, Mary Jane\n'
            '   12/28/2026 9:11 AM 12/28/2026 9:11 AM          Hearing\n'
            '   Bellrock, Brooke Bridgette\n'
            '   DC-56-2023-0001413-IN                          - set in 12/15/26 hrg\n'
            '   12/28/2026 10:00 AM 12/28/2026 10:00 AM        Change of Plea\n'
            '   Cameron, Sheena Michelle\n'
            '   DC-56-2026-0000819-IN\n'
            'Dec 24, 2026 2:29 PM\n'
        )
        events, judge = _parse_calendar(text)
        self.assertEqual(judge, 'Knisely, Mary Jane')
        self.assertEqual(len(events), 2)
        first, second = events
        self.assertEqual(first['event_date'], '2026-12-28')
        self.assertEqual(first['event_time'], '09:11')
        self.assertEqual(first['event_type'], 'Hearing')
        self.assertEqual(first['name'], 'Bellrock, Brooke Bridgette')
        self.assertEqual(first['case_number'], 'DC-56-2023-0001413-IN')
        self.assertEqual(first['note'], 'set in 12/15/26 hrg')
        self.assertEqual(second['event_time'], '10:00')
        self.assertEqual(second['case_number'], 'DC-56-2026-0000819-IN')
        self.assertEqual(second['note'], '')

    def test_parse_calendar_returns_empty_for_non_calendar_text(self) -> None:
        events, judge = _parse_calendar('Request Rejected\nPlease consult your administrator.\n')
        self.assertEqual(events, [])
        self.assertEqual(judge, '')

    def test_parse_date_and_time(self) -> None:
        self.assertEqual(_parse_date('12/28/2026'), '2026-12-28')
        self.assertEqual(_parse_date('1/4/27'), '2027-01-04')
        self.assertEqual(_parse_date('not a date'), '')
        self.assertEqual(_parse_time('9:11 AM'), '09:11')
        self.assertEqual(_parse_time('12:05 PM'), '12:05')
        self.assertEqual(_parse_time('12:05 AM'), '00:05')
        self.assertEqual(_parse_time('3:30 pm'), '15:30')


if __name__ == '__main__':
    unittest.main()