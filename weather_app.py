import os

import requests
from dotenv import load_dotenv


load_dotenv()

API_KEY = os.getenv("API_KEY")

_CYRILLIC_TO_LATIN = str.maketrans(
    {
        "а": "a",
        "б": "b",
        "в": "v",
        "г": "g",
        "д": "d",
        "е": "e",
        "ё": "e",
        "ж": "zh",
        "з": "z",
        "и": "i",
        "й": "y",
        "к": "k",
        "л": "l",
        "м": "m",
        "н": "n",
        "о": "o",
        "п": "p",
        "р": "r",
        "с": "s",
        "т": "t",
        "у": "u",
        "ф": "f",
        "х": "h",
        "ц": "ts",
        "ч": "ch",
        "ш": "sh",
        "щ": "sch",
        "ъ": "",
        "ы": "y",
        "ь": "",
        "э": "e",
        "ю": "yu",
        "я": "ya",
        "А": "A",
        "Б": "B",
        "В": "V",
        "Г": "G",
        "Д": "D",
        "Е": "E",
        "Ё": "E",
        "Ж": "Zh",
        "З": "Z",
        "И": "I",
        "Й": "Y",
        "К": "K",
        "Л": "L",
        "М": "M",
        "Н": "N",
        "О": "O",
        "П": "P",
        "Р": "R",
        "С": "S",
        "Т": "T",
        "У": "U",
        "Ф": "F",
        "Х": "H",
        "Ц": "Ts",
        "Ч": "Ch",
        "Ш": "Sh",
        "Щ": "Sch",
        "Ъ": "",
        "Ы": "Y",
        "Ь": "",
        "Э": "E",
        "Ю": "Yu",
        "Я": "Ya",
    }
)


def _transliterate_city_name(value: str) -> str:
    return value.translate(_CYRILLIC_TO_LATIN)


def _is_cyrillic_text(value: str) -> bool:
    return any("А" <= ch <= "я" or ch == "ё" or ch == "Ё" for ch in value)


def _normalize_city_name(value: str) -> str:
    return value.strip().casefold()


def _score_geo_candidate(candidate: dict, original_city: str, translated_city: str | None = None) -> int:
    score = 0
    candidate_name = _normalize_city_name(str(candidate.get("name", "")))
    original_norm = _normalize_city_name(original_city)
    translated_norm = _normalize_city_name(translated_city) if translated_city else None

    if candidate.get("country") == "RU":
        score += 50

    if candidate.get("state"):
        score += 5

    if candidate_name == original_norm:
        score += 100
    elif translated_norm and candidate_name == translated_norm:
        score += 90

    local_names = candidate.get("local_names", {})
    if isinstance(local_names, dict):
        ru_name = local_names.get("ru")
        ascii_name = local_names.get("ascii")
        if isinstance(ru_name, str) and _normalize_city_name(ru_name) == original_norm:
            score += 95
        if isinstance(ascii_name, str) and translated_norm and _normalize_city_name(ascii_name) == translated_norm:
            score += 80

    return score


def _query_geocoding(query: str, limit: int = 5) -> list[dict]:
    try:
        response = requests.get(
            "https://api.openweathermap.org/geo/1.0/direct",
            params={
                "q": query,
                "limit": limit,
                "appid": API_KEY,
                "lang": "ru",
            },
            timeout=10,
        )
    except requests.RequestException:
        print("Не удалось подключиться к сервису геокодинга")
        return []

    if response.status_code != 200:
        _print_api_error(response, "Не удалось найти город")
        return []

    data = response.json()
    if not isinstance(data, list):
        return []
    return data


def _print_api_error(response: requests.Response, not_found_message: str) -> None:
    if response.status_code == 401:
        print("Неверный API-ключ OpenWeatherMap. Проверьте значение API_KEY в .env")
    elif response.status_code == 404:
        print(not_found_message)
    else:
        print(f"Не удалось получить данные: HTTP {response.status_code}")


def get_current_weather(city: str = None, latitude: float = None, longitude: float = None) -> dict | None:
    if city is not None:
        latitude, longitude = get_city_coordinates(city)
        if latitude is None or longitude is None:
            return None

        print(f"Получаем погоду в городе {city} по координатам {latitude}, {longitude}")
        return get_weather_by_coordinates(latitude, longitude)

    if latitude is not None and longitude is not None:
        print(f"Получаем погоду по координатам {latitude}, {longitude}")
        return get_weather_by_coordinates(latitude, longitude)

    print("Не переданы параметры для получения погоды")
    return None


def get_weather_by_coordinates(latitude: float, longitude: float) -> dict | None:
    try:
        response = requests.get(
            "https://api.openweathermap.org/data/2.5/weather"
            f"?lat={latitude}&lon={longitude}&appid={API_KEY}&units=metric&lang=ru",
            timeout=10,
        )
    except requests.RequestException:
        print("Не удалось подключиться к сервису погоды")
        return None

    if response.status_code == 200:
        return response.json()

    _print_api_error(response, "Не удалось получить данные о погоде")
    return None


def get_city_coordinates(city: str) -> tuple:
    queries = [city]
    translated = _transliterate_city_name(city)

    if _is_cyrillic_text(city):
        if translated and translated != city:
            queries.append(translated)
        queries.append(f"{translated},RU")
        queries.append(f"{city},RU")
    else:
        queries.append(f"{city},RU")

    candidates: list[dict] = []
    seen: set[tuple[str, float, float]] = set()
    for query in queries:
        if not query or query in {item.get("query") for item in candidates if isinstance(item, dict)}:
            continue
        results = _query_geocoding(query, limit=5)
        if not results:
            continue
        for result in results:
            key = (
                str(result.get("name", "")),
                float(result.get("lat", 0.0)),
                float(result.get("lon", 0.0)),
            )
            if key in seen:
                continue
            seen.add(key)
            result["query"] = query
            candidates.append(result)
        if candidates:
            break

    if not candidates:
        print(f"Город не найден: {city}")
        return None, None

    best = max(candidates, key=lambda item: _score_geo_candidate(item, city, translated))
    return best["lat"], best["lon"]


def get_hourly_weather(latitude: float, longitude: float):
    forecast_data = get_forecast_data(latitude, longitude)
    if forecast_data is None:
        return None
    return forecast_data.get("list")


def get_forecast_data(latitude: float, longitude: float):
    try:
        response = requests.get(
            "https://api.openweathermap.org/data/2.5/forecast"
            f"?lat={latitude}&lon={longitude}&appid={API_KEY}&units=metric&lang=ru",
            timeout=10,
        )
    except requests.RequestException:
        print("Не удалось подключиться к сервису погоды")
        return None

    if response.status_code == 200:
        return response.json()

    _print_api_error(response, "Не удалось получить прогноз")
    return None


def get_extended_weather(latitude: float, longitude: float):
    try:
        response = requests.get(
            "https://api.openweathermap.org/data/3.0/onecall"
            f"?lat={latitude}&lon={longitude}&appid={API_KEY}&units=metric&lang=ru",
            timeout=10,
        )
    except requests.RequestException:
        print("Не удалось подключиться к сервису погоды")
        return None

    if response.status_code == 200:
        return response.json()

    _print_api_error(response, "Не удалось получить расширенные данные о погоде")
    return None


def get_air_pollution(latitude: float, longitude: float):
    try:
        response = requests.get(
            "https://api.openweathermap.org/data/2.5/air_pollution"
            f"?lat={latitude}&lon={longitude}&appid={API_KEY}",
            timeout=10,
        )
    except requests.RequestException:
        print("Не удалось подключиться к сервису погоды")
        return None

    if response.status_code == 200:
        return response.json()

    _print_api_error(response, "Не удалось получить данные о загрязнении воздуха")
    return None


AIR_POLLUTION_LIMITS = {
    "co": {"ok_max": 9400, "unit": "µg/m3"},
    "no": {"ok_min": 0.1, "ok_max": 100, "unit": "µg/m3"},
    "no2": {"ok_max": 150, "unit": "µg/m3"},
    "o3": {"ok_max": 140, "unit": "µg/m3"},
    "so2": {"ok_max": 250, "unit": "µg/m3"},
    "pm2_5": {"ok_max": 50, "unit": "µg/m3"},
    "pm10": {"ok_max": 100, "unit": "µg/m3"},
    "nh3": {"ok_min": 0.1, "ok_max": 200, "unit": "µg/m3"},
}

AQI_LABELS = {
    1: "хорошо",
    2: "нормально",
    3: "предупреждение",
    4: "плохо",
    5: "очень плохо",
}

COMPONENT_LABELS = {
    "co": "CO",
    "no": "NO",
    "no2": "NO2",
    "o3": "O3",
    "so2": "SO2",
    "pm2_5": "PM2.5",
    "pm10": "PM10",
    "nh3": "NH3",
}


def _get_aqi_label(aqi_value: int | None) -> str:
    return AQI_LABELS.get(aqi_value, "неизвестно")


def _get_component_status(value: float, limits: dict) -> str:
    ok_min = limits.get("ok_min")
    ok_max = limits.get("ok_max")

    if ok_min is not None and value < ok_min:
        return "хорошо"

    if ok_max is None:
        return "хорошо"

    if value <= ok_max:
        return "хорошо"
    if value <= ok_max * 1.5:
        return "нормально"
    if value <= ok_max * 2:
        return "предупреждение"
    return "плохо"


def _format_component_norm(limits: dict) -> str:
    ok_min = limits.get("ok_min")
    ok_max = limits.get("ok_max")

    if ok_min is not None and ok_max is not None:
        return f"норма {ok_min:g} - {ok_max:g}"
    if ok_max is not None:
        return f"норма до {ok_max:g}"
    if ok_min is not None:
        return f"норма от {ok_min:g}"
    return "норма не задана"


def _get_aqi_status(aqi_value: int | None) -> str:
    if aqi_value == 1:
        return "хорошо"
    if aqi_value == 2:
        return "нормально"
    if aqi_value == 3:
        return "предупреждение"
    if aqi_value in (4, 5):
        return "плохо"
    return "неизвестно"


def analyze_air_pollution(data):
    if not data:
        return "Нет данных для анализа качества воздуха."

    records = data.get("list", data)
    if not records:
        return "Нет данных для анализа качества воздуха."

    record = records[0]
    components = record.get("components", {})
    aqi_value = record.get("main", {}).get("aqi")

    status_rank = {"хорошо": 0, "нормально": 1, "предупреждение": 2, "плохо": 3}
    overall_status = _get_aqi_status(aqi_value)
    problem_components = []

    for name, limits in AIR_POLLUTION_LIMITS.items():
        value = components.get(name)
        if value is None:
            continue

        status = _get_component_status(value, limits)
        if status_rank[status] > status_rank[overall_status]:
            overall_status = status
        if status != "хорошо":
            problem_components.append(
                f"{COMPONENT_LABELS.get(name, name)}={value} {status} "
                f"({_format_component_norm(limits)})"
            )

    if problem_components:
        return (
            f"Качество воздуха: {overall_status}; "
            f"{', '.join(problem_components)}."
        )

    return f"Качество воздуха: {overall_status}."


if __name__ == "__main__":
    try:
        city = input("Введите город для получения информации о качестве воздуха: ")
        coord = get_city_coordinates(city)
        data = get_air_pollution(coord[0], coord[1])
        print(analyze_air_pollution(data))

        # if data is not None:
        #     print(
        #         f"Погода в городе {city}: {data['main']['temp']}°C, "
        #         f"{data['weather'][0]['description']}"
        #     )
    except Exception:
        print("Произошла непредвиденная ошибка")
