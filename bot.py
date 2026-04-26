import html
import os
import threading
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone

import telebot
from telebot import types
from dotenv import load_dotenv

from weather_app import (
    analyze_air_pollution,
    get_air_pollution,
    get_current_weather,
    get_extended_weather,
    get_forecast_data,
    get_hourly_weather,
    get_city_coordinates,
)
from storage import iter_user_ids, load_user, save_user


load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN")
if not BOT_TOKEN:
    raise Exception("Не найден токен бота в .env")

bot = telebot.TeleBot(BOT_TOKEN, parse_mode="HTML")


state_lock = threading.RLock()
user_states: dict[int, dict] = defaultdict(dict)
TG_TEXT_LIMIT = 4096
TG_CALLBACK_LIMIT = 180
notification_last_signatures: dict[int, tuple] = {}
notification_last_sent: dict[int, float] = {}


MAIN_TEXT = (
    "Погодный бот готов.\n\n"
    "Выбирай действие в меню ниже: текущая погода, прогноз на 5 дней, "
    "геолокация, уведомления, сравнение городов или расширенные данные."
)


def _escape(value) -> str:
    return html.escape("" if value is None else str(value))


def _safe_get(dct, *keys, default=None):
    cur = dct
    for key in keys:
        if isinstance(cur, dict):
            cur = cur.get(key)
        elif isinstance(cur, list) and isinstance(key, int) and 0 <= key < len(cur):
            cur = cur[key]
        else:
            return default
        if cur is None:
            return default
    return cur


def _trim_text(text: str, limit: int = TG_TEXT_LIMIT) -> str:
    if len(text) <= limit:
        return text
    suffix = "\n\n…"
    return text[: max(0, limit - len(suffix))] + suffix


def _send_text(chat_id: int, text: str, **kwargs):
    return bot.send_message(chat_id, _trim_text(text), **kwargs)


def _edit_text(text: str, **kwargs):
    return bot.edit_message_text(_trim_text(text), **kwargs)


def _answer_callback(call_id: str, text: str = ""):
    safe_text = _trim_text(text, TG_CALLBACK_LIMIT) if text else None
    return bot.answer_callback_query(call_id, safe_text)


def _log_exception(prefix: str, exc: Exception) -> None:
    print(f"{prefix}: {exc}")


def _get_state(user_id: int) -> dict:
    with state_lock:
        return user_states.setdefault(user_id, {})


def _set_state(user_id: int, mode: str | None = None, **kwargs) -> dict:
    with state_lock:
        state = user_states.setdefault(user_id, {})
        if mode is None:
            state.clear()
        else:
            state["mode"] = mode
        state.update(kwargs)
        return state


def _clear_state(user_id: int) -> None:
    with state_lock:
        user_states.pop(user_id, None)


def _get_user_record(user_id: int) -> dict:
    return load_user(user_id)


def _get_saved_place(user_id: int) -> dict | None:
    record = _get_user_record(user_id)
    if not record.get("city") and record.get("lat") is None and record.get("lon") is None:
        return None
    return {
        "city": record.get("city"),
        "latitude": record.get("lat"),
        "longitude": record.get("lon"),
        "label": record.get("city"),
    }


def _set_notification(user_id: int, enabled: bool, interval_h: int | None = None) -> None:
    record = _get_user_record(user_id)
    notifications = record.setdefault("notifications", {})
    notifications["enabled"] = enabled
    if interval_h is not None:
        notifications["interval_h"] = max(1, int(interval_h))
    notifications.setdefault("interval_h", 2)
    save_user(user_id, record)
    if not enabled:
        notification_last_sent.pop(user_id, None)
        notification_last_signatures.pop(user_id, None)


def _get_notification(user_id: int) -> dict:
    record = _get_user_record(user_id)
    notifications = record.get("notifications")
    if not isinstance(notifications, dict):
        notifications = {"enabled": False, "interval_h": 2}
    return {
        "enabled": bool(notifications.get("enabled", False)),
        "interval_h": max(1, int(notifications.get("interval_h", 2) or 2)),
    }


def _main_menu_markup() -> types.InlineKeyboardMarkup:
    markup = types.InlineKeyboardMarkup(row_width=2)
    markup.add(
        types.InlineKeyboardButton("Погода по городу", callback_data="menu:current"),
        types.InlineKeyboardButton("Прогноз 5 дней", callback_data="menu:forecast"),
        types.InlineKeyboardButton("По геолокации", callback_data="menu:geo"),
        types.InlineKeyboardButton("Уведомления", callback_data="menu:notify"),
        types.InlineKeyboardButton("Сравнить города", callback_data="menu:compare"),
        types.InlineKeyboardButton("Расширенные данные", callback_data="menu:extended"),
    )
    return markup


def _back_to_menu_markup() -> types.InlineKeyboardMarkup:
    markup = types.InlineKeyboardMarkup()
    markup.add(types.InlineKeyboardButton("В меню", callback_data="menu:root"))
    return markup


def _notification_menu_markup(settings: dict) -> types.InlineKeyboardMarkup:
    enabled = bool(settings.get("enabled", False))
    interval_h = max(1, int(settings.get("interval_h", 2) or 2))

    markup = types.InlineKeyboardMarkup(row_width=2)
    markup.add(
        types.InlineKeyboardButton("Вкл" if not enabled else "Включено", callback_data="notify:on"),
        types.InlineKeyboardButton("Выкл" if enabled else "Выключено", callback_data="notify:off"),
    )
    markup.add(
        types.InlineKeyboardButton("1 ч", callback_data="notify:interval:1"),
        types.InlineKeyboardButton("2 ч", callback_data="notify:interval:2"),
        types.InlineKeyboardButton("4 ч", callback_data="notify:interval:4"),
        types.InlineKeyboardButton("6 ч", callback_data="notify:interval:6"),
    )
    markup.add(
        types.InlineKeyboardButton("12 ч", callback_data="notify:interval:12"),
        types.InlineKeyboardButton("24 ч", callback_data="notify:interval:24"),
    )
    markup.add(types.InlineKeyboardButton("В меню", callback_data="menu:root"))
    return markup


def _notification_menu_text(settings: dict, place: dict | None) -> str:
    enabled = "включены" if settings.get("enabled") else "выключены"
    interval_h = max(1, int(settings.get("interval_h", 2) or 2))
    location_text = _place_label(place) if place else "не выбрана"
    return (
        "Погодные уведомления.\n\n"
        f"Статус: <b>{enabled}</b>\n"
        f"Интервал: <b>{interval_h} ч</b>\n"
        f"Локация: <b>{location_text}</b>\n\n"
        "Бот будет проверять погоду по заданному интервалу и писать, если что-то заметно изменилось."
    )


def _forecast_nav_markup(days: list[dict], current_day_index: int, place_label: str) -> types.InlineKeyboardMarkup:
    markup = types.InlineKeyboardMarkup(row_width=1)
    for item in days:
        title = item["title"]
        if item["index"] == current_day_index:
            title = f"• {title}"
        markup.add(types.InlineKeyboardButton(title, callback_data=f"forecast:day:{item['index']}"))
    markup.add(
        types.InlineKeyboardButton("Обновить", callback_data="forecast:refresh"),
        types.InlineKeyboardButton("Назад", callback_data="forecast:back"),
    )
    return markup


def _geo_keyboard() -> types.ReplyKeyboardMarkup:
    markup = types.ReplyKeyboardMarkup(resize_keyboard=True, one_time_keyboard=True)
    markup.add(types.KeyboardButton("Отправить местоположение", request_location=True))
    markup.add(types.KeyboardButton("Отмена"))
    return markup


def _format_dt(ts: int, offset_seconds: int) -> str:
    local_dt = datetime.fromtimestamp(ts, tz=timezone.utc) + timedelta(seconds=offset_seconds)
    return local_dt.strftime("%d.%m %H:%M")


def _format_date(ts: int, offset_seconds: int) -> str:
    local_dt = datetime.fromtimestamp(ts, tz=timezone.utc) + timedelta(seconds=offset_seconds)
    return local_dt.strftime("%d.%m.%Y")


def _format_time(ts: int, offset_seconds: int) -> str:
    local_dt = datetime.fromtimestamp(ts, tz=timezone.utc) + timedelta(seconds=offset_seconds)
    return local_dt.strftime("%H:%M")


def _wind_direction(deg: float | None) -> str:
    if deg is None:
        return "неизвестно"
    sectors = ["с", "с-в", "в", "ю-в", "ю", "ю-з", "з", "с-з"]
    idx = int((deg % 360) / 45 + 0.5) % 8
    return sectors[idx]


def _place_label(place: dict | None) -> str:
    if not place:
        return "неизвестная точка"
    if place.get("city"):
        return _escape(place["city"])
    lat = place.get("latitude")
    lon = place.get("longitude")
    if lat is not None and lon is not None:
        return f"{lat:.4f}, {lon:.4f}"
    return _escape(place.get("label", "неизвестная точка"))


def _weather_description(data: dict) -> str:
    weather = _safe_get(data, "weather", default=[])
    if weather:
        return _escape(weather[0].get("description", "без описания"))
    return "без описания"


def _current_summary(data: dict, place: dict | None = None) -> str:
    display_city = place.get("city") if place and place.get("city") else data.get("name")
    city = _escape(display_city or "Неизвестный город")
    country = _escape(_safe_get(data, "sys", "country", default=""))
    temp = _safe_get(data, "main", "temp", default=0.0)
    feels_like = _safe_get(data, "main", "feels_like", default=0.0)
    humidity = _safe_get(data, "main", "humidity", default="?")
    pressure = _safe_get(data, "main", "pressure", default="?")
    wind_speed = _safe_get(data, "wind", "speed", default=0.0)
    wind_gust = _safe_get(data, "wind", "gust", default=None)
    wind_deg = _safe_get(data, "wind", "deg", default=None)
    clouds = _safe_get(data, "clouds", "all", default="?")
    visibility = _safe_get(data, "visibility", default="?")
    timezone_offset = int(_safe_get(data, "timezone", default=0) or 0)
    sunrise = _safe_get(data, "sys", "sunrise", default=None)
    sunset = _safe_get(data, "sys", "sunset", default=None)

    lines = [
        f"<b>{city}{' (' + country + ')' if country else ''}</b>",
        f"Температура: <b>{temp:.1f}°C</b>",
        f"Ощущается как: <b>{feels_like:.1f}°C</b>",
        f"Описание: <b>{_weather_description(data)}</b>",
        f"Влажность: <b>{humidity}%</b>",
        f"Давление: <b>{pressure} hPa</b>",
        f"Ветер: <b>{wind_speed} м/с</b> ({_wind_direction(wind_deg)})",
    ]
    if wind_gust is not None:
        lines.append(f"Порывы: <b>{wind_gust} м/с</b>")
    lines.extend(
        [
            f"Облачность: <b>{clouds}%</b>",
            f"Видимость: <b>{visibility} м</b>",
        ]
    )
    if sunrise is not None and sunset is not None:
        lines.append(f"Восход: <b>{_format_time(sunrise, timezone_offset)}</b>")
        lines.append(f"Закат: <b>{_format_time(sunset, timezone_offset)}</b>")
    return "\n".join(lines)


def _compare_table(city_a: str, data_a: dict, city_b: str, data_b: dict) -> str:
    temp_a = _safe_get(data_a, "main", "temp", default=0.0)
    temp_b = _safe_get(data_b, "main", "temp", default=0.0)
    feels_a = _safe_get(data_a, "main", "feels_like", default=0.0)
    feels_b = _safe_get(data_b, "main", "feels_like", default=0.0)
    wind_a = _safe_get(data_a, "wind", "speed", default=0.0)
    wind_b = _safe_get(data_b, "wind", "speed", default=0.0)

    rows = [
        ("Показатель", city_a, city_b),
        ("Температура", f"{temp_a:.1f}°C", f"{temp_b:.1f}°C"),
        ("Ощущается", f"{feels_a:.1f}°C", f"{feels_b:.1f}°C"),
        ("Ветер", f"{wind_a:.1f} м/с", f"{wind_b:.1f} м/с"),
    ]

    col1 = max(len(row[0]) for row in rows)
    col2 = max(len(row[1]) for row in rows)
    col3 = max(len(row[2]) for row in rows)

    table_lines = [
        f"{row[0]:<{col1}} | {row[1]:<{col2}} | {row[2]:<{col3}}"
        for row in rows
    ]
    return "<pre>" + "\n".join(table_lines) + "</pre>"


def _group_forecast_by_day(forecast_data: dict, offset_seconds: int) -> list[dict]:
    entries = forecast_data.get("list", [])
    grouped: dict[str, list[dict]] = {}

    for entry in entries:
        local_dt = datetime.fromtimestamp(entry["dt"], tz=timezone.utc) + timedelta(seconds=offset_seconds)
        key = local_dt.strftime("%Y-%m-%d")
        grouped.setdefault(key, []).append(entry)

    days = []
    for index, (date_key, day_entries) in enumerate(sorted(grouped.items())[:5]):
        temps = [_safe_get(item, "main", "temp", default=0.0) for item in day_entries]
        descriptions = [item["weather"][0]["description"] for item in day_entries if item.get("weather")]
        pop_max = max((_safe_get(item, "pop", default=0.0) for item in day_entries), default=0.0)
        representative = day_entries[len(day_entries) // 2]
        day_name = datetime.strptime(date_key, "%Y-%m-%d").strftime("%A")
        day_name_ru = {
            "Monday": "Пн",
            "Tuesday": "Вт",
            "Wednesday": "Ср",
            "Thursday": "Чт",
            "Friday": "Пт",
            "Saturday": "Сб",
            "Sunday": "Вс",
        }.get(day_name, day_name)
        days.append(
            {
                "index": index,
                "date_key": date_key,
                "title": f"{day_name_ru} {date_key[8:10]}.{date_key[5:7]}",
                "entries": day_entries,
                "temp_min": min(temps) if temps else None,
                "temp_max": max(temps) if temps else None,
                "description": descriptions[0] if descriptions else "без описания",
                "pop_max": pop_max,
                "representative": representative,
            }
        )
    return days


def _format_forecast_list(place: dict, forecast_data: dict) -> tuple[str, list[dict]]:
    offset_seconds = int(_safe_get(forecast_data, "city", "timezone", default=0) or 0)
    days = _group_forecast_by_day(forecast_data, offset_seconds)

    lines = [
        f"<b>Прогноз на 5 дней</b>",
        f"Локация: <b>{_place_label(place)}</b>",
        "",
    ]

    for item in days:
        pop = item["pop_max"] * 100 if item["pop_max"] <= 1 else item["pop_max"]
        lines.append(
            f"{item['title']}: {item['temp_min']:.1f}..{item['temp_max']:.1f}°C, "
            f"{_escape(item['description'])}, дождь до {pop:.0f}%"
        )
    lines.append("")
    lines.append("Нажми на день, чтобы открыть подробности.")
    return "\n".join(lines), days


def _format_forecast_day(place: dict, forecast_data: dict, day: dict) -> str:
    offset_seconds = int(_safe_get(forecast_data, "city", "timezone", default=0) or 0)
    lines = [
        f"<b>{day['title']}</b>",
        f"Локация: <b>{_place_label(place)}</b>",
        f"Минимум: <b>{day['temp_min']:.1f}°C</b>",
        f"Максимум: <b>{day['temp_max']:.1f}°C</b>",
        f"Описание: <b>{_escape(day['description'])}</b>",
        f"Вероятность осадков: <b>{day['pop_max'] * 100 if day['pop_max'] <= 1 else day['pop_max']:.0f}%</b>",
        "",
        "<b>Подробно по слотам:</b>",
    ]
    for entry in day["entries"]:
        dt_text = _format_dt(entry["dt"], offset_seconds)
        temp = _safe_get(entry, "main", "temp", default=0.0)
        humidity = _safe_get(entry, "main", "humidity", default="?")
        pressure = _safe_get(entry, "main", "pressure", default="?")
        wind_speed = _safe_get(entry, "wind", "speed", default="?")
        desc = entry["weather"][0]["description"] if entry.get("weather") else "без описания"
        lines.append(
            f"{dt_text}: {temp:.1f}°C, {_escape(desc)}, влажность {humidity}%, "
            f"давление {pressure} hPa, ветер {wind_speed} м/с"
        )
    return "\n".join(lines)


def _weather_point_from_message(message: types.Message) -> tuple[float | None, float | None, str | None]:
    if message.location:
        return message.location.latitude, message.location.longitude, "геолокация"

    text = (message.text or "").strip()
    if not text:
        return None, None, None
    coord_parts = text.replace(",", " ").split()
    if len(coord_parts) >= 2:
        try:
            latitude = float(coord_parts[0])
            longitude = float(coord_parts[1])
            return latitude, longitude, "координаты"
        except ValueError:
            pass
    return None, None, text


def _fetch_current_for_city(city: str) -> tuple[dict | None, dict | None]:
    coords = get_city_coordinates(city)
    if not coords or coords[0] is None or coords[1] is None:
        return None, None
    latitude, longitude = coords
    data = get_current_weather(latitude=latitude, longitude=longitude)
    return data, {"city": city, "latitude": latitude, "longitude": longitude, "label": city}


def _fetch_current_for_point(latitude: float, longitude: float, label: str | None = None) -> dict | None:
    data = get_current_weather(latitude=latitude, longitude=longitude)
    if data is not None:
        place_name = data.get("name") or label or f"{latitude:.4f}, {longitude:.4f}"
        return data
    return None


def _update_saved_place(user_id: int, city: str | None, latitude: float, longitude: float, label: str | None = None) -> dict:
    place = {"city": city, "latitude": latitude, "longitude": longitude, "label": label or city}
    record = _get_user_record(user_id)
    changed = (
        record.get("city") != city
        or record.get("lat") != latitude
        or record.get("lon") != longitude
    )
    record.update({"city": city, "lat": latitude, "lon": longitude})
    save_user(user_id, record)
    if changed:
        notification_last_sent.pop(user_id, None)
        notification_last_signatures.pop(user_id, None)
    return place


def _place_for_user(user_id: int, data: dict | None = None) -> dict | None:
    place = _get_saved_place(user_id)
    if place is not None:
        return place
    if data is not None:
        city = data.get("name")
        latitude = _safe_get(data, "coord", "lat", default=None)
        longitude = _safe_get(data, "coord", "lon", default=None)
        if latitude is not None and longitude is not None:
            return {"city": city, "latitude": latitude, "longitude": longitude, "label": city}
    return None


def _send_main_menu(chat_id: int, text: str = MAIN_TEXT) -> None:
    _send_text(chat_id, text, reply_markup=_main_menu_markup())


def _render_weather_message(data: dict, header: str | None = None, place: dict | None = None) -> str:
    lines = []
    if header:
        lines.append(f"<b>{_escape(header)}</b>")
        lines.append("")
    lines.append(_current_summary(data, place=place))
    return "\n".join(lines)


def _format_extended_message(place: dict, current_data: dict, pollution_data: dict | None, extended_data: dict | None) -> str:
    lines = [
        f"<b>Расширенные данные</b>",
        f"Локация: <b>{_place_label(place)}</b>",
        "",
        _current_summary(current_data, place=place),
    ]

    uv_index = _safe_get(extended_data or {}, "current", "uvi", default=None)
    if uv_index is None:
        hourly = _safe_get(extended_data or {}, "hourly", default=[])
        if hourly:
            uv_index = _safe_get(hourly[0], "uvi", default=None)
    if uv_index is not None:
        lines.extend(["", f"UV индекс: <b>{uv_index}</b>"])

    if pollution_data is not None:
        lines.extend(["", analyze_air_pollution(pollution_data)])
    else:
        lines.extend(["", "Данные о загрязнении воздуха недоступны."])

    if extended_data and extended_data.get("daily"):
        first_day = extended_data["daily"][0]
        pop = _safe_get(first_day, "pop", default=0.0)
        sunrise = _safe_get(first_day, "sunrise", default=None)
        sunset = _safe_get(first_day, "sunset", default=None)
        timezone_offset = int(extended_data.get("timezone_offset", 0) or 0)
        lines.extend(
            [
                "",
                f"Дневной прогноз: {first_day['weather'][0]['description'] if first_day.get('weather') else 'без описания'}",
                f"Осадки: {pop * 100 if pop <= 1 else pop:.0f}%",
            ]
        )
        if sunrise is not None and sunset is not None:
            lines.append(f"Восход: {_format_time(sunrise, timezone_offset)}")
            lines.append(f"Закат: {_format_time(sunset, timezone_offset)}")

    return "\n".join(lines)


def _resolve_place_from_user(user_id: int) -> dict | None:
    return _get_saved_place(user_id)


def _build_notification_payload(user_id: int) -> tuple[dict | None, str | None, tuple | None]:
    settings = _get_notification(user_id)
    if not settings.get("enabled"):
        return None, None, None

    place = _resolve_place_from_user(user_id)
    if not place or place.get("latitude") is None or place.get("longitude") is None:
        return None, None, None

    latitude = place["latitude"]
    longitude = place["longitude"]
    current = get_current_weather(latitude=latitude, longitude=longitude)
    if current is None:
        return None, None, None

    forecast = get_forecast_data(latitude=latitude, longitude=longitude)
    if forecast is None:
        forecast_list = get_hourly_weather(latitude=latitude, longitude=longitude) or []
        forecast = {"list": forecast_list, "city": {"timezone": _safe_get(current, "timezone", default=0)}}

    timezone_offset = int(_safe_get(forecast, "city", "timezone", default=_safe_get(current, "timezone", default=0)) or 0)
    description = _safe_get(current, "weather", 0, "description", default="неизвестно")
    temp = _safe_get(current, "main", "temp", default=0.0)
    tomorrow_entries = []
    for entry in forecast.get("list", []):
        local_dt = datetime.fromtimestamp(entry["dt"], tz=timezone.utc) + timedelta(seconds=timezone_offset)
        if local_dt.date() == (datetime.now(timezone.utc) + timedelta(seconds=timezone_offset)).date() + timedelta(days=1):
            tomorrow_entries.append(entry)

    rain_expected = False
    tomorrow_desc = "без существенных осадков"
    if tomorrow_entries:
        rain_candidates = []
        for entry in tomorrow_entries:
            pop = _safe_get(entry, "pop", default=0.0)
            entry_desc = _safe_get(entry, "weather", 0, "description", default="")
            if pop >= 0.4 or "дожд" in entry_desc.lower() or "снег" in entry_desc.lower():
                rain_candidates.append(entry)
        if rain_candidates:
            rain_expected = True
            first = rain_candidates[0]
            tomorrow_desc = first["weather"][0]["description"] if first.get("weather") else "дождь"

    signature = (
        round(float(temp), 1),
        str(description),
        rain_expected,
        tomorrow_desc,
    )

    lines = [
        "Погодное уведомление",
        f"Локация: {_place_label(place)}",
        f"Сейчас: {temp:.1f}°C, {description}",
    ]
    if rain_expected:
        lines.append(f"Завтра ожидаются осадки: {tomorrow_desc}")
    else:
        lines.append("Завтра существенных осадков не ожидается.")

    return place, "\n".join(lines), signature


def _maybe_send_notifications(user_id: int, chat_id: int | None = None, force: bool = False) -> None:
    settings = _get_notification(user_id)
    if not settings.get("enabled"):
        return

    interval_h = max(1, int(settings.get("interval_h", 2) or 2))
    now = time.time()
    last_sent = notification_last_sent.get(user_id)
    if last_sent is None:
        place, text, signature = _build_notification_payload(user_id)
        if not place or not text or signature is None:
            return
        notification_last_signatures[user_id] = signature
        notification_last_sent[user_id] = now
        return

    if not force and now - last_sent < interval_h * 3600:
        return

    place, text, signature = _build_notification_payload(user_id)
    if not place or not text or signature is None:
        return

    if notification_last_signatures.get(user_id) == signature:
        notification_last_sent[user_id] = now
        return

    target_chat_id = chat_id or user_id
    _send_text(target_chat_id, text)
    notification_last_signatures[user_id] = signature
    notification_last_sent[user_id] = now


def _forecast_message_for_place(user_id: int, place: dict) -> tuple[str, list[dict], dict | None]:
    latitude = place.get("latitude")
    longitude = place.get("longitude")
    if latitude is None or longitude is None:
        return "Сначала отправьте город или местоположение, чтобы сохранить точку.", [], None
    forecast = get_forecast_data(latitude=latitude, longitude=longitude)
    if forecast is None:
        hourly = get_hourly_weather(latitude=latitude, longitude=longitude)
        if not hourly:
            return "Не удалось получить прогноз погоды.", [], None
        forecast = {
            "list": hourly,
            "city": {"timezone": 0},
        }
    text, days = _format_forecast_list(place, forecast)
    return text, days, forecast


def _handle_menu_selection(call: types.CallbackQuery) -> None:
    user_id = call.from_user.id
    chat_id = call.message.chat.id
    message_id = call.message.message_id
    data = call.data

    _answer_callback(call.id)

    if data == "menu:root":
        _clear_state(user_id)
        _edit_text(
            MAIN_TEXT,
            chat_id=chat_id,
            message_id=message_id,
            reply_markup=_main_menu_markup(),
        )
        return

    if data == "menu:current":
        _set_state(user_id, "await_city_current")
        _edit_text(
            "Напиши название города, и я покажу текущую погоду.",
            chat_id=chat_id,
            message_id=message_id,
            reply_markup=_back_to_menu_markup(),
        )
        return

    if data == "menu:forecast":
        place = _resolve_place_from_user(user_id)
        if not place:
            _set_state(user_id, "await_forecast_place")
            _edit_text(
                "Для прогноза на 5 дней отправь город или местоположение.\n"
                "Если хочешь, можешь написать название города текстом.",
                chat_id=chat_id,
                message_id=message_id,
                reply_markup=_back_to_menu_markup(),
            )
            return
        text, days, forecast_data = _forecast_message_for_place(user_id, place)
        _set_state(user_id, "forecast_view", forecast_days=days, forecast_data=forecast_data)
        _edit_text(
            text,
            chat_id=chat_id,
            message_id=message_id,
            reply_markup=_forecast_nav_markup(days, days[0]["index"] if days else 0, _place_label(place)) if days else _back_to_menu_markup(),
        )
        return

    if data == "menu:geo":
        _set_state(user_id, "await_geo_location")
        _edit_text(
            "Нажми кнопку ниже и отправь свою геолокацию. Я сохраню координаты и покажу погоду по ним.",
            chat_id=chat_id,
            message_id=message_id,
            reply_markup=_back_to_menu_markup(),
        )
        _send_text(chat_id, "Отправь местоположение:", reply_markup=_geo_keyboard())
        return

    if data == "menu:notify":
        _set_state(user_id, "notify_menu")
        settings = _get_notification(user_id)
        keyboard = _notification_menu_markup(settings)
        _edit_text(
            _notification_menu_text(settings, _resolve_place_from_user(user_id)),
            chat_id=chat_id,
            message_id=message_id,
            reply_markup=keyboard,
        )
        return

    if data == "menu:compare":
        _set_state(user_id, "await_compare_city_1")
        _edit_text(
            "Напиши первый город для сравнения.",
            chat_id=chat_id,
            message_id=message_id,
            reply_markup=_back_to_menu_markup(),
        )
        return

    if data == "menu:extended":
        _set_state(user_id, "extended_menu")
        keyboard = types.InlineKeyboardMarkup(row_width=2)
        keyboard.add(
            types.InlineKeyboardButton("Город", callback_data="extended:city"),
            types.InlineKeyboardButton("Гео", callback_data="extended:geo"),
        )
        keyboard.add(types.InlineKeyboardButton("Назад", callback_data="menu:root"))
        _edit_text(
            "Расширенные данные можно получить по городу или по геолокации.",
            chat_id=chat_id,
            message_id=message_id,
            reply_markup=keyboard,
        )
        return

    if data == "notify:on":
        place = _resolve_place_from_user(user_id)
        if not place:
            _set_state(user_id, "await_notify_place")
            _edit_text(
                "Чтобы включить уведомления, сначала отправь город или местоположение.",
                chat_id=chat_id,
                message_id=message_id,
                reply_markup=_back_to_menu_markup(),
            )
            return
        settings = _get_notification(user_id)
        _set_notification(user_id, True, settings.get("interval_h", 2))
        notification_last_sent.pop(user_id, None)
        notification_last_signatures.pop(user_id, None)
        _edit_text(
            _notification_menu_text(_get_notification(user_id), place),
            chat_id=chat_id,
            message_id=message_id,
            reply_markup=_notification_menu_markup(_get_notification(user_id)),
        )
        return

    if data == "notify:off":
        settings = _get_notification(user_id)
        _set_notification(user_id, False, settings.get("interval_h", 2))
        _edit_text(
            _notification_menu_text(_get_notification(user_id), _resolve_place_from_user(user_id)),
            chat_id=chat_id,
            message_id=message_id,
            reply_markup=_notification_menu_markup(_get_notification(user_id)),
        )
        return

    if data.startswith("notify:interval:"):
        try:
            interval_h = int(data.rsplit(":", 1)[1])
        except ValueError:
            _answer_callback(call.id, "Не удалось изменить интервал.")
            return
        place = _resolve_place_from_user(user_id)
        settings = _get_notification(user_id)
        _set_notification(user_id, settings.get("enabled", False), interval_h)
        _edit_text(
            _notification_menu_text(_get_notification(user_id), place),
            chat_id=chat_id,
            message_id=message_id,
            reply_markup=_notification_menu_markup(_get_notification(user_id)),
        )
        return

    if data == "extended:city":
        _set_state(user_id, "await_extended_city")
        _edit_text(
            "Напиши название города для расширенных данных.",
            chat_id=chat_id,
            message_id=message_id,
            reply_markup=_back_to_menu_markup(),
        )
        return

    if data == "extended:geo":
        _set_state(user_id, "await_extended_location")
        _edit_text(
            "Отправь геолокацию, и я покажу расширенные данные по этой точке.",
            chat_id=chat_id,
            message_id=message_id,
            reply_markup=_back_to_menu_markup(),
        )
        _send_text(chat_id, "Отправь местоположение:", reply_markup=_geo_keyboard())
        return

    if data == "forecast:back":
        place = _resolve_place_from_user(user_id)
        if not place:
            _set_state(user_id, "await_forecast_place")
            _edit_text(
                "Сначала отправь город или местоположение для прогноза.",
                chat_id=chat_id,
                message_id=message_id,
                reply_markup=_back_to_menu_markup(),
            )
            return
        text, days, forecast_data = _forecast_message_for_place(user_id, place)
        _set_state(user_id, "forecast_view", forecast_days=days, forecast_data=forecast_data)
        _edit_text(
            text,
            chat_id=chat_id,
            message_id=message_id,
            reply_markup=_forecast_nav_markup(days, days[0]["index"] if days else 0, _place_label(place)) if days else _back_to_menu_markup(),
        )
        return

    if data == "forecast:refresh":
        place = _resolve_place_from_user(user_id)
        if not place:
            _answer_callback(call.id, "Нет сохраненной локации.")
            return
        text, days, forecast_data = _forecast_message_for_place(user_id, place)
        _set_state(user_id, "forecast_view", forecast_days=days, forecast_data=forecast_data)
        _edit_text(
            text,
            chat_id=chat_id,
            message_id=message_id,
            reply_markup=_forecast_nav_markup(days, days[0]["index"] if days else 0, _place_label(place)) if days else _back_to_menu_markup(),
        )
        return

    if data.startswith("forecast:day:"):
        state = _get_state(user_id)
        days = state.get("forecast_days", [])
        forecast_data = state.get("forecast_data")
        if not forecast_data or not days:
            place = _resolve_place_from_user(user_id)
            if not place:
                _answer_callback(call.id, "Сначала выбери локацию.")
                return
            text, days, forecast_data = _forecast_message_for_place(user_id, place)
            _set_state(user_id, "forecast_view", forecast_days=days, forecast_data=forecast_data)
        try:
            day_index = int(data.rsplit(":", 1)[1])
        except ValueError:
            _answer_callback(call.id, "Не удалось открыть день.")
            return
        day = next((item for item in days if item["index"] == day_index), None)
        if day is None:
            _answer_callback(call.id, "День не найден.")
            return
        place = _resolve_place_from_user(user_id)
        message = _format_forecast_day(place, forecast_data, day)
        keyboard = types.InlineKeyboardMarkup(row_width=2)
        keyboard.add(
            types.InlineKeyboardButton("Назад к прогнозу", callback_data="forecast:back"),
            types.InlineKeyboardButton("Обновить", callback_data="forecast:refresh"),
        )
        _edit_text(
            message,
            chat_id=chat_id,
            message_id=message_id,
            reply_markup=keyboard,
        )
        return


@bot.message_handler(commands=["start", "menu", "help"])
def handle_start(message: types.Message) -> None:
    _clear_state(message.from_user.id)
    _send_main_menu(message.chat.id)


@bot.message_handler(content_types=["location"])
def handle_location(message: types.Message) -> None:
    user_id = message.from_user.id
    state = _get_state(user_id)
    mode = state.get("mode")
    latitude = message.location.latitude
    longitude = message.location.longitude

    place_label = f"{latitude:.4f}, {longitude:.4f}"
    data = get_current_weather(latitude=latitude, longitude=longitude)
    if data is None:
        _send_text(message.chat.id, "Не удалось получить погоду по этой геолокации.")
        return

    place = _update_saved_place(user_id, city=data.get("name"), latitude=latitude, longitude=longitude, label=data.get("name") or place_label)
    if mode in {"await_geo_location", "await_notify_place", "await_extended_location"}:
        _clear_state(user_id)

    if mode == "await_extended_location":
        pollution = get_air_pollution(latitude=latitude, longitude=longitude)
        extended = get_extended_weather(latitude=latitude, longitude=longitude)
        text = _format_extended_message(place, data, pollution, extended)
        _send_text(message.chat.id, text)
        return

    if mode == "await_notify_place":
        _set_notification(user_id, True)
        _send_text(
            message.chat.id,
            f"Подписка включена для <b>{_place_label(place)}</b>.",
        )
        return

    text = _render_weather_message(data, header="Погода по геолокации", place=place)
    _send_text(message.chat.id, text)


@bot.message_handler(content_types=["text"])
def handle_text(message: types.Message) -> None:
    user_id = message.from_user.id
    text = (message.text or "").strip()
    state = _get_state(user_id)
    mode = state.get("mode")

    if text == "Отмена":
        _clear_state(user_id)
        _send_main_menu(message.chat.id, "Действие отменено.")
        return

    if text.startswith("/"):
        return

    if mode == "await_city_current":
        data = get_current_weather(city=text)
        if data is None:
            _send_text(message.chat.id, f"Не удалось найти город <b>{_escape(text)}</b>.")
            return
        place = None
        coords = get_city_coordinates(text)
        if coords[0] is not None and coords[1] is not None:
            place = _update_saved_place(user_id, city=text, latitude=coords[0], longitude=coords[1], label=text)
        _clear_state(user_id)
        _send_text(message.chat.id, _render_weather_message(data, header="Текущая погода", place=place))
        return

    if mode == "await_forecast_place":
        data = get_current_weather(city=text)
        if data is None:
            _send_text(message.chat.id, f"Не удалось найти город <b>{_escape(text)}</b>.")
            return
        coords = get_city_coordinates(text)
        if coords[0] is None or coords[1] is None:
            _send_text(message.chat.id, "Не удалось сохранить координаты для прогноза.")
            return
        place = _update_saved_place(user_id, city=text, latitude=coords[0], longitude=coords[1], label=text)
        text_view, days, forecast_data = _forecast_message_for_place(user_id, place)
        _set_state(user_id, "forecast_view", forecast_days=days, forecast_data=forecast_data)
        _send_text(
            message.chat.id,
            text_view,
            reply_markup=_forecast_nav_markup(days, days[0]["index"] if days else 0, _place_label(place)) if days else _back_to_menu_markup(),
        )
        return

    if mode == "await_compare_city_1":
        _set_state(user_id, "await_compare_city_2", compare_city_1=text)
        _send_text(message.chat.id, "Теперь напиши второй город.")
        return

    if mode == "await_compare_city_2":
        city_1 = state.get("compare_city_1")
        data_1 = get_current_weather(city=city_1) if city_1 else None
        data_2 = get_current_weather(city=text)
        if data_1 is None or data_2 is None:
            _send_text(message.chat.id, "Не удалось сравнить города. Проверь названия.")
            return
        _clear_state(user_id)
        _send_text(message.chat.id, _compare_table(city_1, data_1, text, data_2))
        return

    if mode == "await_extended_city":
        data = get_current_weather(city=text)
        if data is None:
            _send_text(message.chat.id, f"Не удалось найти город <b>{_escape(text)}</b>.")
            return
        coords = get_city_coordinates(text)
        if coords[0] is None or coords[1] is None:
            _send_text(message.chat.id, "Не удалось получить координаты для расширенных данных.")
            return
        place = _update_saved_place(user_id, city=text, latitude=coords[0], longitude=coords[1], label=text)
        pollution = get_air_pollution(latitude=coords[0], longitude=coords[1])
        extended = get_extended_weather(latitude=coords[0], longitude=coords[1])
        _clear_state(user_id)
        _send_text(message.chat.id, _format_extended_message(place, data, pollution, extended))
        return

    if mode == "await_notify_place":
        data = get_current_weather(city=text)
        if data is None:
            _send_text(message.chat.id, f"Не удалось найти город <b>{_escape(text)}</b>.")
            return
        coords = get_city_coordinates(text)
        if coords[0] is None or coords[1] is None:
            _send_text(message.chat.id, "Не удалось сохранить точку для уведомлений.")
            return
        _update_saved_place(user_id, city=text, latitude=coords[0], longitude=coords[1], label=text)
        _set_notification(user_id, True)
        _clear_state(user_id)
        _send_text(message.chat.id, f"Подписка включена для <b>{_escape(text)}</b>.")
        return

    if mode == "await_extended_location":
        latitude, longitude, detected = _weather_point_from_message(message)
        if latitude is None or longitude is None:
            _send_text(message.chat.id, "Отправь геолокацию или координаты в формате: lat lon")
            return
        data = get_current_weather(latitude=latitude, longitude=longitude)
        if data is None:
            _send_text(message.chat.id, "Не удалось получить погоду по этим координатам.")
            return
        place = _update_saved_place(user_id, city=data.get("name"), latitude=latitude, longitude=longitude, label=data.get("name") or detected)
        pollution = get_air_pollution(latitude=latitude, longitude=longitude)
        extended = get_extended_weather(latitude=latitude, longitude=longitude)
        _clear_state(user_id)
        _send_text(message.chat.id, _format_extended_message(place, data, pollution, extended))
        return

    if mode == "await_geo_location":
        latitude, longitude, detected = _weather_point_from_message(message)
        if latitude is None or longitude is None:
            _send_text(message.chat.id, "Отправь местоположение или координаты в формате: lat lon")
            return
        data = get_current_weather(latitude=latitude, longitude=longitude)
        if data is None:
            _send_text(message.chat.id, "Не удалось получить погоду по этим координатам.")
            return
        place = _update_saved_place(user_id, city=data.get("name"), latitude=latitude, longitude=longitude, label=data.get("name") or detected)
        _clear_state(user_id)
        _send_text(message.chat.id, _render_weather_message(data, header="Погода по координатам", place=place))
        return

    _send_text(
        message.chat.id,
        "Используй меню или команду /start, чтобы выбрать функцию.",
        reply_markup=_main_menu_markup(),
    )


@bot.callback_query_handler(func=lambda call: True)
def handle_callback(call: types.CallbackQuery) -> None:
    try:
        _handle_menu_selection(call)
    except Exception as exc:  # pragma: no cover - defensive fallback for bot runtime
        _log_exception("Callback error", exc)
        _answer_callback(call.id, "Произошла ошибка. Попробуй еще раз.")


def _notification_worker() -> None:
    while True:
        for user_id in iter_user_ids():
            chat_id = user_id
            try:
                _maybe_send_notifications(user_id, chat_id)
            except Exception:
                continue
        time.sleep(60)


threading.Thread(target=_notification_worker, daemon=True).start()


if __name__ == "__main__":
    bot.infinity_polling(skip_pending=True)
