"""Offline regression tests; use a Home Assistant development environment."""
from datetime import datetime
from unittest.mock import Mock, patch

from bs4 import BeautifulSoup
from custom_components.meteo_agricole import weather

NOW = datetime(2026, 12, 31, 23, 0, tzinfo=weather.SITE_TZ)
OBS = """
<div><div><h4>Conditions observées</h4><div class="small">Observations à 22:45</div>
<p>brouillard</p><span class="h3">8°</span></div><div>
<div><img alt="Température ressentie"><span class="fw-bold">6</span></div>
<div><img alt="Point de rosée"><span class="fw-bold">7</span></div>
<div><img alt="Humidité relative"><span class="fw-bold">94</span></div>
<div><img alt="Vent"><span class="fw-bold">11</span></div>
<div><img alt="Direction vent"><span class="fw-bold">SO</span></div>
<div><img alt="Nébulosité"><span class="fw-bold">73</span></div>
<div><img alt="Pression"><span class="fw-bold">1030</span></div>
</div></div>
"""
CELL = """
<td><div class="showDetailsBtn"><img alt="Ciel clair"></div>
<div class="showDetailsBtn">Température <span class="fw-bold">8°</span> Température ressentie 6°</div>
<div class="showDetailsBtn">Précipitations : <span class="fw-bold">0</span> mm Probabilité : 30%</div>
<div class="showDetailsBtn"><img alt="Direction du vent : OSO">Direction du vent :
<span class="fw-bold">12</span> km/h <span class="text-attention">26 km/h</span></div>
<div class="showDetailsBtn"><span class="fw-bold">90</span> Humidité</div>
<div class="showDetailsBtn"><span class="fw-bold">98</span> Nébulosité</div></td>
"""
HOURLY = '<table><thead><tr><th>jeudi 31 23h</th><th>ven. 01 00h</th><th>ven. 01 01h</th></tr></thead><tbody><tr data-rows="initial">' + CELL + '<td></td>' + CELL + '</tr></tbody></table>' + OBS
DAILY = '<a href="/meteo-heure-par-heure/test.html">Détails</a><table><tr data-rows="initial">' + CELL.replace("Température ressentie 6°", "min 6°").replace('>0</span> mm', '>1 à 2</span> mm') + '</tr></table>' + OBS

def test_observations_and_native_values():
    result = weather.parse_observations(BeautifulSoup(OBS, "html.parser"), NOW, {})
    assert result["pressure"] == 1030
    assert result["humidity"] == 94
    assert result["dew_point"] == 7
    assert result["apparent_temperature"] == 6
    assert result["wind_bearing"] == 225
    assert result["cloud_coverage"] == 73
    assert result["condition"] == "fog"
    assert result["observation_time"].startswith("2026-12-31T22:45")

def test_hourly_keeps_actual_column_time_across_midnight_and_missing_cell():
    result = weather.parse_forecasts(BeautifulSoup(HOURLY, "html.parser"), NOW,
                                      astronomy={"sunrise": "08:00", "sunset": "17:00"})
    assert len(result) == 2
    assert result[0]["datetime"] == "2026-12-31T22:00:00+00:00"
    assert result[1]["datetime"] == "2027-01-01T00:00:00+00:00"
    assert result[0]["condition"] == "clear-night"
    assert result[0]["native_precipitation"] == 0
    assert result[0]["precipitation_probability"] == 30
    assert result[0]["native_wind_gust_speed"] == 26
    assert result[0]["wind_bearing"] == 247.5
    assert result[0]["native_apparent_temperature"] == 6

def test_daily_rain_range_and_minimum():
    result = weather.parse_forecasts(BeautifulSoup(DAILY, "html.parser"), NOW, daily=True)
    assert result[0]["native_precipitation"] == 2
    assert result[0]["native_templow"] == 6

def test_exactly_two_page_requests_and_no_observed_rain_guess():
    with patch.object(weather.requests, "Session") as factory:
        session = factory.return_value.__enter__.return_value
        session.get.side_effect = [Mock(text=DAILY), Mock(text=HOURLY)]
        with patch.object(weather, "datetime", wraps=datetime) as clock:
            clock.now.return_value = NOW
            result = weather.fetch_all_meteo_data(45.68, 0.17)
        assert session.get.call_count == 2
        assert result["current"]["pressure"] == 1030
        assert "precipitation" not in result["current"]
