from __future__ import annotations

from datetime import UTC, datetime, timedelta
import unittest
from zoneinfo import ZoneInfo

from bot.voice_session_store import VoiceSessionRecord
from bot.weekly_analytics import completed_week_window, render_weekly_analytics_report


class WeeklyAnalyticsTests(unittest.TestCase):
    def test_completed_week_window_ends_at_local_midnight(self) -> None:
        timezone = ZoneInfo("Europe/Moscow")
        now = datetime(2026, 8, 30, 12, 15, tzinfo=timezone)

        start_at, end_at = completed_week_window(now=now, timezone=timezone, days=7)

        self.assertEqual(start_at.astimezone(timezone), datetime(2026, 8, 23, tzinfo=timezone))
        self.assertEqual(end_at.astimezone(timezone), datetime(2026, 8, 30, tzinfo=timezone))

    def test_report_groups_identity_aliases_and_includes_core_sections(self) -> None:
        start_at = datetime(2026, 8, 23, tzinfo=UTC)
        end_at = start_at + timedelta(days=7)
        current = [
            VoiceSessionRecord(
                user_id=1,
                channel_name="Lobby",
                state="active",
                started_at=start_at + timedelta(hours=19),
                ended_at=start_at + timedelta(hours=21),
                ended_reason="left",
            ),
            VoiceSessionRecord(
                user_id=2,
                channel_name="Lobby",
                state="active",
                started_at=start_at + timedelta(hours=20),
                ended_at=start_at + timedelta(hours=22),
                ended_reason="moved",
            ),
            VoiceSessionRecord(
                user_id=3,
                channel_name="Raid",
                state="active",
                started_at=start_at + timedelta(hours=22),
                ended_at=start_at + timedelta(hours=23),
                ended_reason="left",
            ),
            VoiceSessionRecord(
                user_id=1,
                channel_name="AFK",
                state="afk",
                started_at=start_at + timedelta(hours=23),
                ended_at=start_at + timedelta(hours=24),
                ended_reason="left",
            ),
        ]
        previous = [
            VoiceSessionRecord(
                user_id=1,
                channel_name="Lobby",
                state="active",
                started_at=start_at - timedelta(days=1),
                ended_at=start_at - timedelta(hours=22),
                ended_reason="left",
            )
        ]

        report = render_weekly_analytics_report(
            current_records=current,
            previous_records=previous,
            start_at=start_at,
            end_at=end_at,
            timezone=ZoneInfo("Europe/Moscow"),
            names={1: "Alex", 2: "Vitalyan A", 3: "Vitalyan B"},
            identity_aliases={2: "Виталян", 3: "Виталян"},
        )

        self.assertIn("# Еженедельный Аналитический Отчёт По Голосу", report)
        self.assertIn("## Каналы", report)
        self.assertIn("## Социальные Связи", report)
        self.assertIn("Виталян", report)
        self.assertNotIn("Vitalyan A", report)
        self.assertIn("AFK: **1 ч 00 мин**", report)


if __name__ == "__main__":
    unittest.main()
