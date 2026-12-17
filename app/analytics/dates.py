"""Время продажи на странице продавца и календарные границы отчёта."""
import re
from datetime import datetime, timedelta, timezone

from app.core.config import get_settings


_MONTHS = {name: index for index, name in enumerate(
    "января февраля марта апреля мая июня июля августа сентября октября ноября декабря".split(), 1
)}
_MONTHS.update({name[:3]: index for name, index in _MONTHS.items()})
_MONTHS.update({"сент": 9, "май": 5})
_LABEL = re.compile(
    r"(?:(сегодня|вчера)|(\d{1,2}) ([а-яё]+)\.?(?: (\d{4}))?),? "
    r"(\d{1,2}):(\d{2})(?::(\d{2}))?"
)


def shop_timezone() -> timezone:
    return timezone(timedelta(minutes=get_settings().funpay_utc_offset_minutes))


def order_time(raw: str | None, seen_at: datetime) -> datetime:
    """Prefer a machine-readable timestamp. Never infer a future sale or a payment time."""
    if seen_at.tzinfo is None:
        seen_at = seen_at.replace(tzinfo=timezone.utc)
    if not raw:
        return seen_at
    zone = shop_timezone()
    local = seen_at.astimezone(zone)
    value = " ".join(raw.split())
    try:
        if re.fullmatch(r"\d{10}(?:\d{3})?", value):
            seconds = int(value) / (1000 if len(value) == 13 else 1)
            parsed = datetime.fromtimestamp(seconds, timezone.utc)
        elif re.match(r"^\d{4}-\d{2}-\d{2}[T ]", value):
            parsed = datetime.fromisoformat(value)
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=zone)
        elif match := _LABEL.fullmatch(value.casefold()):
            relative, day, month, year, hour, minute, second = match.groups()
            if relative:
                date = local.date() - timedelta(days=int(relative == "вчера"))
            else:
                number = _MONTHS[month]
                if not year:
                    # An undated December row in January is from the prior year.
                    year = local.year - int((number, int(day)) > (local.month, local.day))
                date = datetime(int(year), number, int(day)).date()
            parsed = datetime(date.year, date.month, date.day, int(hour), int(minute),
                              int(second or 0), tzinfo=zone)
        else:
            return seen_at
        return min(parsed.astimezone(timezone.utc), seen_at)
    except (ValueError, KeyError, OverflowError, OSError):
        return seen_at
