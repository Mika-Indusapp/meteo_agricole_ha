"""Météo Agricole : observations et prévisions, collectées ensemble."""
import logging
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import urljoin, urlsplit
from zoneinfo import ZoneInfo

import requests
from bs4 import BeautifulSoup
from homeassistant.components.weather import WeatherEntity, WeatherEntityFeature, Forecast
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfTemperature, UnitOfSpeed, UnitOfPrecipitationDepth, UnitOfPressure
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity, DataUpdateCoordinator, UpdateFailed

from .const import CONF_LATITUDE, CONF_LONGITUDE, DOMAIN

_LOGGER = logging.getLogger(__name__)
SCAN_INTERVAL = timedelta(minutes=30)
SITE_TZ = ZoneInfo("Europe/Paris")
BASE_URL = "https://www.lameteoagricole.net/"
NUMBER = re.compile(r"[+-]?\d+(?:[.,]\d+)?")
DIRECTIONS = ("N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE",
              "S", "SSO", "SO", "OSO", "O", "ONO", "NO", "NNO")


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback) -> None:
    lat, lon = entry.data.get(CONF_LATITUDE), entry.data.get(CONF_LONGITUDE)

    async def async_update_data():
        return await hass.async_add_executor_job(fetch_all_meteo_data, lat, lon)

    coordinator = DataUpdateCoordinator(
        hass, _LOGGER, name=f"Météo Agricole {entry.title}",
        update_method=async_update_data, update_interval=SCAN_INTERVAL,
    )
    await coordinator.async_config_entry_first_refresh()
    async_add_entities([MeteoAgricoleWeather(coordinator, entry.title, lat, lon)], False)


def _text(node):
    return node.get_text(" ", strip=True) if node else ""


def _number(value):
    match = NUMBER.search(value)
    return float(match.group().replace(",", ".")) if match else None


def _percent(value):
    number = _number(value)
    return int(number) if number is not None and 0 <= number <= 100 else None


def _bearing(value):
    value = value.strip().upper().replace("W", "O")
    return DIRECTIONS.index(value) * 22.5 if value in DIRECTIONS else None


def _heading(soup, label):
    return next((tag for tag in soup.find_all("h4") if _text(tag) == label), None)


def _image_value(scope, alt, selector="span.fw-bold"):
    image = scope.find("img", alt=alt)
    if image:
        return _text(image.parent.select_one(selector))
    return ""


def _labeled_value(scope, label):
    tag = scope.find("span", string=lambda s: s and s.strip() == label)
    return _text(tag.find_next_sibling("span")) if tag else ""


def _clock(value):
    found = re.search(r"\b(\d{1,2})[h:]([0-5]\d)\b", value)
    if found and int(found[1]) < 24:
        return f"{int(found[1]):02d}:{found[2]}"
    return None


def _is_day(moment, astronomy):
    sunrise, sunset = astronomy.get("sunrise"), astronomy.get("sunset")
    if sunrise and sunset:
        return sunrise <= moment.strftime("%H:%M") < sunset
    return None


def parse_observations(soup, now, astronomy):
    heading = _heading(soup, "Conditions observées")
    if not heading:
        return {}
    main = heading.parent
    scope = main.parent
    current = {
        "temp": _number(_text(main.select_one("span.h3"))),
        "condition": get_ha_condition(_text(main.find("p")), _is_day(now, astronomy)),
        "apparent_temperature": _number(_image_value(scope, "Température ressentie")),
        "dew_point": _number(_image_value(scope, "Point de rosée")),
        "humidity": _percent(_image_value(scope, "Humidité relative")),
        "wind_speed": _number(_image_value(scope, "Vent")),
        "wind_bearing": _bearing(_image_value(scope, "Direction vent")),
        "cloud_coverage": _percent(_image_value(scope, "Nébulosité")),
        "pressure": _number(_image_value(scope, "Pression")),
    }
    clock = _clock(_text(main.select_one("div.small")))
    if clock:
        hour, minute = map(int, clock.split(":"))
        observed = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if observed > now:
            observed -= timedelta(days=1)
        current["observation_time"] = observed.isoformat()
    return {key: value for key, value in current.items() if value is not None}


def parse_astronomy(soup):
    data = {}
    heading = _heading(soup, "Soleil")
    if heading:
        scope = heading.parent
        for key, label in (("sunrise", "Lever du soleil"), ("sunset", "coucher du soleil")):
            data[key] = _clock(_image_value(scope, label, "span.small"))
        for key, label in (("civil_twilight", "Crépuscule civil"), ("nautical_twilight", "Crépuscule nautique")):
            for span in scope.select("span.small"):
                if label in _text(span):
                    clocks = re.findall(r"\d{1,2}h\d{2}", _text(span))
                    if len(clocks) == 2:
                        data[key] = " - ".join(_clock(x) for x in clocks)
                    break
    heading = _heading(soup, "Lune")
    if heading:
        scope = heading.parent
        for key, label in (("moonrise", "lever de la lune"), ("moonset", "heure coucher de la lune")):
            data[key] = _clock(_image_value(scope, label, "span.small"))
        phase = scope.select_one("div.d-flex span.fw-bold.d-block")
        data["moon_phase"] = _text(phase) or None
        data["moon_age"] = _labeled_value(scope, "Âge") or None
        illumination = _number(_labeled_value(scope, "Illumination"))
        data["moon_illumination"] = illumination if illumination is not None and 0 <= illumination <= 100 else None
        for key, label in (("new_moon", "Nouvelle lune"), ("first_quarter", "Premier quartier"),
                           ("full_moon", "Pleine lune"), ("last_quarter", "Dernier quartier")):
            data[key] = _image_value(scope, label, "span.small") or None
    return {key: value for key, value in data.items() if value is not None}


def parse_water_balance(soup):
    """Optional historical data from the same public daily page."""
    text = _text(soup)
    data = {}
    match = re.search(r"Cumul de précipitations des 30 derniers jours\s*\*+\s*:\s*(\d+(?:[.,]\d+)?)\s*mm", text, re.I)
    if match:
        data["rainfall_last_30_days_mm"] = _number(match[1])
    for key, period in (("30_days", "30 derniers jours"), ("12_months", "12 derniers mois")):
        match = re.search(r"(Surplus|Déficit) hydrique des " + period +
                          r"\s*\*?\s*:\s*(\d+(?:[.,]\d+)?)\s*%\s*\(([+-]?\d+(?:[.,]\d+)?)\s*mm\)", text, re.I)
        if match:
            sign = -1 if match[1].lower().startswith("déficit") else 1
            data["water_balance_" + key + "_percent"] = sign * abs(_number(match[2]))
            data["water_balance_" + key + "_mm"] = _number(match[3])
    return data


def _forecast_cells(soup):
    row = soup.find("tr", {"data-rows": "initial"})
    if row:
        return row.find_all("td", recursive=False), row.find_parent("table")
    for table in soup.find_all("table"):
        for row in table.select("tr"):
            cells = row.find_all("td", recursive=False)
            if cells and any(cell.select_one("div.showDetailsBtn") for cell in cells):
                return cells, table
    return [], None


def _hours_from_headers(table, now):
    if not table:
        return []
    headers = table.select("thead th") or table.find_all("th")
    results = []
    last = None
    for header in headers:
        match = re.search(r"\b(\d{1,2})\s+(\d{1,2})h\b", _text(header))
        if not match:
            results.append(None)
            continue
        day, hour = map(int, match.groups())
        chosen = next((now.date() + timedelta(days=offset) for offset in range(4)
                       if (now.date() + timedelta(days=offset)).day == day), None)
        if chosen is None or hour > 23:
            results.append(None)
            continue
        moment = datetime.combine(chosen, datetime.min.time(), SITE_TZ).replace(hour=hour)
        # Repeated local hour when daylight saving ends: maintain UTC chronology.
        if last and moment.astimezone(timezone.utc) <= last:
            moment = moment.replace(fold=1)
        utc = moment.astimezone(timezone.utc)
        if last and utc <= last:
            results.append(None)
            continue
        last = utc
        results.append(moment)
    return results


def _forecast_cell(cell, moment, daily=False, astronomy=None):
    image = cell.find("img")
    if not image or not image.get("alt"):
        return None
    data = {"datetime": moment.astimezone(timezone.utc).isoformat(),
            "condition": get_ha_condition(image["alt"], True if daily else _is_day(moment, astronomy or {}))}
    for block in cell.select("div.showDetailsBtn"):
        label = _text(block).lower()
        bold = _text(block.select_one("span.fw-bold"))
        if "température" in label:
            data["native_temperature"] = _number(bold)
            if daily:
                minimum = re.search(r"min\s*([+-]?\d+(?:[.,]\d+)?)", label)
                data["native_templow"] = _number(minimum[1]) if minimum else None
            else:
                apparent = re.search(r"température ressentie\s*([+-]?\d+(?:[.,]\d+)?)", label)
                data["native_apparent_temperature"] = _number(apparent[1]) if apparent else None
        elif "précipitation" in label:
            # Preserve the upstream convention: upper bound for a rain range.
            amounts = NUMBER.findall(bold)
            data["native_precipitation"] = _number(amounts[-1]) if amounts else None
            chance = re.search(r"probabilité\s*:\s*(\d+)\s*%", label)
            data["precipitation_probability"] = _percent(chance[1]) if chance else None
        elif "direction du vent" in label or "km/h" in label:
            data["native_wind_speed"] = _number(bold)
            direction = block.find("img", alt=lambda x: x and "direction du vent" in x.lower())
            if direction:
                data["wind_bearing"] = _bearing(direction["alt"].split(":")[-1])
            # Gust is in a separate span; a missing dash must not become wind speed.
            gust = block.select_one("span.text-attention")
            data["native_wind_gust_speed"] = _number(_text(gust))
        elif "humidité" in label:
            data["humidity"] = _percent(bold)
        elif "nébulosité" in label:
            data["cloud_coverage"] = _percent(bold)
    if data.get("native_temperature") is None:
        return None
    return Forecast(**{k: v for k, v in data.items() if v is not None})


def parse_forecasts(soup, now, daily=False, astronomy=None):
    cells, table = _forecast_cells(soup)
    moments = _hours_from_headers(table, now) if not daily else []
    result = []
    for index, cell in enumerate(cells):
        if daily:
            moment = datetime.combine(now.date() + timedelta(days=index), datetime.min.time(), SITE_TZ)
        else:
            # Never shift subsequent forecasts if a column lacks data.
            moment = moments[index] if index < len(moments) else None
            if moment is None:
                continue
        forecast = _forecast_cell(cell, moment, daily, astronomy)
        if forecast:
            result.append(forecast)
    return result


def fetch_all_meteo_data(lat, lon):
    """Two page requests per refresh, no per-field or per-forecast HTTP calls."""
    try:
        with requests.Session() as session:
            session.headers.update({"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"})
            response = session.get(urljoin(BASE_URL, "index.php"),
                                   params={"lat": lat, "long": lon, "posnf": 1}, timeout=15)
            response.raise_for_status()
            daily_soup = BeautifulSoup(response.text, "html.parser")
            link = daily_soup.find("a", href=lambda h: h and "meteo-heure-par-heure" in h)
            if not link:
                raise UpdateFailed("Lien horaire introuvable.")
            hourly_url = urljoin(BASE_URL, link["href"])
            if urlsplit(hourly_url).hostname != urlsplit(BASE_URL).hostname or urlsplit(hourly_url).scheme != "https":
                raise UpdateFailed("Lien horaire inattendu.")
            response = session.get(hourly_url, timeout=15)
            response.raise_for_status()
            hourly_soup = BeautifulSoup(response.text, "html.parser")
        now = datetime.now(SITE_TZ)
        astronomy = parse_astronomy(daily_soup) | parse_astronomy(hourly_soup)
        current = parse_observations(daily_soup, now, astronomy) | parse_observations(hourly_soup, now, astronomy)
        daily = parse_forecasts(daily_soup, now, daily=True, astronomy=astronomy)
        hourly = parse_forecasts(hourly_soup, now, astronomy=astronomy)
        if not daily or not hourly or current.get("temp") is None:
            raise UpdateFailed("Données météo manquantes ou structure du site modifiée.")
        return {"current": current, "daily": daily, "hourly": hourly,
                "astronomy": astronomy, "water_balance": parse_water_balance(daily_soup),
                "synced_at": now.isoformat()}
    except (requests.RequestException, ValueError, TypeError) as err:
        raise UpdateFailed(f"Erreur de collecte météo : {err}") from err


def get_ha_condition(text, daytime=None):
    text = text.lower()
    if "orage" in text and ("pluie" in text or "averse" in text): return "lightning-rainy"
    if "neige" in text and ("pluie" in text or "averse" in text): return "snowy-rainy"
    if "forte" in text and ("pluie" in text or "averse" in text): return "pouring"
    if "pluie" in text or "averse" in text: return "rainy"
    if "orage" in text: return "lightning"
    if "neige" in text: return "snowy"
    if "brouillard" in text or "brume" in text: return "fog"
    if "grêle" in text: return "hail"
    if "peu" in text or "partiellement" in text or "en partie" in text: return "partlycloudy"
    if "venteux" in text and "nuageux" in text: return "windy-variant"
    if "nuageux" in text or "couvert" in text: return "cloudy"
    if "venteux" in text: return "windy"
    if "clair" in text or "soleil" in text or "dégagé" in text or "ensoleillé" in text:
        return "clear-night" if daytime is False else "sunny"
    return "cloudy" if text else None


class MeteoAgricoleWeather(CoordinatorEntity, WeatherEntity):
    def __init__(self, coordinator, name, lat, lon):
        super().__init__(coordinator)
        self._attr_name = name
        self._attr_unique_id = f"meteo_agricole_{lat}_{lon}"
        self._attr_native_temperature_unit = UnitOfTemperature.CELSIUS
        self._attr_native_wind_speed_unit = UnitOfSpeed.KILOMETERS_PER_HOUR
        self._attr_native_precipitation_unit = UnitOfPrecipitationDepth.MILLIMETERS
        self._attr_native_pressure_unit = UnitOfPressure.HPA
        self._attr_supported_features = WeatherEntityFeature.FORECAST_DAILY | WeatherEntityFeature.FORECAST_HOURLY

    def _current(self, key):
        return self.coordinator.data["current"].get(key)

    @property
    def condition(self): return self._current("condition")
    @property
    def native_temperature(self): return self._current("temp")
    @property
    def humidity(self): return self._current("humidity")
    @property
    def native_apparent_temperature(self): return self._current("apparent_temperature")
    @property
    def native_dew_point(self): return self._current("dew_point")
    @property
    def native_pressure(self): return self._current("pressure")
    @property
    def native_wind_speed(self): return self._current("wind_speed")
    @property
    def wind_bearing(self): return self._current("wind_bearing")
    @property
    def cloud_coverage(self): return self._current("cloud_coverage")

    @property
    def extra_state_attributes(self):
        data = self.coordinator.data
        attributes = dict(data.get("astronomy", {})) | data.get("water_balance", {})
        attributes["Dernière synchro réussie"] = data.get("synced_at")
        attributes["observation_time"] = self._current("observation_time")
        # These are forecasts, not observations: keep them explicitly separate.
        hourly = data.get("hourly", [])
        if hourly:
            first = hourly[0]
            for field in ("native_wind_gust_speed", "native_precipitation", "precipitation_probability"):
                if field in first:
                    attributes["next_hour_" + field.removeprefix("native_")] = first[field]
        return {key: value for key, value in attributes.items() if value is not None}

    async def async_forecast_daily(self) -> list[Forecast]:
        return self.coordinator.data.get("daily", [])

    async def async_forecast_hourly(self) -> list[Forecast]:
        return self.coordinator.data.get("hourly", [])
