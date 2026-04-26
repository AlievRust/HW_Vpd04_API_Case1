import json
import threading
from pathlib import Path


DATA_FILE = Path(__file__).with_name("User_Data.json")
LEGACY_DATA_FILE = Path(__file__).with_name("bot_storage.json")
DEFAULT_USER_DATA = {
    "city": None,
    "lat": None,
    "lon": None,
    "notifications": {
        "enabled": False,
        "interval_h": 2,
    },
}

_lock = threading.RLock()


def _clone_default() -> dict:
    return {
        "city": DEFAULT_USER_DATA["city"],
        "lat": DEFAULT_USER_DATA["lat"],
        "lon": DEFAULT_USER_DATA["lon"],
        "notifications": {
            "enabled": DEFAULT_USER_DATA["notifications"]["enabled"],
            "interval_h": DEFAULT_USER_DATA["notifications"]["interval_h"],
        },
    }


def _read_all() -> dict:
    if not DATA_FILE.exists():
        if not LEGACY_DATA_FILE.exists():
            return {}
        legacy_payload = _read_legacy()
        if legacy_payload:
            try:
                _write_all(legacy_payload)
            except OSError:
                pass
        return legacy_payload

    try:
        with DATA_FILE.open("r", encoding="utf-8") as fh:
            payload = json.load(fh)
    except (OSError, json.JSONDecodeError):
        return {}

    if isinstance(payload, dict):
        return payload
    return {}


def _read_legacy() -> dict:
    try:
        with LEGACY_DATA_FILE.open("r", encoding="utf-8") as fh:
            payload = json.load(fh)
    except (OSError, json.JSONDecodeError):
        return {}

    if not isinstance(payload, dict):
        return {}

    migrated: dict[str, dict] = {}
    legacy_places = payload.get("user_places", {})
    legacy_notifications = payload.get("notification_settings", {})

    for key, place in legacy_places.items():
        if not isinstance(place, dict):
            continue
        user_key = str(key)
        migrated[user_key] = _merge_user_data(
            migrated.get(user_key),
            {
                "city": place.get("city"),
                "lat": place.get("latitude"),
                "lon": place.get("longitude"),
            },
        )

    for key, notifications in legacy_notifications.items():
        if not isinstance(notifications, dict):
            continue
        user_key = str(key)
        migrated[user_key] = _merge_user_data(
            migrated.get(user_key),
            {
                "notifications": {
                    "enabled": notifications.get("enabled", False),
                    "interval_h": notifications.get("interval_h", 2),
                }
            },
        )

    return migrated


def _write_all(data: dict) -> None:
    tmp_path = DATA_FILE.with_suffix(".json.tmp")
    with tmp_path.open("w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2)
    tmp_path.replace(DATA_FILE)


def _normalize_user_data(data: dict | None) -> dict:
    normalized = _clone_default()
    if not isinstance(data, dict):
        return normalized

    if "city" in data:
        normalized["city"] = data.get("city")
    if "lat" in data:
        normalized["lat"] = data.get("lat")
    if "lon" in data:
        normalized["lon"] = data.get("lon")

    notifications = data.get("notifications", {})
    if isinstance(notifications, dict):
        if "enabled" in notifications:
            normalized["notifications"]["enabled"] = bool(notifications.get("enabled", False))
        if "interval_h" in notifications:
            try:
                normalized["notifications"]["interval_h"] = int(notifications.get("interval_h", 2))
            except (TypeError, ValueError):
                normalized["notifications"]["interval_h"] = 2

    return normalized


def _merge_user_data(existing: dict | None, incoming: dict | None) -> dict:
    merged = _normalize_user_data(existing)
    if not isinstance(incoming, dict):
        return merged

    if "city" in incoming:
        merged["city"] = incoming.get("city")
    if "lat" in incoming:
        merged["lat"] = incoming.get("lat")
    if "lon" in incoming:
        merged["lon"] = incoming.get("lon")

    notifications = incoming.get("notifications", {})
    if isinstance(notifications, dict):
        if "enabled" in notifications:
            merged["notifications"]["enabled"] = bool(notifications.get("enabled", False))
        if "interval_h" in notifications:
            try:
                merged["notifications"]["interval_h"] = int(notifications.get("interval_h", merged["notifications"]["interval_h"]))
            except (TypeError, ValueError):
                pass

    return merged


def load_user(user_id: int) -> dict:
    user_key = str(user_id)
    with _lock:
        payload = _read_all()
        return _normalize_user_data(payload.get(user_key))


def save_user(user_id: int, data: dict) -> None:
    user_key = str(user_id)
    with _lock:
        payload = _read_all()
        payload[user_key] = _merge_user_data(payload.get(user_key), data)
        _write_all(payload)


def iter_user_ids() -> list[int]:
    with _lock:
        payload = _read_all()
        ids: list[int] = []
        for key in payload.keys():
            try:
                ids.append(int(key))
            except (TypeError, ValueError):
                continue
        return ids
