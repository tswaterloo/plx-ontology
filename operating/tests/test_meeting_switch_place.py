"""The meeting access switch has one place (``operating.meeting_audience.SETTINGS_ENV``): the
plain settings file ``@PLX_SETTINGS@/meetings.env``, read by the API and by the learning job
(memory commitments). 12-16: plx-learning read none of the switch's files and logged
``staff_access_off`` every hour. The file carries no credential: a unit reading the services'
credential file (``plx.env``) would hold the business systems' credentials (SEC-S-05,
tests/test_deploy_release)."""

from __future__ import annotations

from pathlib import Path
import unittest

from operating import meeting_audience

REPO = Path(__file__).resolve().parents[2]


class SwitchInOnePlaceTest(unittest.TestCase):
    def test_the_api_and_the_learning_job_read_the_one_plain_settings_file(self):
        for unit in ("plx-api.service", "plx-learning.service"):
            text = (REPO / "deploy" / "systemd" / unit).read_text()
            self.assertIn("EnvironmentFile=-@PLX_SETTINGS@/meetings.env", text, unit)
            # the switch never brings the credential file with it
            self.assertNotIn("@PLX_SECRETS@/plx.env", text, unit)
        self.assertEqual(meeting_audience.SETTINGS_ENV,
                         (meeting_audience.MODE_ENV, meeting_audience.MIN_PEOPLE_ENV))

    def test_the_names_read_from_the_file_decide_the_door(self):
        self.assertFalse(meeting_audience.attendees_read({}))
        self.assertTrue(meeting_audience.attendees_read(
            {meeting_audience.MODE_ENV: "attendees"}))
        self.assertTrue(meeting_audience.departments_read(
            {meeting_audience.MODE_ENV: "department"}))
        self.assertEqual(meeting_audience.min_people(
            {meeting_audience.MIN_PEOPLE_ENV: "4"}), 4)


if __name__ == "__main__":
    unittest.main()
