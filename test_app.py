import base64
import hashlib
import hmac
import json
import sqlite3
import unittest

from app import (
    ReservationStructures,
    add_notification,
    cancel_reservation,
    clear_fake_test_data,
    create_schema,
    dashboard_for_date,
    process_event,
    process_message,
    reservation_time_error,
    set_simulated_time,
    verify_signature,
)


class ReservationAssistantTests(unittest.TestCase):
    TEST_DATE = "2026-12-24"

    def setUp(self):
        self.connection = sqlite3.connect(":memory:")
        self.connection.row_factory = sqlite3.Row
        create_schema(self.connection)
        self.connection.execute(
            """INSERT INTO app_state(key, value)
               VALUES ('simulated_now', '2026-12-01T10:00:00+08:00')"""
        )
        self.structures = ReservationStructures()
        self.structures.rebuild(self.connection)

    def tearDown(self):
        self.connection.close()

    @staticmethod
    def phone_for(user_id):
        digits = "".join(character for character in user_id if character.isdigit())
        number = int(digits) if digits else 100 + sum(map(ord, user_id))
        return f"09{number % 100000000:08d}"

    def book(
        self,
        user_id,
        reservation_date=TEST_DATE,
        reservation_time="18:00",
        party_size=2,
        phone=None,
    ):
        return process_message(
            self.connection,
            user_id,
            (
                f"姓名：P01；電話：{phone or self.phone_for(user_id)}；"
                f"日期：{reservation_date}；時間：{reservation_time}；"
                f"人數：{party_size}；Email：{user_id.replace('-', '')}@example.test"
            ),
            self.structures,
        )

    def test_missing_fields_are_requested_then_saved_when_supplied(self):
        first_reply = process_message(
            self.connection,
            "user-a",
            "日期：2026-12-24",
            self.structures,
        )
        self.assertIn("姓名、電話", first_reply)
        final_reply = process_message(
            self.connection,
            "user-a",
            "姓名：P01；電話：0900000001；時間：18:00；人數：2；Email：p01@example.test",
            self.structures,
        )
        self.assertTrue(final_reply.startswith("已預約成功"))
        row = self.connection.execute(
            """SELECT reservation_date, reservation_time, party_size, email,
                      table_name, name, phone FROM reservations"""
        ).fetchone()
        self.assertEqual(
            tuple(row),
            (
                self.TEST_DATE,
                "18:00",
                2,
                "p01@example.test",
                "雙人桌-1",
                "P01",
                "0900000001",
            ),
        )

    def test_outside_business_hours_is_rejected(self):
        reply = self.book("user-a", reservation_time="15:00")
        self.assertIn("營業時間", reply)

    def test_opening_and_latest_seating_times_are_accepted(self):
        for reservation_time in ("11:30", "13:00", "17:00", "18:30"):
            with self.subTest(reservation_time=reservation_time):
                self.assertIsNone(
                    reservation_time_error(self.TEST_DATE, reservation_time)
                )

    def test_late_seating_is_rejected_at_ninety_minute_boundary(self):
        for reservation_time in ("13:01", "14:30", "18:31", "20:00"):
            with self.subTest(reservation_time=reservation_time):
                self.assertIsNotNone(
                    reservation_time_error(self.TEST_DATE, reservation_time)
                )

    def test_customer_can_retry_after_correcting_invalid_time(self):
        reply = self.book("user-a", reservation_time="15:00")
        self.assertIn("營業時間", reply)
        reply = process_message(
            self.connection,
            "user-a",
            "時間：12:00",
            self.structures,
        )
        self.assertTrue(reply.startswith("已預約成功"))

    def test_party_over_four_is_rejected(self):
        reply = self.book("user-a", party_size=5)
        self.assertIn("最多可預約 4 人", reply)

    def test_three_or_four_people_use_four_person_table(self):
        reply = self.book("user-a", party_size=3)
        self.assertIn("四人桌-1", reply)

    def test_six_double_tables_are_full_after_six_reservations(self):
        for number in range(1, 7):
            reply = self.book(f"user-{number}", party_size=2)
            self.assertTrue(reply.startswith("已預約成功"))
        reply = self.book("user-8", party_size=2)
        self.assertIn("雙人桌已客滿", reply)

    def test_four_person_tables_are_limited_to_six(self):
        for number in range(1, 7):
            reply = self.book(f"user-{number}", party_size=4)
            self.assertIn(f"四人桌-{number}", reply)
        reply = self.book("user-8", party_size=4)
        self.assertIn("四人桌已客滿", reply)

    def test_table_is_reusable_between_lunch_and_dinner(self):
        lunch_reply = self.book("user-lunch", reservation_time="12:30")
        dinner_reply = self.book("user-dinner", reservation_time="17:00")
        self.assertIn("雙人桌-1", lunch_reply)
        self.assertIn("雙人桌-1", dinner_reply)

    def test_date_filter_returns_only_selected_day_reservations(self):
        self.book("user-a")
        self.book("user-b", reservation_date="2026-12-25")
        dashboard = dashboard_for_date(self.connection, "2026-12-25")
        self.assertEqual(len(dashboard["rows"]), 1)
        self.assertEqual(dashboard["rows"][0]["reservation_date"], "2026-12-25")
        self.assertEqual(dashboard["rows"][0]["reservation_time"], "18:00")

    def test_duplicate_phone_requires_confirmation_before_second_booking(self):
        phone = "0900000001"
        self.book("user-a", phone=phone, reservation_time="17:00")
        prompt = self.book("user-a", phone=phone, reservation_time="18:00")
        self.assertIn("回覆「確認」", prompt)
        self.assertEqual(
            self.connection.execute("SELECT COUNT(*) FROM reservations").fetchone()[0],
            1,
        )
        reply = process_message(
            self.connection, "user-a", "確認", self.structures
        )
        self.assertTrue(reply.startswith("已預約成功"))
        self.assertEqual(
            self.connection.execute("SELECT COUNT(*) FROM reservations").fetchone()[0],
            2,
        )

    def test_lookup_and_cancellation_by_reservation_id(self):
        self.book("user-a", phone="0900-000-001")
        reservation_id = self.connection.execute(
            "SELECT id FROM reservations"
        ).fetchone()["id"]
        details = process_message(
            self.connection,
            "user-a",
            f"查詢 {reservation_id}",
            self.structures,
        )
        self.assertIn(reservation_id, details)
        by_phone = process_message(
            self.connection,
            "user-a",
            "查詢 0900-000-001",
            self.structures,
        )
        self.assertIn(reservation_id, by_phone)
        reply = process_message(
            self.connection,
            "user-a",
            f"取消 {reservation_id}",
            self.structures,
        )
        self.assertIn("已取消", reply)
        self.assertEqual(
            self.connection.execute(
                "SELECT status FROM reservations WHERE id = ?",
                (reservation_id,),
            ).fetchone()["status"],
            "已取消",
        )

    def test_cancellation_triggers_waitlist_hold_and_confirmation(self):
        for number in range(1, 7):
            self.book(f"user-{number}")
        self.book("user-8")
        queued = process_message(
            self.connection, "user-8", "候補", self.structures
        )
        self.assertIn("目前第 1 位", queued)
        reservation_id = self.connection.execute(
            "SELECT id FROM reservations ORDER BY id LIMIT 1"
        ).fetchone()["id"]
        result = cancel_reservation(
            self.connection, self.structures, reservation_id
        )
        self.assertIn("保留空位", result)
        candidate = self.connection.execute(
            "SELECT id, status FROM waitlist"
        ).fetchone()
        self.assertEqual(candidate["status"], "保留中")
        reply = process_message(
            self.connection, "user-8", "確認", self.structures
        )
        self.assertIn("候補已確認，訂位成功", reply)
        self.assertEqual(
            self.connection.execute(
                "SELECT status FROM waitlist WHERE id = ?", (candidate["id"],)
            ).fetchone()["status"],
            "已遞補",
        )
        self.assertEqual(
            self.connection.execute(
                "SELECT email FROM reservations WHERE user_id = 'user-8'"
            ).fetchone()["email"],
            "user8@example.test",
        )

    def test_waitlist_offer_timeout_advances_to_next_candidate(self):
        for number in range(1, 7):
            self.book(f"user-{number}")
        for number in (8, 9):
            self.book(f"user-{number}")
            process_message(
                self.connection, f"user-{number}", "候補", self.structures
            )
        second_waitlist_id = self.connection.execute(
            "SELECT id FROM waitlist WHERE user_id = 'user-9'"
        ).fetchone()["id"]
        second_position = process_message(
            self.connection,
            "user-9",
            f"查詢 {second_waitlist_id}",
            self.structures,
        )
        self.assertIn("第 2 位", second_position)
        reservation_id = self.connection.execute(
            "SELECT id FROM reservations ORDER BY id LIMIT 1"
        ).fetchone()["id"]
        cancel_reservation(self.connection, self.structures, reservation_id)
        first = self.connection.execute(
            "SELECT id, offer_expires_at FROM waitlist WHERE user_id = 'user-8'"
        ).fetchone()
        self.assertEqual(first["offer_expires_at"], "2026-12-01T10:10:00+08:00")
        self.structures = ReservationStructures()
        self.structures.rebuild(self.connection)
        set_simulated_time(
            self.connection,
            self.structures,
            "2026-12-01T10:11",
        )
        statuses = dict(
            self.connection.execute(
                "SELECT user_id, status FROM waitlist"
            ).fetchall()
        )
        self.assertEqual(statuses["user-8"], "已逾時")
        self.assertEqual(statuses["user-9"], "保留中")

    def test_reminder_is_queued_exactly_sixty_minutes_before_meal(self):
        self.book("user-a")
        reminder = self.connection.execute(
            "SELECT reservation_id, due_at FROM reminders"
        ).fetchone()
        self.assertEqual(reminder["due_at"], "2026-12-24T17:00:00+08:00")
        self.structures = ReservationStructures()
        self.structures.rebuild(self.connection)
        _, before = set_simulated_time(
            self.connection,
            self.structures,
            "2026-12-24T16:59",
        )
        self.assertEqual(before, [])
        _, due = set_simulated_time(
            self.connection,
            self.structures,
            "2026-12-24T17:00",
        )
        self.assertEqual(due, [reminder["reservation_id"]])
        self.assertEqual(
            self.connection.execute(
                "SELECT status FROM reminders"
            ).fetchone()["status"],
            "已排入通知",
        )

    def test_cancelled_reservation_reminder_is_voided(self):
        self.book("user-a")
        reservation_id = self.connection.execute(
            "SELECT id FROM reservations"
        ).fetchone()["id"]
        cancel_reservation(self.connection, self.structures, reservation_id)
        _, due = set_simulated_time(
            self.connection,
            self.structures,
            "2026-12-24T17:00",
        )
        self.assertEqual(due, [])
        self.assertEqual(
            self.connection.execute(
                "SELECT status FROM reminders WHERE reservation_id = ?",
                (reservation_id,),
            ).fetchone()["status"],
            "已作廢",
        )

    def test_clear_test_data_removes_only_selected_date_and_fake_phones(self):
        self.book("user-a", phone="0900000001")
        self.book("user-b", phone="0900000010")
        self.book(
            "user-c",
            reservation_date="2026-12-25",
            phone="0900000002",
        )
        removed = clear_fake_test_data(self.connection, self.TEST_DATE)
        self.assertEqual(removed, (1, 0))
        self.assertEqual(
            self.connection.execute("SELECT COUNT(*) FROM reservations").fetchone()[0],
            2,
        )

    def test_test_reset_keeps_notifications_for_other_dates(self):
        add_notification(
            self.connection,
            "user-a",
            "測試01（0900-000-001）",
            "2026-12-24 reminder",
            "2026-12-24",
        )
        add_notification(
            self.connection,
            "user-a",
            "測試01（0900-000-001）",
            "2026-12-25 reminder",
            "2026-12-25",
        )
        self.assertEqual(
            len(dashboard_for_date(self.connection, "2026-12-24")["notifications"]),
            1,
        )
        self.assertEqual(
            len(dashboard_for_date(self.connection, "2026-12-25")["notifications"]),
            1,
        )
        clear_fake_test_data(self.connection, "2026-12-24")
        rows = self.connection.execute(
            "SELECT reservation_date FROM notifications"
        ).fetchall()
        self.assertEqual([row["reservation_date"] for row in rows], ["2026-12-25"])

    def test_webhook_redelivery_does_not_duplicate_a_reservation(self):
        event = {
            "type": "message",
            "webhookEventId": "event-1",
            "replyToken": "reply-token",
            "source": {"type": "user", "userId": "user-a"},
            "message": {
                "type": "text",
                "text": (
                    "姓名：P01；電話：0900000001；日期：2026-12-24；"
                    "時間：18:00；人數：2；Email：p01@example.test"
                ),
            },
        }
        first = process_event(self.connection, event, self.structures)
        retry = process_event(self.connection, event, self.structures)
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
