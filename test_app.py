import base64
import hashlib
import hmac
import sqlite3
import unittest

from app import create_schema, process_event, process_message, verify_signature


class ReservationAssistantTests(unittest.TestCase):
    def setUp(self):
        self.connection = sqlite3.connect(":memory:")
        self.connection.row_factory = sqlite3.Row
        create_schema(self.connection)

    def tearDown(self):
        self.connection.close()

    def test_missing_fields_are_requested_then_saved_when_supplied(self):
        first_reply = process_message(self.connection, "user-a", "日期：2027-12-01")
        self.assertIn("時間、人數、Email", first_reply)
        final_reply = process_message(
            self.connection,
            "user-a",
            "時間：18:30；人數：2；Email：guest@example.com",
        )
        self.assertTrue(final_reply.startswith("已預約成功"))
        reservation = self.connection.execute(
            "SELECT reservation_date, reservation_time, party_size, email, table_name FROM reservations"
        ).fetchone()
        self.assertEqual(
            tuple(reservation),
            ("2027-12-01", "18:30", 2, "guest@example.com", "雙人桌-1"),
        )

    def test_outside_business_hours_is_rejected(self):
        reply = process_message(
            self.connection,
            "user-a",
            "日期：2027-12-01；時間：16:30；人數：2；Email：guest@example.com",
        )
        self.assertIn("營業時間", reply)

    def test_party_over_four_is_rejected(self):
        reply = process_message(
            self.connection,
            "user-a",
            "日期：2027-12-01；時間：18:30；人數：5；Email：guest@example.com",
        )
        self.assertIn("最多可預約 4 人", reply)

    def test_four_person_table_is_used_for_three_or_four_people(self):
        reply = process_message(
            self.connection,
            "user-a",
            "日期：2027-12-01；時間：18:30；人數：4；Email：guest@example.com",
        )
        self.assertIn("四人桌-1", reply)

    def test_double_table_is_full_after_six_reservations(self):
        for number in range(6):
            reply = process_message(
                self.connection,
                f"user-{number}",
                "日期：2027-12-01；時間：18:30；人數：2；Email：guest@example.com",
            )
            self.assertTrue(reply.startswith("已預約成功"))
        reply = process_message(
            self.connection,
            "user-extra",
            "日期：2027-12-01；時間：18:30；人數：2；Email：guest@example.com",
        )
        self.assertIn("已訂滿", reply)

    def test_webhook_redelivery_does_not_duplicate_a_reservation(self):
        event = {
            "type": "message",
            "webhookEventId": "event-1",
            "replyToken": "reply-token",
            "source": {"type": "user", "userId": "user-a"},
            "message": {
                "type": "text",
                "text": "日期：2027-12-01 時間：18:30 人數：2 Email：guest@example.com",
            },
        }
        with self.connection:
            first = process_event(self.connection, event)
        with self.connection:
            retry = process_event(self.connection, event)

        self.assertEqual(first, retry)
        self.assertEqual(
            self.connection.execute("SELECT COUNT(*) FROM reservations").fetchone()[0],
            1,
        )

    def test_line_signature_verification(self):
        body = b'{"events":[]}'
        secret = "local-test-secret"
        signature = base64.b64encode(
            hmac.new(secret.encode(), body, hashlib.sha256).digest()
        ).decode()
        self.assertTrue(verify_signature(body, signature, secret))
        self.assertFalse(verify_signature(body, "invalid", secret))


if __name__ == "__main__":
    unittest.main()
