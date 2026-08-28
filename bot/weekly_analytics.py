from __future__ import annotations

import asyncio
from collections import defaultdict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
import statistics
from zoneinfo import ZoneInfo

from .voice_session_store import VoiceSessionRecord, VoiceSessionStore


MemberNameResolver = Callable[[int], Awaitable[str]]
_MAX_ROWS = 10


@dataclass(frozen=True, slots=True)
class _Session:
    user_id: int
    person_key: str
    channel_name: str
    state: str
    started_at: datetime
    ended_at: datetime
    ended_reason: str | None


def completed_week_window(*, now: datetime, timezone: ZoneInfo, days: int) -> tuple[datetime, datetime]:
    """Return the last full calendar-day window in the configured timezone."""

    local_now = now.astimezone(timezone)
    end_at = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
    start_at = end_at - timedelta(days=days)
    return start_at.astimezone(UTC), end_at.astimezone(UTC)


async def write_weekly_analytics_report(
    *,
    store: VoiceSessionStore,
    guild_id: int,
    start_at: datetime,
    end_at: datetime,
    timezone: ZoneInfo,
    output_dir: str,
    retention_weeks: int,
    identity_aliases: dict[int, str],
    name_resolver: MemberNameResolver,
) -> Path:
    """Build and atomically store one detailed weekly Markdown report."""

    previous_start = start_at - (end_at - start_at)
    current_records, previous_records = await asyncio.gather(
        store.fetch_session_records(
            guild_id=guild_id,
            start_at=start_at,
            end_at=end_at,
        ),
        store.fetch_session_records(
            guild_id=guild_id,
            start_at=previous_start,
            end_at=start_at,
        ),
    )
    user_ids = sorted({record.user_id for record in [*current_records, *previous_records]})
    names = dict(
        zip(
            user_ids,
            await asyncio.gather(*(name_resolver(user_id) for user_id in user_ids)),
            strict=True,
        )
    )
    markdown = render_weekly_analytics_report(
        current_records=current_records,
        previous_records=previous_records,
        start_at=start_at,
        end_at=end_at,
        timezone=timezone,
        names=names,
        identity_aliases=identity_aliases,
    )

    directory = Path(output_dir)
    directory.mkdir(parents=True, exist_ok=True)
    report_date = (end_at.astimezone(timezone) - timedelta(days=1)).date().isoformat()
    destination = directory / f"weekly-{report_date}.md"
    temporary = destination.with_suffix(".md.tmp")
    temporary.write_text(markdown, encoding="utf-8")
    temporary.replace(destination)
    _prune_reports(directory, retention_weeks)
    return destination


def render_weekly_analytics_report(
    *,
    current_records: list[VoiceSessionRecord],
    previous_records: list[VoiceSessionRecord],
    start_at: datetime,
    end_at: datetime,
    timezone: ZoneInfo,
    names: dict[int, str],
    identity_aliases: dict[int, str],
) -> str:
    current = _with_people(current_records, identity_aliases)
    previous = _with_people(previous_records, identity_aliases)
    current_active = [record for record in current if record.state == "active"]
    previous_active = [record for record in previous if record.state == "active"]
    current_afk = [record for record in current if record.state == "afk"]

    labels = _person_labels(current, previous, names, identity_aliases)
    current_summary = _summary(current_active)
    previous_summary = _summary(previous_active)
    daily_seconds, daily_people, hour_seconds, weekday_seconds = _time_breakdown(
        current_active,
        timezone,
    )
    people = _person_totals(current, timezone)
    previous_people = _person_totals(previous, timezone)
    top_people = _top_people(people, labels)
    channels = _channel_totals(current_active)
    pair_seconds, bridge_counts = _co_presence(current_active)
    visits = _continuous_visits(current_active)
    peak = _peak_concurrency(current_active, timezone)
    transitions = _transitions(current_active)

    current_people = {record.person_key for record in current_active}
    previous_people_keys = {record.person_key for record in previous_active}
    retained = current_people & previous_people_keys
    new_or_returned = current_people - previous_people_keys
    quiet = previous_people_keys - current_people
    new_or_returned_rows = _top_people(
        {key: people[key] for key in new_or_returned if key in people},
        labels,
        limit=5,
    )

    period_start = start_at.astimezone(timezone).date().isoformat()
    period_end = (end_at.astimezone(timezone) - timedelta(days=1)).date().isoformat()
    evening_seconds = sum(hour_seconds[hour] for hour in (0, 19, 20, 21, 22, 23))
    weekend_seconds = sum(weekday_seconds[weekday] for weekday in (4, 5, 6))
    total_active_seconds = current_summary["seconds"]
    peak_hour = max(range(24), key=lambda hour: hour_seconds[hour]) if total_active_seconds else 0
    peak_weekday = max(range(7), key=lambda weekday: weekday_seconds[weekday]) if total_active_seconds else 0

    lines = [
        "# Еженедельный Аналитический Отчёт По Голосу",
        "",
        f"Период: **{period_start} - {period_end}** ({timezone.key}).",
        "Источник: локальный журнал голосовых сессий бота. AFK вынесен отдельно и не входит в активное время.",
        "",
        "## Итог Недели",
        "",
        f"- Обычный голос: **{_duration(total_active_seconds)}** у **{current_summary['people']}** человек, {current_summary['sessions']} сессий.",
        f"- AFK: **{_duration(sum(_seconds(record) for record in current_afk))}**.",
        f"- Относительно прошлой недели: время {_delta_text(total_active_seconds, previous_summary['seconds'])}, людей {current_summary['people'] - previous_summary['people']:+d}, сессий {current_summary['sessions'] - previous_summary['sessions']:+d}.",
        f"- Удержание: **{len(retained)}** людей были активны обе недели; **{len(new_or_returned)}** появились или вернулись; **{len(quiet)}** из прошлой недели в эту не заходили.",
        "",
        "## Главные Участники",
        "",
        "| Участник | Active | AFK | Дней | Сессий |",
        "| --- | ---: | ---: | ---: | ---: |",
    ]
    lines.extend(
        _table_row(
            row["name"],
            _duration(row["active_seconds"]),
            _duration(row["afk_seconds"]),
            str(row["days"]),
            str(row["sessions"]),
        )
        for row in top_people
    )
    if not top_people:
        lines.append(_table_row("Нет данных", "-", "-", "-", "-"))

    lines.extend(
        [
            "",
            "## Динамика И Ритм",
            "",
            f"- Прайм-тайм: **{_percentage(evening_seconds, total_active_seconds)}** времени пришлось на 19:00-00:59. Пиковый час: **{peak_hour:02d}:00-{peak_hour:02d}:59**.",
            f"- Пятница-воскресенье: **{_percentage(weekend_seconds, total_active_seconds)}** активности. Самый сильный день недели: **{_weekday_name(peak_weekday)}**.",
            f"- Пик одновременного онлайна: **{peak['people']}** человек{_peak_suffix(peak)}.",
            "",
            "| День | Active | Людей |",
            "| --- | ---: | ---: |",
        ]
    )
    for offset in range((end_at.astimezone(timezone).date() - start_at.astimezone(timezone).date()).days):
        day = start_at.astimezone(timezone).date() + timedelta(days=offset)
        key = day.isoformat()
        lines.append(
            _table_row(key, _duration(daily_seconds[key]), str(len(daily_people[key])))
        )

    lines.extend(
        [
            "",
            "## Каналы",
            "",
            "| Канал | Active | Людей | Часов на человека |",
            "| --- | ---: | ---: | ---: |",
        ]
    )
    for channel, item in channels[:_MAX_ROWS]:
        hours_per_person = item["seconds"] / 3600 / max(1, len(item["people"]))
        lines.append(
            _table_row(
                channel,
                _duration(item["seconds"]),
                str(len(item["people"])),
                f"{hours_per_person:.1f}",
            )
        )
    if not channels:
        lines.append(_table_row("Нет данных", "-", "-", "-"))

    lines.extend(
        [
            "",
            "## Социальные Связи",
            "",
            "Связь считается устойчивой, если люди провели вместе в одном активном канале не меньше часа.",
            "",
            "| Участник | Устойчивых связей |",
            "| --- | ---: |",
        ]
    )
    for person, count in sorted(bridge_counts.items(), key=lambda item: item[1], reverse=True)[:_MAX_ROWS]:
        lines.append(_table_row(labels[person], str(count)))
    if not bridge_counts:
        lines.append(_table_row("Недостаточно совместных сессий", "-"))

    lines.extend(["", "| Пара | Вместе в голосе |", "| --- | ---: |"])
    for (left, right), seconds in sorted(pair_seconds.items(), key=lambda item: item[1], reverse=True)[:_MAX_ROWS]:
        lines.append(_table_row(f"{labels[left]} - {labels[right]}", _duration(seconds)))
    if not pair_seconds:
        lines.append(_table_row("Недостаточно совместных сессий", "-"))

    lines.extend(
        [
            "",
            "## Сессии И Переходы",
            "",
            f"После склейки переходов между каналами с паузой до пяти минут: **{len(visits)}** непрерывных визитов; медиана **{_duration(statistics.median(visits)) if visits else '-'}**, среднее **{_duration(statistics.mean(visits)) if visits else '-'}**.",
            "",
            "| Длительность визита | Количество |",
            "| --- | ---: |",
        ]
    )
    for label, count in _duration_distribution(visits).items():
        lines.append(_table_row(label, str(count)))

    lines.extend(["", "| Откуда | Куда | Переходов |", "| --- | --- | ---: |"])
    for source, destination, count in transitions[:_MAX_ROWS]:
        lines.append(_table_row(source, destination, str(count)))
    if not transitions:
        lines.append(_table_row("Нет явных переходов", "-", "-"))

    if new_or_returned_rows:
        lines.extend(
            [
                "",
                "## Появились Или Вернулись",
                "",
                "Эти люди были активны на этой неделе, но не появлялись в голосе на предыдущей.",
                "",
                "| Участник | Active | Дней |",
                "| --- | ---: | ---: |",
            ]
        )
        lines.extend(
            _table_row(row["name"], _duration(row["active_seconds"]), str(row["days"]))
            for row in new_or_returned_rows
        )

    lines.extend(
        [
            "",
            "## Методика",
            "",
            "Отчёт построен по локальной SQLite-истории бота. Канал AFK не считается активностью. Два Discord-аккаунта можно объединять через `ANALYTICS_IDENTITY_ALIASES`; это отражается во всех сводках и связях.",
            "",
        ]
    )
    return "\n".join(lines)


def _with_people(
    records: list[VoiceSessionRecord],
    aliases: dict[int, str],
) -> list[_Session]:
    result: list[_Session] = []
    for record in records:
        alias = aliases.get(record.user_id)
        person_key = f"alias:{alias}" if alias else f"user:{record.user_id}"
        result.append(
            _Session(
                user_id=record.user_id,
                person_key=person_key,
                channel_name=record.channel_name,
                state=record.state,
                started_at=record.started_at,
                ended_at=record.ended_at,
                ended_reason=record.ended_reason,
            )
        )
    return result


def _person_labels(
    current: list[_Session],
    previous: list[_Session],
    names: dict[int, str],
    aliases: dict[int, str],
) -> dict[str, str]:
    labels: dict[str, str] = {}
    for record in [*current, *previous]:
        alias = aliases.get(record.user_id)
        if alias:
            labels[record.person_key] = alias
        else:
            labels[record.person_key] = names.get(record.user_id, f"User {record.user_id}")
    return labels


def _summary(records: list[_Session]) -> dict[str, float | int]:
    return {
        "seconds": sum(_seconds(record) for record in records),
        "people": len({record.person_key for record in records}),
        "sessions": len(records),
    }


def _person_totals(records: list[_Session], timezone: ZoneInfo) -> dict[str, dict[str, object]]:
    totals: dict[str, dict[str, object]] = {}
    for record in records:
        item = totals.setdefault(
            record.person_key,
            {"active_seconds": 0.0, "afk_seconds": 0.0, "sessions": 0, "days": set()},
        )
        item[f"{record.state}_seconds"] = float(item[f"{record.state}_seconds"]) + _seconds(record)
        item["sessions"] = int(item["sessions"]) + 1
        if record.state == "active":
            item["days"].update(_covered_days(record, timezone))
    return totals


def _top_people(
    totals: dict[str, dict[str, object]],
    labels: dict[str, str],
    *,
    limit: int = _MAX_ROWS,
) -> list[dict[str, object]]:
    rows = [
        {
            "name": labels[key],
            "active_seconds": float(value["active_seconds"]),
            "afk_seconds": float(value["afk_seconds"]),
            "sessions": int(value["sessions"]),
            "days": len(value["days"]),
        }
        for key, value in totals.items()
        if float(value["active_seconds"]) > 0
    ]
    return sorted(rows, key=lambda item: float(item["active_seconds"]), reverse=True)[:limit]


def _time_breakdown(
    records: list[_Session],
    timezone: ZoneInfo,
) -> tuple[dict[str, float], dict[str, set[str]], dict[int, float], dict[int, float]]:
    daily_seconds: dict[str, float] = defaultdict(float)
    daily_people: dict[str, set[str]] = defaultdict(set)
    hour_seconds: dict[int, float] = defaultdict(float)
    weekday_seconds: dict[int, float] = defaultdict(float)
    for record in records:
        cursor = record.started_at.astimezone(timezone)
        end_at = record.ended_at.astimezone(timezone)
        while cursor < end_at:
            boundary = cursor.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
            segment_end = min(boundary, end_at)
            seconds = (segment_end - cursor).total_seconds()
            day = cursor.date().isoformat()
            daily_seconds[day] += seconds
            daily_people[day].add(record.person_key)
            hour_seconds[cursor.hour] += seconds
            weekday_seconds[cursor.weekday()] += seconds
            cursor = segment_end
    return daily_seconds, daily_people, hour_seconds, weekday_seconds


def _channel_totals(records: list[_Session]) -> list[tuple[str, dict[str, object]]]:
    totals: dict[str, dict[str, object]] = {}
    for record in records:
        item = totals.setdefault(record.channel_name, {"seconds": 0.0, "people": set()})
        item["seconds"] = float(item["seconds"]) + _seconds(record)
        item["people"].add(record.person_key)
    return sorted(totals.items(), key=lambda item: float(item[1]["seconds"]), reverse=True)


def _co_presence(records: list[_Session]) -> tuple[dict[tuple[str, str], float], dict[str, int]]:
    by_channel: dict[str, list[_Session]] = defaultdict(list)
    for record in records:
        by_channel[record.channel_name].append(record)
    pairs: dict[tuple[str, str], float] = defaultdict(float)
    for channel_records in by_channel.values():
        channel_records.sort(key=lambda record: record.started_at)
        for index, first in enumerate(channel_records):
            for second in channel_records[index + 1 :]:
                if second.started_at >= first.ended_at:
                    break
                if first.person_key == second.person_key:
                    continue
                overlap = min(first.ended_at, second.ended_at) - max(first.started_at, second.started_at)
                if overlap.total_seconds() > 0:
                    pairs[tuple(sorted((first.person_key, second.person_key)))] += overlap.total_seconds()
    bridges: dict[str, int] = defaultdict(int)
    for (left, right), seconds in pairs.items():
        if seconds >= 3600:
            bridges[left] += 1
            bridges[right] += 1
    return pairs, bridges


def _continuous_visits(records: list[_Session]) -> list[float]:
    by_person: dict[str, list[_Session]] = defaultdict(list)
    for record in records:
        by_person[record.person_key].append(record)
    visits: list[float] = []
    for person_records in by_person.values():
        person_records.sort(key=lambda record: record.started_at)
        start_at = person_records[0].started_at
        end_at = person_records[0].ended_at
        for record in person_records[1:]:
            if record.started_at <= end_at + timedelta(minutes=5):
                end_at = max(end_at, record.ended_at)
            else:
                visits.append((end_at - start_at).total_seconds())
                start_at, end_at = record.started_at, record.ended_at
        visits.append((end_at - start_at).total_seconds())
    return visits


def _peak_concurrency(records: list[_Session], timezone: ZoneInfo) -> dict[str, object]:
    events: dict[datetime, list[tuple[int, str]]] = defaultdict(list)
    for record in records:
        events[record.started_at].append((1, record.person_key))
        events[record.ended_at].append((-1, record.person_key))
    counts: dict[str, int] = defaultdict(int)
    present: set[str] = set()
    peak = 0
    peak_at: datetime | None = None
    for timestamp in sorted(events):
        for delta, person in sorted(events[timestamp]):
            counts[person] += delta
            if counts[person] > 0:
                present.add(person)
            else:
                present.discard(person)
        if len(present) > peak:
            peak = len(present)
            peak_at = timestamp
    return {
        "people": peak,
        "at": peak_at.astimezone(timezone) if peak_at else None,
    }


def _transitions(records: list[_Session]) -> list[tuple[str, str, int]]:
    by_user: dict[int, list[_Session]] = defaultdict(list)
    for record in records:
        by_user[record.user_id].append(record)
    totals: dict[tuple[str, str], int] = defaultdict(int)
    for user_records in by_user.values():
        user_records.sort(key=lambda record: record.started_at)
        for previous, current in zip(user_records, user_records[1:]):
            if previous.ended_reason != "moved":
                continue
            if current.started_at - previous.ended_at > timedelta(minutes=10):
                continue
            if previous.channel_name != current.channel_name:
                totals[(previous.channel_name, current.channel_name)] += 1
    return [
        (source, destination, count)
        for (source, destination), count in sorted(totals.items(), key=lambda item: item[1], reverse=True)
    ]


def _duration_distribution(visits: list[float]) -> dict[str, int]:
    bins = (
        ("Меньше 5 минут", 0, 5 * 60),
        ("5-15 минут", 5 * 60, 15 * 60),
        ("15-30 минут", 15 * 60, 30 * 60),
        ("30-60 минут", 30 * 60, 60 * 60),
        ("1-2 часа", 60 * 60, 2 * 3600),
        ("2-4 часа", 2 * 3600, 4 * 3600),
        ("4-8 часов", 4 * 3600, 8 * 3600),
        ("Больше 8 часов", 8 * 3600, float("inf")),
    )
    return {
        label: sum(lower <= duration < upper for duration in visits)
        for label, lower, upper in bins
    }


def _covered_days(record: _Session, timezone: ZoneInfo) -> set[str]:
    cursor = record.started_at.astimezone(timezone)
    end_at = record.ended_at.astimezone(timezone)
    result: set[str] = set()
    while cursor < end_at:
        result.add(cursor.date().isoformat())
        next_day = (cursor + timedelta(days=1)).replace(
            hour=0,
            minute=0,
            second=0,
            microsecond=0,
        )
        cursor = min(next_day, end_at)
    return result


def _seconds(record: _Session) -> float:
    return (record.ended_at - record.started_at).total_seconds()


def _duration(seconds: float) -> str:
    total_minutes = max(0, round(seconds / 60))
    hours, minutes = divmod(total_minutes, 60)
    return f"{hours} ч {minutes:02d} мин"


def _percentage(value: float, total: float) -> str:
    if total <= 0:
        return "0%"
    return f"{value / total * 100:.1f}%"


def _delta_text(current: float, previous: float) -> str:
    if previous <= 0:
        return "без базы для сравнения"
    return f"{(current - previous) / previous * 100:+.1f}%"


def _peak_suffix(peak: dict[str, object]) -> str:
    value = peak["at"]
    if not isinstance(value, datetime):
        return ""
    return f" в {value.strftime('%Y-%m-%d %H:%M')}"


def _weekday_name(weekday: int) -> str:
    return ("понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье")[weekday]


def _table_row(*values: str) -> str:
    clean = [value.replace("|", "\\|").replace("\n", " ").strip() for value in values]
    return f"| {' | '.join(clean)} |"


def _prune_reports(directory: Path, retention_weeks: int) -> None:
    if retention_weeks == 0:
        return
    reports = sorted(directory.glob("weekly-*.md"), key=lambda path: path.name, reverse=True)
    for path in reports[retention_weeks:]:
        path.unlink(missing_ok=True)
