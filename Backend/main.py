import os
from datetime import datetime, timedelta

import requests
import joblib
import pandas as pd
import pytz

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware


# =========================================================
# 1. CONFIGURATION
# =========================================================

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

ENV_PATH = os.path.join(BASE_DIR, ".env")

MODEL_DIR = os.path.join(BASE_DIR, "Model")


# =========================================================
# 2. WEATHER PROVIDER CONFIGURATION
# =========================================================
# Open-Meteo is used for coordinate-based current conditions and forecasts.
# No OpenWeather API key is required.
GEOCODING_URL = "https://geocoding-api.open-meteo.com/v1/search"
FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
IMD_AWS_URL = "https://api.imd.gov.in/api/v1/aws_data"


# =========================================================
# 7. FASTAPI APPLICATION
# =========================================================

app = FastAPI(
    title="Weather AI API",
    description=(
        "Live, elevation-aware weather conditions and forecasts "
        "powered by Open-Meteo"
    ),
    version="2.0.0"
)


# =========================================================
# 8. CORS
# =========================================================

app.add_middleware(
    CORSMiddleware,

    allow_origins=["*"],

    allow_credentials=True,

    allow_methods=["*"],

    allow_headers=["*"],
)
# =========================================================
# 9. LOCATION LOOKUP AND WEATHER CODE HELPERS
# =========================================================

# Kedarnath is a high-altitude settlement. Pin its known coordinates so a
# generic place-name lookup cannot resolve to a lower nearby weather station.
KNOWN_LOCATIONS = {
    "kedarnath": {
        "name": "Kedarnath",
        "country": "IN",
        "latitude": 30.7346,
        "longitude": 79.0669,
        "elevation": 3583
    }
}


def get_location(city):
    key = city.strip().lower()
    if key in KNOWN_LOCATIONS:
        return KNOWN_LOCATIONS[key]

    try:
        response = requests.get(
            GEOCODING_URL,
            params={"name": city, "count": 5, "language": "en", "format": "json"},
            timeout=12
        )
        response.raise_for_status()
        results = response.json().get("results", [])
    except requests.exceptions.Timeout:
        raise HTTPException(status_code=504, detail="Location lookup timed out. Please try again.")
    except requests.exceptions.RequestException:
        raise HTTPException(status_code=503, detail="Unable to connect to the location service.")
    except ValueError:
        raise HTTPException(status_code=502, detail="Location service returned invalid data.")

    if not results:
        raise HTTPException(status_code=404, detail=f"Location '{city}' was not found.")

    # Prefer an exact name match; otherwise use the best geocoding result.
    match = next(
        (item for item in results if item.get("name", "").lower() == key),
        results[0]
    )
    return {
        "name": match.get("name", city),
        "country": match.get("country_code", ""),
        "latitude": match["latitude"],
        "longitude": match["longitude"],
        "elevation": match.get("elevation")
    }


def weather_description(code):
    """Convert WMO weather interpretation codes to readable conditions."""
    descriptions = {
        0: "Clear sky",
        1: "Mainly clear",
        2: "Partly cloudy",
        3: "Overcast",
        45: "Fog",
        48: "Depositing rime fog",
        51: "Light drizzle",
        53: "Moderate drizzle",
        55: "Dense drizzle",
        56: "Light freezing drizzle",
        57: "Dense freezing drizzle",
        61: "Slight rain",
        63: "Moderate rain",
        65: "Heavy rain",
        66: "Light freezing rain",
        67: "Heavy freezing rain",
        71: "Slight snow fall",
        73: "Moderate snow fall",
        75: "Heavy snow fall",
        77: "Snow grains",
        80: "Slight rain showers",
        81: "Moderate rain showers",
        82: "Violent rain showers",
        85: "Slight snow showers",
        86: "Heavy snow showers",
        95: "Thunderstorm",
        96: "Thunderstorm with slight hail",
        99: "Thunderstorm with heavy hail"
    }
    try:
        return descriptions.get(int(code), "Weather conditions unavailable")
    except (TypeError, ValueError):
        return "Weather conditions unavailable"


def _safe_float(value):
    try:
        return round(float(value), 1) if value not in (None, "", "-") else None
    except (TypeError, ValueError):
        return None


def get_imd_nearest_observation(latitude, longitude):
    """Find the nearest usable IMD AWS/ARG observation in Uttarakhand."""
    try:
        response = requests.get(
            IMD_AWS_URL,
            params={"sid": 31},
            headers={"Accept": "application/json", "User-Agent": "WeatherApp/2.1"},
            timeout=12
        )
        if response.status_code in (401, 403):
            return {
                "available": False,
                "source": "IMD AWS/ARG",
                "reason": "IMD API access denied. The server IP may need IMD whitelisting."
            }
        response.raise_for_status()
        payload = response.json()
    except requests.exceptions.Timeout:
        return {"available": False, "source": "IMD AWS/ARG", "reason": "IMD request timed out."}
    except requests.exceptions.RequestException:
        return {"available": False, "source": "IMD AWS/ARG", "reason": "IMD service is temporarily unavailable."}
    except ValueError:
        return {"available": False, "source": "IMD AWS/ARG", "reason": "IMD returned an invalid response."}

    if isinstance(payload, dict):
        rows = payload.get("data", payload.get("Data", []))
    else:
        rows = payload
    if not isinstance(rows, list):
        return {"available": False, "source": "IMD AWS/ARG", "reason": "No station observations were returned."}

    from math import radians, sin, cos, asin, sqrt

    def distance_km(lat1, lon1, lat2, lon2):
        dlat = radians(lat2 - lat1)
        dlon = radians(lon2 - lon1)
        a = sin(dlat / 2) ** 2 + cos(radians(lat1)) * cos(radians(lat2)) * sin(dlon / 2) ** 2
        return 6371 * 2 * asin(sqrt(a))

    candidates = []
    for row in rows:
        try:
            station_lat = float(row.get("Latitude", row.get("LATITUDE")))
            station_lon = float(row.get("Longitude", row.get("LONGITUDE")))
            temp_value = row.get("CURR_TEMP", row.get("Temperature"))
            if temp_value in (None, "", "-"):
                continue
            temp = float(temp_value)
            dist = distance_km(latitude, longitude, station_lat, station_lon)
            candidates.append((dist, row, temp))
        except (TypeError, ValueError):
            continue

    if not candidates:
        return {
            "available": False,
            "source": "IMD AWS/ARG",
            "reason": "IMD returned no station with usable coordinates and temperature."
        }

    distance, station, temperature = min(candidates, key=lambda item: item[0])
    if distance > 60:
        return {
            "available": False,
            "source": "IMD AWS/ARG",
            "reason": "Nearest IMD station is too far away for a local comparison.",
            "nearest_station": station.get("STATION", station.get("Station", "Unknown")),
            "distance_km": round(distance, 1)
        }

    return {
        "available": True,
        "source": "IMD AWS/ARG",
        "station": station.get("STATION", station.get("Station", "IMD station")),
        "district": station.get("DISTRICT", station.get("District")),
        "temperature": round(temperature, 1),
        "feels_like": _safe_float(station.get("Feel Like", station.get("FEELS_LIKE"))),
        "humidity": _safe_float(station.get("RH", station.get("Humidity"))),
        "wind_speed_kmph": _safe_float(station.get("WIND_SPEED", station.get("Wind Speed"))),
        "observed_date": station.get("DATE", station.get("Date")),
        "observed_time": station.get("TIME", station.get("Time")),
        "distance_km": round(distance, 1)
    }


def get_weather_data(city):
    """Fetch current, hourly and daily weather for the resolved coordinates."""
    location = get_location(city)

    params = {
        "latitude": location["latitude"],
        "longitude": location["longitude"],
        "current": (
            "temperature_2m,relative_humidity_2m,apparent_temperature,"
            "is_day,precipitation,rain,showers,snowfall,weather_code,"
            "surface_pressure,wind_speed_10m,wind_direction_10m"
        ),
        "hourly": (
            "temperature_2m,relative_humidity_2m,precipitation_probability,"
            "weather_code,snowfall"
        ),
        "daily": "temperature_2m_max,temperature_2m_min",
        "forecast_days": 2,
        "timezone": "auto",
        "wind_speed_unit": "ms"
    }
    if location.get("elevation") is not None:
        params["elevation"] = location["elevation"]

    try:
        response = requests.get(FORECAST_URL, params=params, timeout=15)
        response.raise_for_status()
        payload = response.json()
    except requests.exceptions.Timeout:
        raise HTTPException(status_code=504, detail="Weather service timed out. Please try again.")
    except requests.exceptions.RequestException:
        raise HTTPException(status_code=503, detail="Unable to connect to the weather service.")
    except ValueError:
        raise HTTPException(status_code=502, detail="Weather service returned invalid data.")

    current = payload.get("current", {})
    hourly = payload.get("hourly", {})
    daily = payload.get("daily", {})
    if not current or not hourly or not daily:
        raise HTTPException(status_code=502, detail="Weather service returned incomplete data.")

    times = hourly.get("time", [])
    hourly_temps = hourly.get("temperature_2m", [])
    hourly_humidity = hourly.get("relative_humidity_2m", [])
    hourly_rain = hourly.get("precipitation_probability", [])
    hourly_codes = hourly.get("weather_code", [])
    hourly_snow = hourly.get("snowfall", [])

    # Pick the next five forecast hours, starting from the current hour.
    current_time = current.get("time", "")
    start_index = next(
        (i for i, value in enumerate(times) if value >= current_time),
        0
    )
    future_temperature = []
    future_humidity = []
    for i in range(start_index, min(start_index + 5, len(times))):
        code = hourly_codes[i] if i < len(hourly_codes) else None
        temp = hourly_temps[i] if i < len(hourly_temps) else None
        humidity = hourly_humidity[i] if i < len(hourly_humidity) else None
        if temp is None:
            continue
        future_temperature.append({
            "time": times[i][-5:],
            "temperature": round(float(temp), 1),
            "description": weather_description(code)
        })
        if humidity is not None:
            future_humidity.append({
                "time": times[i][-5:],
                "humidity": round(float(humidity), 1)
            })

    rain_probability = (
        round(float(hourly_rain[start_index]), 1)
        if start_index < len(hourly_rain) and hourly_rain[start_index] is not None
        else 0
    )
    snowfall = (
        float(hourly_snow[start_index])
        if start_index < len(hourly_snow) and hourly_snow[start_index] is not None
        else 0
    )
    current_code = current.get("weather_code", 3)
    current_description = weather_description(current_code)
    wind_degrees = int(current.get("wind_direction_10m") or 0) % 360

    daily_min = daily.get("temperature_2m_min", [None])[0]
    daily_max = daily.get("temperature_2m_max", [None])[0]
    current_temp = current.get("temperature_2m")
    feels_like = current.get("apparent_temperature")

    if current_temp is None:
        raise HTTPException(status_code=502, detail="Current temperature is unavailable.")

    imd_observation = get_imd_nearest_observation(location["latitude"], location["longitude"])

    return {
        "city": location["name"],
        "country": location["country"],
        "temperature": round(float(current_temp)),
        "feels_like": round(float(feels_like if feels_like is not None else current_temp)),
        "min_temperature": round(float(daily_min)) if daily_min is not None else round(float(current_temp)),
        "max_temperature": round(float(daily_max)) if daily_max is not None else round(float(current_temp)),
        "humidity": round(float(current.get("relative_humidity_2m") or 0)),
        "pressure": round(float(current.get("surface_pressure") or 0)),
        "wind_speed": round(float(current.get("wind_speed_10m") or 0), 1),
        "wind_direction": get_compass_direction(wind_degrees),
        "wind_degree": wind_degrees,
        "description": current_description,
        "rain_prediction": "Yes" if rain_probability >= 50 or snowfall > 0 else "No",
        "rain_probability": rain_probability,
        "future_temperature": future_temperature,
        "future_humidity": future_humidity,
        "updated_at": current.get("time"),
        "data_source": "Open-Meteo live model data",
        "elevation_m": location.get("elevation"),
        "source_comparison": {
            "open_meteo": {
                "available": True,
                "temperature": round(float(current_temp), 1),
                "feels_like": round(float(feels_like if feels_like is not None else current_temp), 1),
                "condition": current_description,
                "updated_at": current.get("time")
            },
            "imd": imd_observation
        }
    }


# =========================================================
# 11. WIND DIRECTION
# =========================================================

def get_compass_direction(degrees):
    directions = [
        "N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE",
        "S", "SSW", "SW", "WSW", "W", "WNW", "NW", "NNW"
    ]
    index = int((degrees + 11.25) / 22.5) % 16
    return directions[index]


# =========================================================
# 12. WEATHER ANALYSIS
# =========================================================

def analyze_weather(city):
    return get_weather_data(city)


# =========================================================
# 13. ROOT API
# =========================================================

@app.get("/")
def home():

    return {

        "message":
            "Live Weather API is running",

        "version":
            "2.0.0",

        "status":
            "success",

        "provider":
            "Open-Meteo"
    }


# =========================================================
# 14. WEATHER API
# =========================================================

@app.get("/weather/{city}")
def weather(
    city: str
):

    try:

        result = analyze_weather(
            city
        )

        return result

    except HTTPException:

        raise

    except Exception as e:

        raise HTTPException(

            status_code=400,

            detail=str(e)
        )


print("\nLive Weather API v2.0.0 is ready.")
