"""Per-county summary and exit status for the jail roster ingest.

Regression coverage for the "job_finish status=ok while counties errored"
hole: main() must report a total/ok/failed/skipped breakdown and exit
non-zero when any enabled source hard-fails, while temporary skips stay
non-fatal.
"""

from __future__ import annotations

import io
import sys
import unittest
from contextlib import redirect_stdout
from unittest import mock

import services.ingestion.jail_bookings as jail_bookings


def _summary(*, ok=(), failed=None, skipped=None) -> dict:
    failed = dict(failed or {})
    skipped = dict(skipped or {})
    return {
        "total": len(ok) + len(failed) + len(skipped),
        "ok": list(ok),
        "failed": failed,
        "skipped": skipped,
        "ok_count": len(ok),
        "failed_count": len(failed),
        "skipped_count": len(skipped),
    }


class MainSummaryTests(unittest.TestCase):
    def _run_main(self, summary: dict, *argv: str) -> tuple[str, int | None]:
        out = io.StringIO()
        exit_code: int | None = None

        def fake_ingest(**kwargs):
            kwargs["summary_out"].clear()
            kwargs["summary_out"].update(summary)
            return {}

        with mock.patch.object(
            jail_bookings, "ingest_jail_bookings", side_effect=fake_ingest
        ), redirect_stdout(out), mock.patch.object(
            sys, "argv", ["jail_bookings.py", *argv]
        ):
            try:
                jail_bookings.main()
            except SystemExit as exc:  # noqa: PERF203 - assert the exit status
                exit_code = exc.code
        return out.getvalue(), exit_code

    def test_prints_summary_and_exits_zero_when_all_ok(self) -> None:
        out, exit_code = self._run_main(
            _summary(ok=["cascade", "missoula"]), "--county", "cascade", "--dry-run"
        )
        self.assertIn("jail_summary total=2 ok=2 failed=0 skipped=0", out)
        self.assertIsNone(exit_code)

    def test_exits_one_when_a_county_hard_fails(self) -> None:
        out, exit_code = self._run_main(
            _summary(
                ok=["cascade"],
                failed={"park": "scraper_error: Cloudflare 403"},
            ),
            "--county",
            "cascade",
            "--dry-run",
        )
        self.assertIn("jail_summary total=2 ok=1 failed=1 skipped=0", out)
        self.assertIn("FAILED park: scraper_error: Cloudflare 403", out)
        self.assertEqual(exit_code, 1)

    def test_temporary_skips_do_not_fail_the_run(self) -> None:
        out, exit_code = self._run_main(
            _summary(skipped={"sanders": "temporary_unavailable: roster 404"}),
            "--county",
            "sanders",
            "--dry-run",
        )
        self.assertIn("jail_summary total=1 ok=0 failed=0 skipped=1", out)
        self.assertIn("SKIPPED sanders", out)
        self.assertIsNone(exit_code)


class ClassificationTests(unittest.TestCase):
    def test_source_temporarily_unavailable_is_temporary(self) -> None:
        from services.ingestion.jail_bookings import SourceTemporarilyUnavailable

        failure_type, _ = jail_bookings._classify_scraper_failure(
            SourceTemporarilyUnavailable("refresh failed after 3 attempts")
        )
        self.assertEqual(failure_type, "temporary_unavailable")

    def test_dual_module_class_name_still_temporary(self) -> None:
        # The CLI runs jail_bookings.py as __main__ while fetchers import the
        # package copy, so the exception class object differs even though the
        # name is the same; classification must not rely on isinstance().
        other_copy = type("SourceTemporarilyUnavailable", (Exception,), {})(
            "refresh failed after 3 attempts"
        )
        failure_type, _ = jail_bookings._classify_scraper_failure(other_copy)
        self.assertEqual(failure_type, "temporary_unavailable")

    def test_scraper_error_remains_hard(self) -> None:
        failure_type, _ = jail_bookings._classify_scraper_failure(
            RuntimeError("Parsed zero jail booking rows; refusing to mark releases.")
        )
        self.assertEqual(failure_type, "scraper_error")


if __name__ == "__main__":
    unittest.main()