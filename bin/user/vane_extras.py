"""Vane — search-list-extension.

Two responsibilities, both motivated in docs/THEME_PLAN.md:

1. Automatic discovery of "extra sensors": anything a station actually
   reports beyond the curated CORE tile list (skin.conf [Vane][[Tiles]]),
   bundled by category. Pattern inspired by how aganetwx solves this
   (GPLv3) — this implementation is written from scratch, no code taken
   from it.
2. Small helpers that would be awkward/unreadable in plain Cheetah
   templates: building an SVG sparkline path, and translating a weather
   condition into a Meteocons icon name (WeeWX has no observation type of
   its own for this).
"""

import datetime
import json
import locale
import logging
import math
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.request

import weeutil.weeutil
import weewx.almanac
import weewx.cheetahgenerator
import weewx.units

log = logging.getLogger(__name__)

# Cache-busting query string for static/css/js asset URLs (see
# get_extension_list's vane_version) — without this, a browser that
# cached an old vane.css/*.js keeps using it after an update even though
# the generated HTML already has new markup, which can visibly break the
# layout until the user hard-refreshes. Bump this alongside install.py's
# version whenever static/css or static/js changes.
VANE_VERSION = "0.4.6"

# Module-level so it survives between report runs inside weewxd; see
# VaneExtras._day_length_year_data.
_DAY_LENGTH_CACHE = {}
_DAY_RECORDS_CACHE = {}

# Untranslated on purpose: templates pass these through $gettext(), and
# lang/*.conf [Texts] holds the per-language names.
MONTH_FULL_NAMES = {
    1: "January", 2: "February", 3: "March", 4: "April", 5: "May", 6: "June",
    7: "July", 8: "August", 9: "September", 10: "October", 11: "November", 12: "December",
}


# CORE observations get their own designed tile (see DESIGN_PLAN.md) and
# are therefore excluded from the "extra sensors" detection below. Must
# stay in sync with skin.conf [Vane][[Tiles]]'s dashboard list.
CORE_OBSERVATIONS = frozenset([
    "outTemp", "outHumidity", "windSpeed", "windDir", "windGust",
    "windGustDir", "barometer", "pressure", "altimeter", "rain", "rainRate",
    "UV", "radiation", "luminosity", "dewpoint", "windchill", "heatindex",
    "appTemp", "cloudbase", "ET", "dateTime", "usUnits", "interval",
    "lightning_strike_count", "lightning_distance",
    "txBatteryStatus", "consBatteryVoltage", "rxCheckPercent", "signal4",
])

# Native display name for common ISO 639-1 codes — used as the default
# label so adding a common European language only needs a line in
# skin.conf [Vane][[Languages]], no matching [[LanguageNames]] entry.
# skin.conf's [[LanguageNames]] always wins when present (see
# _language_name below), for overriding one of these or adding a code
# that isn't in this table at all.
LANGUAGE_NAMES = {
    "nl": "Nederlands",
    "en": "English",
    "de": "Deutsch",
    "fr": "Français",
    "es": "Español",
    "it": "Italiano",
    "pt": "Português",
    "pl": "Polski",
    "da": "Dansk",
    "sv": "Svenska",
    "no": "Norsk",
    "fi": "Suomi",
    "fy": "Frysk",
}

# Language code -> flag-icons (lipis, MIT, see THIRD-PARTY-LICENSES.md)
# country code, for the custom listbox's flag icons
# (skins/Vane/static/img/flags/<code>.svg). A flag represents a country,
# not a language (Dutch is also spoken in Belgium, English in plenty of
# countries) — this is deliberately just the conventional "most
# recognizable" choice for each, same tradeoff every language switcher
# with flags makes. A language with no entry here simply gets no flag
# icon (falls back to text-only in the template), rather than erroring.
FLAG_CODES = {
    "nl": "nl",
    "en": "gb",
    "de": "de",
    "fr": "fr",
    "es": "es",
    "it": "it",
    "pt": "pt",
    "pl": "pl",
    "da": "dk",
    "sv": "se",
    "no": "no",
    "fi": "fi",
}

# (prefix, group name) — first match wins. Freely extendable without ever
# needing to maintain a fixed sensor list anywhere.
BUCKET_RULES = (
    ("extraTemp", "temperature"),
    ("extraHumid", "temperature"),
    ("soilTemp", "soil"),
    ("soilMoist", "soil"),
    ("leafTemp", "soil"),
    ("leafWet", "soil"),
    ("pm", "air quality"),
    ("co2", "air quality"),
    ("aqi", "air quality"),
    ("battery", "status"),
    ("Battery", "status"),
    ("signal", "status"),
    ("rssi", "status"),
    ("rxCheck", "status"),
)


def _bucket(obs_key):
    for prefix, group in BUCKET_RULES:
        if obs_key.startswith(prefix):
            return group
    return "other"


class VaneExtras(weewx.cheetahgenerator.SearchList):
    """Provides `vane_extra_sensors`, `vane_sparkline_path()` and
    `vane_condition_icon()` to all Vane templates."""

    def __init__(self, generator):
        weewx.cheetahgenerator.SearchList.__init__(self, generator)
        self._set_number_locale()

    def _set_number_locale(self):
        """Decimal separator per report language. WeeWX asks the system for
        the bare code ("en"), which usually fails and falls back to the
        system language, so a Dutch system gave English pages decimal commas.
        WeeWX restores the locale after each report. A language that isn't
        installed keeps the system's separator ("C" always exists)."""
        lang = str(self.generator.skin_dict.get("lang", "")).split("_")[0].lower()
        if not lang:
            return
        names = ["C"] if lang == "en" else [
            "%s_%s.%s" % (lang, lang.upper(), enc) for enc in ("UTF-8", "utf8")]
        for name in names:
            try:
                locale.setlocale(locale.LC_NUMERIC, name)
                return
            except locale.Error:
                continue

    def _cached(self, cache_attr, key, compute_fn):
        """Generic per-key cache on self, same spirit as the already-
        existing _astro_cache/_archive_history_cache. get_extension_list()
        runs once per generated FILE — for [[ToDate]] templates (index,
        archive, graphs, telemetry, almanac, all the data/*.json files)
        that means the SAME all-time timespan gets handed in up to a
        dozen times per report cycle. Without this, an expensive query
        keyed by timespan (windrose, wind vector, lightning auto-detect)
        reran from scratch for every single one of those files — the
        dominant cost on a multi-year database (see GitHub issue #5:
        ~60s per file, 10-15+ minutes per cycle on a 10-year MariaDB
        archive). Cached per generator instance, so it only helps within
        one report-generation run, never serves stale data across runs."""
        cached = getattr(self, cache_attr, None)
        if cached and cached[0] == key:
            return cached[1]
        result = compute_fn()
        setattr(self, cache_attr, (key, result))
        return result

    def get_extension_list(self, timespan, db_lookup):
        db_manager = db_lookup()

        try:
            sqlkeys = db_manager.sqlkeys
        except AttributeError:
            sqlkeys = []

        record = db_manager.getRecord(timespan.stop)

        present = {}
        if record:
            for key, value in record.items():
                if value is not None:
                    present[key] = value
        else:
            for key in sqlkeys:
                present[key] = None

        excluded = set()
        try:
            skin_dict = self.generator.skin_dict
            raw = skin_dict.get("Vane", {}).get("ExtraSensors", {}).get("exclude", "")
            excluded = {o.strip() for o in raw.split(",") if o.strip()}
        except Exception:
            pass

        buckets = {}
        for key in sorted(present.keys()):
            if key in CORE_OBSERVATIONS or key in excluded:
                continue
            group = _bucket(key)
            buckets.setdefault(group, []).append(key)

        extra_sensors = []
        for group, keys in sorted(buckets.items()):
            group_items = []
            for key in keys:
                # record[key] is guaranteed non-None here (see 'present'
                # above) — no separate has_data check needed, that belongs
                # to the $day.<obs> tag layer (ObservationBinder), not to a
                # bare ValueHelper like this one.
                helper = weewx.units.ValueHelper(
                    weewx.units.as_value_tuple(record, key),
                    context="current",
                    formatter=self.generator.formatter,
                    converter=self.generator.converter,
                )
                label = self.generator.skin_dict.get("Labels", {}).get(
                    "Generic", {}
                ).get(key, key)
                raw_val = helper.raw
                val_str = str(helper)
                if isinstance(raw_val, (int, float)):
                    k_lower = key.lower()
                    if "battery" in k_lower or "volt" in k_lower:
                        val_str = locale.format_string("%.2f V", raw_val)
                    elif "rad" in k_lower:
                        val_str = locale.format_string("%.0f W/m²", raw_val)
                    elif "index" in k_lower or "humidex" in k_lower:
                        val_str = locale.format_string("%.1f°", raw_val)
                    elif isinstance(raw_val, float):
                        val_str = helper.format(format_string="%.2f")
                group_items.append({"key": key, "label": label, "value": val_str})
            if group_items:
                extra_sensors.append({"group": group, "items": group_items})

        # WeeWX exposes [Extras] as $Extras automatically (hardcoded in
        # weewx.cheetahgenerator), but no other top-level skin.conf block —
        # so we need to pass [Vane] through as $Vane ourselves, otherwise
        # you get 'cannot find Vane' the moment a template uses it.
        vane_config = self.generator.skin_dict.get("Vane", {})

        # The season is site-wide: it follows the latest data, NOT the
        # period of the page being generated — otherwise e.g. the archive
        # page for July would render in summer colors in October.
        lat = getattr(self.generator.stn_info, "latitude_f", 52.0)
        now_stamp = self._latest_stamp(db_manager, timespan)
        season = self._current_season(now_stamp, lat)
        astro = self._astro_data(now_stamp, db_manager)
        season_title = season.capitalize()
        accent_style = self._accent_style(season)

        # $vane_windrose/$vane_wind_vector/$vane_lightning_mode are only
        # ever used by [[ToDate]] templates (index/archive/graphs), whose
        # timespan always runs up to "now". [[SummaryByMonth]] templates
        # (archive-%Y-%m.html.tmpl, NOAA-%Y-%m.txt.tmpl, the matching
        # data/archive json) get a PAST month's timespan instead and
        # don't reference these at all — but get_extension_list() runs
        # for every one of those files too (one per historical month:
        # 120 of them for a 10-year station), and each has its OWN
        # distinct timespan, so the (start, stop) cache key above never
        # hits twice. Computing the real queries there was pure waste —
        # confirmed on a 10-year/1M-row MariaDB test: with only the
        # per-timespan caching below (no is_todate guard), two reports
        # took 15m19s; the 120 wasted SummaryByMonth computations were
        # the dominant cost, not the one real all-time query. Detect
        # "is this a ToDate call" generically (stop within a day of the
        # newest record) rather than by template name, since
        # get_extension_list has no access to which file is rendering.
        is_todate = abs(timespan.stop - now_stamp) < 86400

        if is_todate:
            # Cached per (timespan.start, timespan.stop) — see _cached()'s
            # docstring. The Graphs page deliberately keeps the all-time
            # $vane_windrose/$vane_wind_vector (its own comment says so);
            # the Dashboard and Archive pages get genuinely period-scoped
            # data instead of reusing the same all-time numbers under
            # those names (GitHub issue #5 part 2).
            windrose = self._cached("_windrose_cache", (timespan.start, timespan.stop),
                                     lambda: self._windrose_data(timespan, db_manager))
            wind_vector = self._cached("_wind_vector_cache", (timespan.start, timespan.stop),
                                        lambda: self._wind_vector_data(timespan, db_manager))
            lightning_mode = self._cached("_lightning_cache", (timespan.start, timespan.stop),
                                           lambda: self._lightning_mode(timespan, db_manager))
            warnings_mode = self._cached("_warnings_cache", (timespan.start, timespan.stop),
                                          lambda: self._warnings_mode(timespan, db_manager))
        else:
            windrose = {"sectors": [], "label_points": [], "calm_pct": 0.0, "has_data": False}
            wind_vector = {"has_data": False}
            lightning_mode = "none"
            warnings_mode = "none"
            self._vane_warnings = []

        record_count = self._cached("_record_count_cache", now_stamp,
                                     lambda: self._record_count(db_manager))

        day_span = weeutil.weeutil.archiveDaySpan(now_stamp)
        month_span = weeutil.weeutil.archiveMonthSpan(now_stamp)
        day_windrose = self._cached("_day_windrose_cache", (day_span.start, day_span.stop),
                                     lambda: self._windrose_data(day_span, db_manager))
        day_wind_vector = self._cached("_day_wind_vector_cache", (day_span.start, day_span.stop),
                                        lambda: self._wind_vector_data(day_span, db_manager))
        month_windrose = self._cached("_month_windrose_cache", (month_span.start, month_span.stop),
                                       lambda: self._windrose_data(month_span, db_manager))
        month_wind_vector = self._cached("_month_wind_vector_cache", (month_span.start, month_span.stop),
                                          lambda: self._wind_vector_data(month_span, db_manager))

        return [{"Vane": vane_config,
                 "vane_season": season,
                 "vane_season_title": season_title,
                 "vane_accent_style": accent_style,
                 "vane_extra_sensors": extra_sensors,
                 "vane_sparkline_path": self._sparkline_path,
                 "vane_condition_icon": self._condition_icon,
                 "vane_moon_icon": self._moon_icon,
                 "vane_temp_color": self._temp_color,
                 "vane_temp_gradient": self._temp_gradient_report,
                 "vane_to_report_unit": self._to_report_unit,
                 "vane_pressure_format": self._pressure_format(),
                 "vane_decimals": self._decimals,
                 "vane_windrose": windrose,
                 "vane_wind_vector": wind_vector,
                 "vane_day_windrose": day_windrose,
                 "vane_day_wind_vector": day_wind_vector,
                 "vane_month_windrose": month_windrose,
                 "vane_month_wind_vector": month_wind_vector,
                 "vane_rain_color": self._rain_color,
                 "vane_rain_format": self._rain_format,
                 "vane_rain_display": self._rain_display,
                 "vane_last_rain": self._last_rain(timespan, db_manager),
                 "vane_weekday": self._weekday_iso,
                 "vane_month_name": self._month_name,
                 "vane_lightning_mode": lightning_mode,
                 "vane_lightning_api": self._vane_lightning_api,
                 "vane_warnings_mode": warnings_mode,
                 "vane_warnings": self._vane_warnings,
                 "vane_dashboard_plugins_html": self._dashboard_plugins_html(),
                 "vane_language_name": self._language_name,
                 "vane_language_flag": self._language_flag,
                 "vane_version": VANE_VERSION,
                 "vane_gauge_tick": self._gauge_tick,
                 "vane_gauge_range_band": self._gauge_range_band,
                 "vane_mqtt_config_json": self._mqtt_config_json(),
                 "vane_current_json": self._current_conditions_json(record),
                 "vane_sun_arc": astro["sun_arc"],
                 "vane_season_events": astro["season_events"],
                 "vane_day_length_year": astro["day_length_year"],
                 "vane_skyfield": astro["skyfield"],
                 "vane_day_records": astro["day_records"],
                 "vane_fmt_ts": self._fmt_ts,
                 "vane_num": self._num,
                 # Cached per now_stamp too — when configured, these shell
                 # out (log_command/power_voltage_command), same wasted-
                 # per-file-reruns issue as windrose/wind_vector above.
                 "vane_telemetry_services": self._cached(
                     "_telemetry_services_cache", now_stamp, self._telemetry_services),
                 "vane_power_voltage": self._cached(
                     "_power_voltage_cache", now_stamp, self._power_voltage),
                 "vane_storage": self._cached(
                     "_storage_info_cache", now_stamp, self._storage_info),
                 "vane_record_count": record_count,
                 "vane_archive_history": self._archive_history(db_manager),
                 "vane_series_json": (lambda timespan, interval, period:
                     self._series_json(timespan, db_manager, interval, period, now_stamp)),
                 "vane_series_json_day": (lambda timespan:
                     self._series_json_day(timespan, db_manager, now_stamp))}]

    def _astro_data(self, now_stamp, db_manager):
        """Sun arc, season events, day length and Skyfield extras — all
        about NOW (the newest record), not about the period of the page
        being generated: an archive page for September must not compute a
        September sun arc. Cached per stamp, since get_extension_list()
        runs once per generated file and these are the expensive calls
        (seconds per file with the Skyfield almanac)."""
        cached = getattr(self, "_astro_cache", None)
        if cached and cached[0] == now_stamp:
            return cached[1]
        span = weeutil.weeutil.TimeSpan(now_stamp, now_stamp)
        data = {
            "sun_arc": self._sun_arc_data(span),
            "season_events": self._season_events(span),
            "day_length_year": self._day_length_year_data(span),
            "skyfield": self._skyfield_extras(span),
            "day_records": self._day_records(now_stamp, db_manager),
        }
        self._astro_cache = (now_stamp, data)
        return data

    @staticmethod
    def _latest_stamp(db_manager, timespan):
        """Timestamp of the newest archive record, falling back to the
        page's own timespan end if the database can't tell us."""
        try:
            stamp = db_manager.lastGoodStamp()
        except Exception:
            stamp = None
        return stamp or timespan.stop

    @staticmethod
    def _current_season(stamp, latitude=52.0):
        """Returns ('spring'|'summer'|'autumn'|'winter') based on the
        meteorological season of `stamp` and station latitude.
        Northern hemisphere:
          - Spring: March, April, May (3, 4, 5)
          - Summer: June, July, August (6, 7, 8)
          - Autumn: September, October, November (9, 10, 11)
          - Winter: December, January, February (12, 1, 2)
        Southern hemisphere (lat < 0) has inverted seasons."""
        month = time.localtime(stamp).tm_mon
        if month in (3, 4, 5):
            season = "spring"
        elif month in (6, 7, 8):
            season = "summer"
        elif month in (9, 10, 11):
            season = "autumn"
        else:
            season = "winter"

        if latitude is not None and latitude < 0:
            opposites = {
                "spring": "autumn",
                "summer": "winter",
                "autumn": "spring",
                "winter": "summer",
            }
            season = opposites.get(season, season)
        return season

    def _accent_style(self, season):
        """Generates inline <style> rules for the accent color.
        If accent_color is 'season' (or empty/default), user overrides in
        [Vane][[Seasons]] are injected if present; otherwise CSS defaults handle it.
        If accent_color is a fixed hex code (e.g. '#2f8bff'), it overrides
        --accent-primary directly."""
        vane_cfg = self.generator.skin_dict.get("Vane", {})
        configured = (vane_cfg.get("accent_color") or "season").strip()

        if configured.lower() in ("season", "seasonal", "auto"):
            seasons_cfg = vane_cfg.get("Seasons", {})
            rules = []
            for s in ("spring", "summer", "autumn", "winter"):
                val = seasons_cfg.get(s)
                if val:
                    rules.append("--season-%s: %s;" % (s, val))
            if rules:
                return ":root { %s }" % " ".join(rules)
            return ""

        # Fixed color override
        return ":root { --accent-primary: %s !important; }" % configured


    @staticmethod
    def _sparkline_path(values, width=300, height=64):
        """Builds an SVG path (line + filled area) from a list of numbers.
        Returns (line_d, area_d). Empty/single-value input returns empty
        strings (the template then shows the empty-data state, no crash)."""
        clean = [v for v in values if v is not None]
        if len(clean) < 2:
            return "", ""

        lo, hi = min(clean), max(clean)
        if hi - lo < 1e-9:
            hi = lo + 1.0

        n = len(clean)

        def x(i):
            return i / (n - 1) * width

        def y(v):
            return height - (v - lo) / (hi - lo) * height

        points = [(x(i), y(v)) for i, v in enumerate(clean)]
        line_d = "M" + " L".join("%.2f,%.2f" % p for p in points)
        area_d = line_d + " L%.2f,%.2f L0,%.2f Z" % (width, height, height)
        return line_d, area_d

    @staticmethod
    def _condition_icon(radiation, max_solar_rad, rain_rate, is_day=True):
        """Heuristic — WeeWX has no 'condition' tag and no reliable
        cloud-cover observation on most stations (not on Tempest/Simulator
        either). Uses the radiation/maxSolarRad ratio instead (available
        everywhere as a WeeWX xtype) as a cloud-cover proxy during
        daytime. At night that ratio isn't usable (maxSolarRad=0), so only
        rain/clear is distinguished then — no false precision pretended.
        Returns a Meteocons file name (without extension/style path)."""
        if rain_rate and rain_rate > 0:
            return "rain"
        if not is_day or not max_solar_rad:
            return "clear-day" if is_day else "clear-night"
        ratio = (radiation or 0) / max_solar_rad
        if ratio > 0.8:
            return "clear-day"
        if ratio > 0.4:
            return "partly-cloudy-day"
        if ratio > 0.15:
            return "cloudy"
        return "overcast"

    # Shape of the scale (5 relative stops: cold -> cool -> comfortable ->
    # warm -> hot), but the BOUNDS are NOT hardcoded — see _temp_color:
    # that receives lo/hi from the station's own $alltime record, so a
    # desert station or a Scandinavian station automatically gets a
    # different scale, with nothing to configure. -15/+35 below is purely
    # the fallback for a brand-new station without enough history (see the
    # template: only used until the supplied lo/hi have too narrow a
    # spread).
    TEMP_COLOR_SHAPE = [
        (0.00, (37, 99, 235)),    # #2563eb cold
        (0.25, (56, 189, 248)),   # #38bdf8 cool
        (0.50, (74, 222, 128)),   # #4ade80 comfortable
        (0.75, (251, 146, 60)),   # #fb923c warm
        (1.00, (239, 68, 68)),    # #ef4444 hot
    ]
    TEMP_COLOR_FALLBACK_LO = -15.0
    TEMP_COLOR_FALLBACK_HI = 35.0
    TEMP_COLOR_MIN_SPAN = 20.0  # prevents an absurdly sensitive scale on a
                                 # station with only a few days of data so far

    @classmethod
    def _temp_color(cls, temp_c, lo=None, hi=None):
        """Interpolates a temperature (°C, raw value) to a hex color.
        lo/hi are normally this station's own $alltime.outTemp.min/.max
        (climate-agnostic); falls back to a Dutch-ish default if those are
        missing or the spread is too narrow (new station)."""
        if temp_c is None:
            return "#94a3b8"  # --text-muted as a neutral fallback
        if lo is None or hi is None or (hi - lo) < cls.TEMP_COLOR_MIN_SPAN:
            lo, hi = cls.TEMP_COLOR_FALLBACK_LO, cls.TEMP_COLOR_FALLBACK_HI
        span = hi - lo
        frac = max(0.0, min(1.0, (temp_c - lo) / span))
        stops = cls.TEMP_COLOR_SHAPE
        for (f0, c0), (f1, c1) in zip(stops, stops[1:]):
            if f0 <= frac <= f1:
                local = (frac - f0) / (f1 - f0)
                r = round(c0[0] + (c1[0] - c0[0]) * local)
                g = round(c0[1] + (c1[1] - c0[1]) * local)
                b = round(c0[2] + (c1[2] - c0[2]) * local)
                return "#%02x%02x%02x" % (r, g, b)
        return "#94a3b8"

    @classmethod
    def _temp_gradient(cls, t_min, t_max, lo=None, hi=None, steps=5):
        """CSS linear-gradient color list (ready to drop into
        'linear-gradient(90deg, ...)') that samples the full rainbow scale
        between t_min and t_max — instead of a flat 2-color blend that,
        for a wide day range, would go from blue to red through a muddy
        purple without ever showing green/orange."""
        if t_min is None or t_max is None:
            return "#94a3b8"
        if t_max <= t_min:
            return cls._temp_color(t_min, lo, hi)
        colors = []
        for i in range(steps):
            t = t_min + (t_max - t_min) * i / (steps - 1)
            colors.append(cls._temp_color(t, lo, hi))
        return ",".join(colors)

    def _report_unit(self, group):
        return self.generator.converter.group_unit_dict.get(group)

    def _to_report_unit(self, value, from_unit, group):
        """A fixed value (e.g. the 950 hPa end of a gauge scale) in the
        unit this report displays that group in."""
        return self.generator.converter.convert((value, from_unit, group))[0]

    def _from_report_unit(self, value, group, to_unit):
        return weewx.units.convert((value, self._report_unit(group), group), to_unit)[0]

    def _temp_gradient_report(self, t_min, t_max, lo=None, hi=None, steps=5):
        """_temp_gradient for values in the report's unit. The scale itself
        (fallback bounds, minimum span) is defined in degrees C, so a
        degree_F report would otherwise read 50 F as 50 C."""
        def c(value):
            if value is None:
                return None
            return self._from_report_unit(value, "group_temperature", "degree_C")
        return self._temp_gradient(c(t_min), c(t_max), c(lo), c(hi), steps)

    # (label, observation table, day-summary column, unit type, higher wins?)
    DAY_RECORD_ITEMS = [
        ("Warmest", "outTemp", "max", "outTemp", True),
        ("Coldest", "outTemp", "min", "outTemp", False),
        ("Wettest", "rain", "sum", "rain", True),
        ("Strongest gust", "windGust", "max", "windGust", True),
        ("Highest pressure", "barometer", "max", "barometer", True),
        ("Lowest pressure", "barometer", "min", "barometer", False),
    ]

    def _day_record_rows(self, db_manager, day_start, now):
        """{table: [(year, {column: value})]} of complete earlier days on
        today's calendar date. Cached per date: past days don't change.
        The date is matched in Python so this works on SQLite and MySQL."""
        key = (now.tm_year, now.tm_yday, db_manager.table_name)
        cached = _DAY_RECORDS_CACHE.get(key)
        if cached is not None:
            return cached
        result = {}
        daykeys = getattr(db_manager, "daykeys", None) or ()
        for obs in {item[1] for item in self.DAY_RECORD_ITEMS}:
            if obs not in daykeys:
                continue
            rows = []
            sql = "SELECT dateTime, min, max, sum, sumtime FROM %s_day_%s WHERE dateTime < ?" % (
                db_manager.table_name, obs)
            for ts, lo, hi, total, sumtime in db_manager.genSql(sql, (day_start,)):
                t = time.localtime(ts)
                # Under 12 hours measured isn't a full day (a station's first
                # day, an outage), so it can't set a record.
                if (t.tm_mon, t.tm_mday) == (now.tm_mon, now.tm_mday) \
                        and (sumtime is None or sumtime >= 43200):
                    rows.append((t.tm_year, {"min": lo, "max": hi, "sum": total}))
            result[obs] = rows
        _DAY_RECORDS_CACHE.clear()
        _DAY_RECORDS_CACHE[key] = result
        return result

    def _day_records(self, now_stamp, db_manager):
        """This station's records for today's calendar date, compared with
        today and the same date last year. None when switched off
        ([Vane][[Features]] day_records) or without an earlier year; with
        one earlier year it shows that year only, because one value isn't a
        record yet (is_record False). Only today is read on every run."""
        features = self.generator.skin_dict.get("Vane", {}).get("Features", {})
        if not weeutil.weeutil.to_bool(features.get("day_records", True)):
            return None

        now = time.localtime(now_stamp)
        day_start = time.mktime((now.tm_year, now.tm_mon, now.tm_mday, 0, 0, 0, 0, 0, -1))
        try:
            tables = self._day_record_rows(db_manager, day_start, now)
            today_rows = {}
            for obs in tables:
                today_rows[obs] = db_manager.getSql(
                    "SELECT min, max, sum FROM %s_day_%s WHERE dateTime = ?" % (db_manager.table_name, obs),
                    (day_start,))
        except Exception as e:
            log.info("Vane: day records query error: %s", e)
            return None

        def fmt(value, unit_type):
            unit, group = weewx.units.getStandardUnitType(db_manager.std_unit_system, unit_type)
            if unit_type == "rain":
                format_string = self._rain_format(self._report_unit("group_rain"))
            elif unit_type == "barometer":
                format_string = self._pressure_format()
            elif unit_type == "windGust":
                format_string = "%.0f"
            else:
                format_string = "%.1f"
            return weewx.units.ValueHelper(
                weewx.units.ValueTuple(value, unit, group), context="current",
                formatter=self.generator.formatter, converter=self.generator.converter,
            ).format(format_string=format_string)

        items, since, is_record = [], None, False
        for label, obs, column, unit_type, higher_wins in self.DAY_RECORD_ITEMS:
            rows = [(year, vals[column]) for year, vals in tables.get(obs, ())
                    if vals[column] is not None]
            if not rows:
                continue
            years = {year for year, _ in rows}
            since = min(years) if since is None else min(since, min(years))
            best = (max if higher_wins else min)(rows, key=lambda r: r[1])
            # A dry date has no "wettest" worth showing.
            if obs == "rain" and best[1] <= 0:
                continue
            record = len(years) >= 2
            is_record = is_record or record

            today = None
            row = today_rows.get(obs)
            if row:
                today = row[{"min": 0, "max": 1, "sum": 2}[column]]
            is_new = record and today is not None and (
                today > best[1] if higher_wins else today < best[1])
            last = [v for year, v in rows if year == now.tm_year - 1]
            items.append({
                "label": label,
                "value": fmt(best[1], unit_type),
                "year": best[0],
                "today": fmt(today, unit_type) if today is not None else None,
                "last_year": fmt(last[0], unit_type) if last and record else None,
                "is_new": is_new,
            })
        if not items:
            return None
        return {"since": since, "items": items, "is_record": is_record}

    def _pressure_format(self):
        """inHg needs two decimals where hPa/mbar need one."""
        return "%.2f" if self._report_unit("group_pressure") == "inHg" else "%.1f"

    @staticmethod
    def _decimals(format_string):
        """Number of decimals in a "%.Nf" format, for graphs.js."""
        return int(format_string[2])

    # Universal (not climate-relative) wind-speed color scale in km/h —
    # wind-force conventions (Beaufort and its equivalents) are the same
    # everywhere, unlike temperature comfort, so this scale has no
    # per-station override (unlike TEMP_COLOR_SHAPE). Built from the
    # theme's own --accent-wind (#fb923c, see DESIGN_PLAN.md's "wind /
    # zon / UV" row) instead of an unrelated blue-green-orange-red scale —
    # calm reads as muted (--text-muted family), ramping into the theme's
    # own wind-orange at typical speeds, topping out red only for genuine
    # gale-force (kept as a distinct alarm color, not --accent-storm,
    # which stays reserved for rain/lightning).
    WIND_COLOR_SHAPE = [
        (0, (100, 116, 139)),   # calm / light air — muted, not eye-catching
        (10, (251, 191, 36)),   # gentle / moderate breeze — light warm tone
        (20, (251, 146, 60)),   # fresh / strong breeze — --accent-wind itself
        (35, (239, 68, 68)),    # near gale and up
    ]

    @classmethod
    def _wind_color(cls, speed_kmh):
        stops = cls.WIND_COLOR_SHAPE
        if speed_kmh <= stops[0][0]:
            return "#%02x%02x%02x" % stops[0][1]
        if speed_kmh >= stops[-1][0]:
            return "#%02x%02x%02x" % stops[-1][1]
        for (v0, c0), (v1, c1) in zip(stops, stops[1:]):
            if v0 <= speed_kmh <= v1:
                local = (speed_kmh - v0) / (v1 - v0)
                r = round(c0[0] + (c1[0] - c0[0]) * local)
                g = round(c0[1] + (c1[1] - c0[1]) * local)
                b = round(c0[2] + (c1[2] - c0[2]) * local)
                return "#%02x%02x%02x" % (r, g, b)
        return "#94a3b8"

    # (json key, archive column, aggregate type) — shared by week/month/
    # year/all/archive-month.json.tmpl, which all aggregate the exact
    # same fields, just at different intervals.
    _SERIES_SPEC = [
        ("temp", "outTemp", "avg"),
        ("dewpoint", "dewpoint", "avg"),
        ("barometer", "barometer", "avg"),
        ("windSpeed", "windSpeed", "avg"),
        ("windGust", "windGust", "max"),
        ("rain", "rain", "sum"),
        ("humidity", "outHumidity", "avg"),
        ("uv", "UV", "avg"),
        ("radiation", "radiation", "avg"),
        ("cloudbase", "cloudbase", "avg"),
        ("et", "ET", "sum"),
    ]
    # SQL aggregate function for each WeeWX aggregate_type used above —
    # all three happen to be plain standard-SQL names.
    _SQL_AGG_FUNC = {"avg": "AVG", "max": "MAX", "sum": "SUM"}

    def _bucketed_aggregate(self, obs_type, agg_type, timespan, db_manager, interval):
        """(start_times, values) for one observation, aggregated into
        `interval`-second buckets across `timespan` — a drop-in
        replacement for weewx.tags.AggTypeBinder.series()'s own
        behavior, but via ONE SQL GROUP BY query instead of one query
        PER BUCKET.

        interval == 86400 (a whole day — what year/all.json.tmpl use)
        is handled separately by _daily_summary_series(): WeeWX's own
        dispatcher (weewx.xtypes.xtypes) resolves a day-aligned series
        to a DIFFERENT, already-fast built-in xtype (DailySummaries,
        ahead of ArchiveTable in that list) that reads the one-row-per-
        calendar-day archive_day_<obs> tables directly, bypassing the
        raw archive table entirely — found by comparing this function's
        original output against weewx.tags' own result for the daily
        case specifically, which didn't match: DailySummaries anchors
        days to LOCAL CALENDAR MIDNIGHT, not to timespan.start, so
        replicating ArchiveTable's semantics here would have been fast
        but subtly wrong for year/all's day-by-day charts. See
        _daily_summary_series()'s own docstring.

        That per-bucket querying is WeeWX's own built-in implementation,
        not a Vane bug — but on a multi-year archive it's the dominant
        cost of every data/*.json.tmpl file: an hourly month is ~720
        buckets, so 11 fields (temp/dewpoint/.../et) means ~7900
        separate queries for ONE month's JSON file. Confirmed on a real
        10-year/1M-row MariaDB test (GitHub issue #5): ~3 seconds per
        monthly archive file, ~6 minutes total across 120 months, before
        this fix.

        WeeWX's bucket edges stay on constant LOCAL time (see
        weeutil.weeutil.intervalgen's own docstring/doctest), so bucket
        duration is NOT perfectly uniform across a DST transition — a
        single SQL integer-division bucket index can't be used for the
        whole timespan in that case. Rather than falling back to one
        query per bucket for the ENTIRE span the moment any one bucket
        differs (which, measured, made data/all.json.tmpl's 10-year/
        86400s-interval series take ~25 seconds on its own — ~20 DST
        transitions over 10 years forced the *whole* series onto the
        slow path for the sake of ~20 odd-duration days), buckets are
        grouped into contiguous RUNS of equal duration first (cheap —
        pure Python, no DB hit). Every run, including a lone DST-
        transition-day run of length 1, still gets its own fast GROUP BY
        query — so the slow per-bucket path is never needed at all.
        """
        if interval == 86400:
            return self._daily_summary_series(obs_type, agg_type, timespan, db_manager)

        buckets = [
            stamp for stamp in weeutil.weeutil.intervalgen(timespan.start, timespan.stop, interval)
            if not (db_manager.first_timestamp is None or stamp.stop <= db_manager.first_timestamp)
            and not (db_manager.last_timestamp is None or stamp.start >= db_manager.last_timestamp)
        ]
        if not buckets:
            return [], []

        runs = []
        run_start = 0
        for i in range(1, len(buckets) + 1):
            if i == len(buckets) or (buckets[i].stop - buckets[i].start) != (
                    buckets[run_start].stop - buckets[run_start].start):
                runs.append((run_start, i))
                run_start = i

        try:
            is_mysql = "mysql" in db_manager.connection.dbtype.lower()
        except Exception:
            is_mysql = False
        sql_func = self._SQL_AGG_FUNC[agg_type]
        unit, unit_group = weewx.units.getStandardUnitType(
            db_manager.std_unit_system, obs_type, agg_type)
        convert = self.generator.converter.convert

        start_vec = [b.start for b in buckets]
        data_vec = [None] * len(buckets)

        for run_start_idx, run_end_idx in runs:
            run_buckets = buckets[run_start_idx:run_end_idx]
            bucket0_start = run_buckets[0].start
            run_interval = int(run_buckets[0].stop - run_buckets[0].start)
            idx_expr = (
                "((dateTime - %d - 1) DIV %d)" % (bucket0_start, run_interval) if is_mysql else
                "CAST((dateTime - %d - 1) / %d AS INTEGER)" % (bucket0_start, run_interval)
            )
            query = (
                "SELECT %s AS bucket_idx, %s(%s) FROM %s "
                "WHERE dateTime > ? AND dateTime <= ? AND %s IS NOT NULL "
                "GROUP BY bucket_idx" % (
                    idx_expr, sql_func, obs_type, db_manager.table_name, obs_type)
            )
            try:
                for bucket_idx, value in db_manager.genSql(
                        query, (run_buckets[0].start, run_buckets[-1].stop)):
                    data_vec[run_start_idx + int(bucket_idx)] = (
                        convert((value, unit, unit_group))[0] if value is not None else None)
            except Exception as e:
                log.info("Vane: bucketed series query failed for %s/%s: %s", obs_type, agg_type, e)
                continue

        return start_vec, data_vec

    # Column expression per aggregate type, reading the pre-aggregated
    # one-row-per-calendar-day archive_day_<obs> table directly instead
    # of the raw archive — 'avg' is wsum/sumtime (a time-weighted
    # average), matching how WeeWX's own DailySummaries xtype and this
    # file's _archive_history() both compute a daily/monthly average
    # from these same columns, not a plain AVG(value) over the day's
    # individual readings.
    _DAILY_SUMMARY_EXPR = {
        "avg": "wsum / sumtime",
        "max": "max",
        "sum": "sum",
    }

    def _daily_summary_series(self, obs_type, agg_type, timespan, db_manager):
        """(start_times, values) at one point per calendar day, read
        straight from archive_day_<obs> — see _bucketed_aggregate()'s
        docstring for why this has to be a separate path from the
        general bucketing logic there, not just interval=86400 handed
        to the same bucket math: the summary table already has exactly
        one row per LOCAL calendar day (dateTime = start of that day),
        so this is a single plain range query, no bucket/GROUP BY logic
        needed at all — simpler as well as faster than the general
        path, and it's what makes the alignment match WeeWX's own
        DailySummaries xtype exactly (both filter the same `dateTime`
        column the same way, by construction)."""
        expr = self._DAILY_SUMMARY_EXPR[agg_type]
        table = "%s_day_%s" % (db_manager.table_name, obs_type)
        query = (
            "SELECT dateTime, %s FROM %s "
            "WHERE dateTime > ? AND dateTime <= ? AND count > 0 "
            "ORDER BY dateTime" % (expr, table)
        )
        start_vec, raw_vec = [], []
        try:
            for ts, value in db_manager.genSql(query, (timespan.start, timespan.stop)):
                start_vec.append(ts)
                raw_vec.append(value)
        except Exception as e:
            log.info("Vane: daily summary query failed for %s/%s: %s", obs_type, agg_type, e)
            return [], []

        unit, unit_group = weewx.units.getStandardUnitType(
            db_manager.std_unit_system, obs_type, agg_type)
        convert = self.generator.converter.convert
        data_vec = [convert((v, unit, unit_group))[0] if v is not None else None
                    for v in raw_vec]
        return start_vec, data_vec

    def _series_json(self, timespan, db_manager, interval, period, now_stamp=None):
        """Complete JSON body for week/month/year/all/archive-month
        data files — see _bucketed_aggregate()."""
        obj = {"period": period}
        if now_stamp is not None:
            obj["generated"] = now_stamp
        for key, obs, agg in self._SERIES_SPEC:
            start_vec, data_vec = self._bucketed_aggregate(obs, agg, timespan, db_manager, interval)
            obj[key] = [start_vec, data_vec]
        return json.dumps(obj)

    # day.json.tmpl's fields are mostly raw (no aggregation — already a
    # single fast query, see weewx.xtypes.ArchiveTable.get_series's
    # "no aggregation" branch, nothing to optimize there), except
    # rain/et which bucket at 1800s — same treatment as the others.
    _DAY_RAW_OBS = ["outTemp", "dewpoint", "barometer", "windSpeed", "windGust",
                    "outHumidity", "UV", "radiation", "cloudbase"]
    _DAY_JSON_KEYS = {
        "outTemp": "temp", "dewpoint": "dewpoint", "barometer": "barometer",
        "windSpeed": "windSpeed", "windGust": "windGust", "outHumidity": "humidity",
        "UV": "uv", "radiation": "radiation", "cloudbase": "cloudbase",
    }

    def _raw_series(self, obs_type, timespan, db_manager):
        """(start_times, values) with NO aggregation — already one query
        (see weewx.xtypes.ArchiveTable.get_series's "no aggregation"
        branch); reimplemented here only so day.json.tmpl can go through
        the same single $vane_series_json_day() call as the aggregated
        templates, instead of mixing in separate $day.<obs>.series()
        tags for this one file."""
        query = ("SELECT dateTime, %s, usUnits, `interval` FROM %s "
                  "WHERE dateTime > ? AND dateTime <= ?" % (obs_type, db_manager.table_name))
        start_vec, data_vec = [], []
        std_unit_system = None
        try:
            for ts, value, unit_system, interval_min in db_manager.genSql(
                    query, (timespan.start, timespan.stop)):
                if std_unit_system is None:
                    std_unit_system = unit_system
                start_vec.append(ts - interval_min * 60)
                data_vec.append(value)
        except Exception as e:
            log.info("Vane: raw series query failed for %s: %s", obs_type, e)
            return [], []
        if std_unit_system is None:
            return [], []
        unit, unit_group = weewx.units.getStandardUnitType(std_unit_system, obs_type)
        convert = self.generator.converter.convert
        data_vec = [convert((v, unit, unit_group))[0] if v is not None else None
                    for v in data_vec]
        return start_vec, data_vec

    def _series_json_day(self, timespan, db_manager, now_stamp=None):
        obj = {"period": "day"}
        if now_stamp is not None:
            obj["generated"] = now_stamp
        for obs in self._DAY_RAW_OBS:
            start_vec, data_vec = self._raw_series(obs, timespan, db_manager)
            obj[self._DAY_JSON_KEYS[obs]] = [start_vec, data_vec]
        for key, obs in (("rain", "rain"), ("et", "ET")):
            start_vec, data_vec = self._bucketed_aggregate(obs, "sum", timespan, db_manager, 1800)
            obj[key] = [start_vec, data_vec]
        return json.dumps(obj)

    WINDROSE_SECTORS = 16

    def _windrose_data(self, timespan, db_manager):
        """Bins raw archive windDir/windSpeed readings for this timespan
        into 16 compass sectors. No built-in WeeWX tag does this (confirmed
        in MOCKUP_REVIEW.md) — $span.wind.series() only gives a time
        series, not a directional histogram, so direct SQL over the
        archive table is the practical way to get per-record
        direction+speed pairs."""
        n = self.WINDROSE_SECTORS
        counts = [0] * n
        speed_sums = [0.0] * n
        calm = 0
        total = 0

        for wind_dir, wind_speed in db_manager.genSql(
                "SELECT windDir, windSpeed FROM %s "
                "WHERE dateTime > ? AND dateTime <= ? "
                "AND windSpeed IS NOT NULL" % db_manager.table_name,
                (timespan.start, timespan.stop)):
            total += 1
            if not wind_speed or wind_dir is None:
                calm += 1
                continue
            sector = int(((wind_dir + 11.25) % 360) // (360.0 / n))
            counts[sector] += 1
            speed_sums[sector] += wind_speed

        if total == 0:
            return {"sectors": [], "calm_pct": 0.0, "has_data": False}

        # Native archive unit -> this report's display unit (e.g. km/h),
        # converted once per sector average rather than per row.
        unit, group = weewx.units.getStandardUnitType(db_manager.std_unit_system, "windSpeed")
        max_count = max(counts) if counts else 0
        directions = self.generator.skin_dict.get("Units", {}).get("Ordinates", {}).get(
            "directions", weewx.units.DEFAULT_ORDINATE_NAMES)

        sectors = []
        for i in range(n):
            avg_speed_native = (speed_sums[i] / counts[i]) if counts[i] else 0.0
            avg_speed = self.generator.converter.convert((avg_speed_native, unit, group))[0]
            radius_frac = (counts[i] / max_count) if max_count else 0.0
            sectors.append({
                "label": directions[i] if i < len(directions) else "",
                "freq_pct": 100.0 * counts[i] / total,
                "avg_speed": avg_speed,
                "color": (self._wind_color(self._from_report_unit(avg_speed, "group_speed", "km_per_hour"))
                          if counts[i] else "transparent"),
                "path_d": self._wedge_path(i, n, radius_frac),
            })

        # 8 main-compass labels around the rim (N/NE/E/.../NW), same
        # placement math as _wind_vector_data's label_points — kept
        # separate (not shared data) since this rose has 16 sectors but
        # only wants 8 labels for legibility.
        label_points = []
        for i in range(8):
            x, y = self._compass_xy(i * 45.0, 140)
            idx = i * 2
            label_points.append({
                "label": directions[idx] if idx < len(directions) else "",
                "freq_pct": round(sectors[idx]["freq_pct"], 0) if idx < len(sectors) else 0,
                "x": round(x, 1), "y": round(y, 1), "value_y": round(y + 11, 1),
            })

        return {
            "sectors": sectors,
            "label_points": label_points,
            "calm_pct": 100.0 * calm / total,
            "has_data": True,
        }

    @staticmethod
    def _compass_xy(angle_deg, radius, cx=150.0, cy=150.0):
        """x,y for a point at `radius` from center at compass bearing
        `angle_deg` (0=N/up, clockwise) — shared by the windrose labels
        and the wind-vector radar so both use identical geometry."""
        rad = math.radians(angle_deg)
        return cx + radius * math.sin(rad), cy - radius * math.cos(rad)

    @staticmethod
    def _wedge_path(index, n_sectors, radius_frac, cx=150, cy=150, max_r=125, gap_deg=1.5):
        """SVG path for one windrose sector wedge, computed here (not in
        Cheetah, which has no trig) — compass bearing 0=N/up, clockwise,
        matching $obs.ordinal_compass conventions."""
        sector_width = 360.0 / n_sectors
        a0 = index * sector_width - sector_width / 2 + gap_deg / 2
        a1 = index * sector_width + sector_width / 2 - gap_deg / 2
        r = max(4.0, radius_frac * max_r)

        def point(angle_deg, radius):
            rad = math.radians(angle_deg)
            return cx + radius * math.sin(rad), cy - radius * math.cos(rad)

        x0, y0 = point(a0, r)
        x1, y1 = point(a1, r)
        return "M%.2f,%.2f L%.2f,%.2f A%.2f,%.2f 0 0,1 %.2f,%.2f Z" % (
            cx, cy, x0, y0, r, r, x1, y1)

    @staticmethod
    def _gauge_tick(value, lo, hi, cx=60.0, cy=60.0, r=50.0, half_len=9.0):
        """Straight radial tick/needle crossing the gauge track at the
        value's position — a genuine thin line (like a clock hand),
        unlike _gauge_pointer_arc's curved pill segment which reads as
        'a thick blob on the arc' rather than a clean position marker.

        Returns (path_d, frac) — same contract as _gauge_arc. value may be
        None (a sensor reading momentarily missing) — treated as the low
        end of the scale rather than raising, same spirit as
        _temp_color's None guard."""
        if value is None or hi <= lo:
            frac = 0.0
        else:
            frac = max(0.0, min(1.0, (value - lo) / (hi - lo)))

        angle = math.pi - math.pi * frac
        cos_a, sin_a = math.cos(angle), math.sin(angle)
        x0, y0 = cx + (r - half_len) * cos_a, cy - (r - half_len) * sin_a
        x1, y1 = cx + (r + half_len) * cos_a, cy - (r + half_len) * sin_a
        return "M%.2f,%.2f L%.2f,%.2f" % (x0, y0, x1, y1), frac

    @staticmethod
    def _gauge_range_band(range_lo, range_hi, lo, hi, cx=60.0, cy=60.0, r=50.0):
        """Arc segment from range_lo to range_hi (e.g. today's min/max),
        positioned on the FIXED lo..hi scale that the gray .gauge-track
        already represents — this is what actually answers "where does
        today's range sit", instead of _gauge_arc's fill-from-zero or
        _gauge_pointer_arc's single-value marker.

        Returns (path_d, (f0, f1)) — the fractions are handed back in
        case a caller wants them, though the template currently only
        uses path_d. range_lo/range_hi may be None (e.g. no reading yet
        today) — treated as the low end rather than raising."""
        if range_lo is None or hi <= lo:
            f0 = 0.0
        else:
            f0 = max(0.0, min(1.0, (range_lo - lo) / (hi - lo)))
        if range_hi is None or hi <= lo:
            f1 = 0.0
        else:
            f1 = max(0.0, min(1.0, (range_hi - lo) / (hi - lo)))

        a0 = math.pi - math.pi * f0
        a1 = math.pi - math.pi * f1
        x0, y0 = cx + r * math.cos(a0), cy - r * math.sin(a0)
        x1, y1 = cx + r * math.cos(a1), cy - r * math.sin(a1)
        if f1 <= f0:
            return "M%.2f,%.2f L%.2f,%.2f" % (x0, y0, x0, y0), (f0, f1)
        return ("M%.2f,%.2f A%.2f,%.2f 0 0,1 %.2f,%.2f" %
                (x0, y0, r, r, x1, y1)), (f0, f1)

    def _wind_vector_data(self, timespan, db_manager):
        """8-direction wind vector radar: average windSpeed vs average
        windGust per main compass point, overlaid as two polygons (same
        'no chart-library' approach as _windrose_data — this is a
        magnitude-by-direction view, not the frequency-by-direction view
        the windrose already gives, so it's a genuinely different question
        answered, not a re-skin of the same data)."""
        n = 8
        speed_sums = [0.0] * n
        speed_counts = [0] * n
        gust_sums = [0.0] * n
        gust_counts = [0] * n

        for wind_dir, wind_speed, wind_gust in db_manager.genSql(
                "SELECT windDir, windSpeed, windGust FROM %s "
                "WHERE dateTime > ? AND dateTime <= ? "
                "AND windDir IS NOT NULL" % db_manager.table_name,
                (timespan.start, timespan.stop)):
            sector = int(((wind_dir + 22.5) % 360) // 45)
            if wind_speed is not None:
                speed_sums[sector] += wind_speed
                speed_counts[sector] += 1
            if wind_gust is not None:
                gust_sums[sector] += wind_gust
                gust_counts[sector] += 1

        if not any(speed_counts):
            return {"has_data": False}

        unit, group = weewx.units.getStandardUnitType(db_manager.std_unit_system, "windSpeed")
        convert = self.generator.converter.convert
        avg_speeds = [convert((speed_sums[i] / speed_counts[i], unit, group))[0]
                      if speed_counts[i] else 0.0 for i in range(n)]
        avg_gusts = [convert((gust_sums[i] / gust_counts[i], unit, group))[0]
                     if gust_counts[i] else 0.0 for i in range(n)]

        # Ring scale: round the highest value up to a "nice" number so the
        # outer ring label isn't something like "23.7" (mirrors the
        # freq/avg_speed rounding already done for the windrose tooltip).
        scale_max = max(avg_speeds + avg_gusts + [1.0])
        magnitude = 10 ** math.floor(math.log10(scale_max))
        scale_max = math.ceil(scale_max / magnitude) * magnitude

        directions = self.generator.skin_dict.get("Units", {}).get("Ordinates", {}).get(
            "directions", weewx.units.DEFAULT_ORDINATE_NAMES)
        # The Ordinates list is 16-point (+"N/A" fallback); pick every
        # other one to get the 8 main compass labels for this radar.
        labels = [directions[i * 2] for i in range(n)]

        def point(angle_deg, radius):
            rad = math.radians(angle_deg)
            return 150 + radius * math.sin(rad), 150 - radius * math.cos(rad)

        def polygon(values):
            pts = [point(i * 45.0, (v / scale_max) * 125 if scale_max else 0.0)
                   for i, v in enumerate(values)]
            return " ".join("%.2f,%.2f" % p for p in pts)

        label_points = []
        for i, label in enumerate(labels):
            x, y = point(i * 45.0, 140)
            label_points.append({
                "label": label, "x": round(x, 1), "y": round(y, 1),
                "value_y": round(y + 11, 1),
                "speed": round(avg_speeds[i], 1), "gust": round(avg_gusts[i], 1),
            })

        # Per-direction marker dots (hoverable, unlike the bare polygon
        # outlines) — one pair per compass point so a tooltip can show
        # that direction's exact speed/gust instead of relying on the
        # slow/unstyled native SVG <title> hover.
        markers = []
        for i in range(n):
            sx, sy = point(i * 45.0, (avg_speeds[i] / scale_max) * 125 if scale_max else 0.0)
            gx, gy = point(i * 45.0, (avg_gusts[i] / scale_max) * 125 if scale_max else 0.0)
            markers.append({
                "label": labels[i],
                "speed": round(avg_speeds[i], 1),
                "gust": round(avg_gusts[i], 1),
                "speed_x": round(sx, 1), "speed_y": round(sy, 1),
                "gust_x": round(gx, 1), "gust_y": round(gy, 1),
            })

        return {
            "has_data": True,
            "label_points": label_points,
            "markers": markers,
            "scale_max": round(scale_max, 1),
            "speed_points": polygon(avg_speeds),
            "gust_points": polygon(avg_gusts),
        }

    # Fixed international rainfall-intensity bands (mm/day) — like wind
    # speed, this is an absolute meteorological scale (light/moderate/
    # heavy/violent rain), not climate-relative like temperature, so no
    # per-station override.
    RAIN_COLOR_STOPS = [
        (0.0, "transparent"),
        (0.2, "#1e3a5f"),
        (2.5, "#2f8bff"),
        (10.0, "#38bdf8"),
        (25.0, "#4ade80"),
        (50.0, "#fb923c"),
    ]

    @staticmethod
    def _weekday_iso(dt_raw):
        """Monday=1 .. Sunday=7, for the rain calendar heatmap's grid
        column placement (archive.html.tmpl) — plain date math, kept out
        of Cheetah since it has no time/calendar module access."""
        return time.localtime(dt_raw).tm_wday + 1

    @staticmethod
    def _month_name(dt_raw):
        """English full month name for a timestamp, meant to go through
        $gettext() in the template. Not strftime('%B'): that follows the
        server's system locale (often C/English), not the report's lang."""
        return MONTH_FULL_NAMES[time.localtime(dt_raw).tm_mon]

    @classmethod
    def _rain_color(cls, value, unit_name="mm"):
        """Map a rain amount to one of the fixed mm/day colour bands.

        Templates pass the value in the report's configured rain unit
        (e.g. inch for an imperial report), while RAIN_COLOR_STOPS is
        expressed in mm, so convert before comparing.
        """
        if value is None or value <= 0:
            return "transparent"
        try:
            mm = weewx.units.convert((value, unit_name, "group_rain"), "mm")[0]
        except Exception:
            mm = value
        color = cls.RAIN_COLOR_STOPS[1][1]
        for threshold, hex_color in cls.RAIN_COLOR_STOPS:
            if mm >= threshold:
                color = hex_color
        return color

    @staticmethod
    def _rain_format(unit_name):
        """Decimal places for rain amounts: inches need 0.01 resolution."""
        return "%.2f" if unit_name == "inch" else "%.1f"

    @classmethod
    def _rain_display(cls, value, unit_name):
        """Format a rain amount for display in the report's rain unit."""
        return locale.format_string(cls._rain_format(unit_name), value if value is not None else 0)

    def _last_rain(self, timespan, db_manager):
        """Time elapsed since rain was last recorded (long form, e.g.
        '6 hours, 25 minutes'), for the rain-week tile. Equivalent to
        weewx-time_since's $time_since('rain>0') but inline — no point
        depending on a 2-star, installer-less third-party extension for
        one SQL lookup.
        """
        row = db_manager.getSql(
            "SELECT dateTime FROM %s WHERE rain > 0 AND dateTime <= %d "
            "ORDER BY dateTime DESC LIMIT 1" % (db_manager.table_name, timespan.stop))
        if not row:
            return None
        delta_vt = weewx.units.ValueTuple(timespan.stop - row[0], 'second', 'group_deltatime')
        return weewx.units.ValueHelper(delta_vt, context='day',
                                        formatter=self.generator.formatter,
                                        converter=self.generator.converter).long_form(
            format_string="%(day)d%(day_label)s, %(hour)d%(hour_label)s, %(minute)d%(minute_label)s")

    def _lightning_mode(self, timespan, db_manager):
        """Decides where the dashboard's lightning tile gets its data from
        (skin.conf [Vane][[Lightning]]):
          auto  - local archive data if any station/sensor populated it
                  this timespan, else fall back to api_url if configured
          local - local archive data only, never call api_url
          api   - always call api_url, ignore local data
          none  - tile hidden

        Deliberately generic: Vane's core never hardcodes a specific
        provider (e.g. ontladingen.nl) — see THEME_PLAN.md "Personal
        integrations are a separate plugin". A configured api_url must
        return Vane's fixed minimal JSON shape; adapting a provider's own
        response shape to that is the plugin's job, not this file's.
        Returns 'local' or 'none' for the template to drive via WeeWX's
        own $day.lightning_strike_count tag (proper unit-aware aggregation);
        'api' data (if any) is set on self._vane_lightning_api instead,
        since it doesn't come through WeeWX's unit system at all.
        """
        self._vane_lightning_api = None
        cfg = self.generator.skin_dict.get("Vane", {}).get("Lightning", {})
        source = cfg.get("source", "auto")

        if source == "none":
            return "none"

        if source in ("auto", "local"):
            has_local = False
            try:
                row = db_manager.getSql(
                    "SELECT 1 FROM %s WHERE dateTime > ? AND dateTime <= ? "
                    "AND lightning_strike_count IS NOT NULL LIMIT 1" % db_manager.table_name,
                    (timespan.start, timespan.stop))
                has_local = row is not None
            except Exception as e:
                log.info("Vane: local lightning check failed: %s", e)
            if has_local:
                return "local"
            if source == "local":
                return "none"

        # source == 'api', or 'auto' falling back after no local data
        api_url = (cfg.get("api_url") or "").strip()
        if not api_url:
            return "none"
        self._vane_lightning_api = self._fetch_lightning_api(
            api_url, cfg.get("api_timeout", "5"))
        return "api" if self._vane_lightning_api else "none"

    @staticmethod
    def _fetch_lightning_api(url, timeout):
        """GETs `url` and expects a JSON body of the shape
        {"strikes": <int>, "avg_distance_km": <float or null>} — Vane's
        fixed, provider-agnostic contract (see _lightning_mode)."""
        try:
            with urllib.request.urlopen(url, timeout=float(timeout)) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            return {
                "strikes": int(data.get("strikes", 0)),
                "avg_distance_km": data.get("avg_distance_km"),
            }
        except Exception as e:
            log.info("Vane: lightning api_url fetch failed: %s", e)
            return None

    def _warnings_mode(self, timespan, db_manager):
        """Decides whether the dashboard's weather-warnings banner is shown
        (skin.conf [Vane][[Warnings]]):
          auto - show if api_url is configured, else hide
          api  - same as auto (kept for naming parity with [[Lightning]])
          none - never show the banner

        Deliberately generic, same pattern as _lightning_mode: Vane's core
        never hardcodes a specific provider (KNMI, DWD, ...) — see
        THEME_PLAN.md "Personal integrations are a separate plugin". A
        configured api_url must return Vane's fixed minimal JSON shape;
        adapting a provider's own response/parsing to that is the plugin's
        job (e.g. a small KNMI adapter reusing an existing warnings
        parser), not this file's. Icons/animation stay Vane's own — no
        provider map/icon images.
        """
        self._vane_warnings = []
        cfg = self.generator.skin_dict.get("Vane", {}).get("Warnings", {})
        source = cfg.get("source", "auto")
        if source == "none":
            return "none"

        api_url = (cfg.get("api_url") or "").strip()
        if not api_url:
            return "none"
        self._vane_warnings = self._fetch_warnings_api(
            api_url, cfg.get("api_timeout", "5")) or []
        return "api" if self._vane_warnings else "none"

    @staticmethod
    def _fetch_warnings_api(url, timeout):
        """GETs `url` and expects a JSON body of the shape
        {"warnings": [{"severity": "minor|moderate|severe|extreme",
        "color": "yellow|orange|red", "headline": <str>,
        "description": <str or null>, "onset": <ISO8601 or null>,
        "expires": <ISO8601 or null>, "areas": [<str>, ...]}, ...]} —
        Vane's fixed, provider-agnostic contract (see _warnings_mode).
        ISO8601 rather than epoch seconds because that's what a plain
        JSON warnings API naturally returns (this is also, verbatim, the
        shape KNMI-warnings adapters like ontladingen.nl's /api/warnings
        already produce — no bespoke per-provider glue needed for that
        one). Converted to epoch here so the template can keep using
        $vane_fmt_ts like every other Vane timestamp. Entries missing
        severity or headline are dropped rather than rejecting the whole
        response, so one malformed entry from a provider doesn't blank
        the entire banner."""
        try:
            with urllib.request.urlopen(url, timeout=float(timeout)) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            warnings = []
            for w in data.get("warnings", []):
                if not w.get("severity") or not w.get("headline"):
                    continue
                warnings.append({
                    "severity": w.get("severity"),
                    "color": w.get("color"),
                    "headline": w.get("headline"),
                    "description": w.get("description"),
                    "areas": w.get("areas") or [],
                    "onset": VaneExtras._iso_to_epoch(w.get("onset")),
                    "expires": VaneExtras._iso_to_epoch(w.get("expires")),
                })
            return warnings
        except Exception as e:
            log.info("Vane: warnings api_url fetch failed: %s", e)
            return None

    @staticmethod
    def _iso_to_epoch(s):
        """ISO8601 string (optionally 'Z'-suffixed) -> epoch seconds, or
        None. datetime.fromisoformat() doesn't accept a bare 'Z' before
        Python 3.11, which is why this doesn't just call it directly."""
        if not s:
            return None
        try:
            return datetime.datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
        except (ValueError, TypeError):
            return None

    def _mqtt_config_json(self):
        """Builds the window.VANE_MQTT config as a JSON string, so
        broker_ws_url/username/password from skin.conf land in the page
        safely encoded instead of being spliced into a JS string literal
        by Cheetah (which doesn't escape quotes or `</script>`)."""
        vane_config = self.generator.skin_dict.get("Vane", {})
        mqtt_config = vane_config.get("MQTT", {})
        if str(mqtt_config.get("enable", "false")).lower() != "true":
            return None

        payload = {
            "enable": True,
            "brokerWsUrl": mqtt_config.get("broker_ws_url", ""),
            "topic": mqtt_config.get("topic", ""),
            "username": mqtt_config.get("username", ""),
            "password": mqtt_config.get("password", ""),
        }
        # json.dumps doesn't escape '/', so a broker URL or password
        # containing "</script>" could still break out of the <script>
        # block; escape that sequence explicitly.
        return json.dumps(payload).replace("</", "<\\/")

    def _language_name(self, lcode):
        """Display name for the language <select> — skin.conf
        [Vane][[LanguageNames]] wins when it has an entry (override, or a
        code the built-in LANGUAGE_NAMES table doesn't know at all),
        otherwise the built-in table, otherwise just the bare code
        uppercased (still functional, just less pretty) rather than
        erroring out for a language nobody's added a name for yet."""
        vane_config = self.generator.skin_dict.get("Vane", {})
        override = vane_config.get("LanguageNames", {})
        if lcode in override:
            return override[lcode]
        return LANGUAGE_NAMES.get(lcode, lcode.upper())

    @staticmethod
    def _language_flag(lcode):
        """Flag-icons country code for lcode's flag icon (see FLAG_CODES),
        or None if this language has no flag mapping — the template treats
        that as "skip the icon", not an error, so an unmapped custom
        language degrades to text-only rather than breaking."""
        return FLAG_CODES.get(lcode)

    def _dashboard_plugins_html(self):
        """Reads plugins/<name>.inc for each name in skin.conf
        [Vane][[Plugins]] dashboard_plugins, silently skipping any name
        whose file doesn't exist (no error — see THEME_PLAN.md "Personal
        integrations are a separate plugin": Vane's core ships this
        mechanism and an empty slot, never a concrete plugin file).

        Read directly here rather than via Cheetah's #include, which
        can't conditionally include a file based on os.path.exists()
        without extra imports of its own — this keeps the template side
        a single #if/$var pair instead of an untested Cheetah construct.
        """
        vane_config = self.generator.skin_dict.get("Vane", {})
        names_raw = vane_config.get("Plugins", {}).get("dashboard_plugins", "")
        names = [n.strip() for n in names_raw.split(",") if n.strip()]
        if not names:
            return ""

        skin_dir = os.path.join(
            self.generator.config_dict["WEEWX_ROOT"],
            self.generator.config_dict["StdReport"]["SKIN_ROOT"],
            self.generator.skin_dict.get("skin", "Vane"))

        parts = []
        for name in names:
            inc_path = os.path.join(skin_dir, "plugins", "%s.inc" % name)
            try:
                with open(inc_path, "r", encoding="utf-8") as f:
                    parts.append(f.read())
            except OSError:
                log.info("Vane: dashboard plugin '%s' not found (%s), skipping",
                          name, inc_path)
        return "\n".join(parts)

    # Fields covered by the live-update path (dashboard polling/MQTT, see
    # static/js/dashboard-live.js): only genuinely instantaneous readings
    # that a single archive record naturally provides. Daily aggregates
    # (rain today, pressure trend, sun/lightning) deliberately stay on
    # the normal per-archive-interval full-page regeneration instead —
    # they don't need second-level freshness and correctly computing
    # them here would mean re-querying spans that $day/$trend already
    # handle properly in the template.
    _LIVE_FIELDS = [
        ("outTemp", "%.1f"),
        ("appTemp", "%.1f"),
        ("outHumidity", "%.0f"),
        ("barometer", "%.1f"),
        ("windSpeed", "%.0f"),
        ("windGust", "%.0f"),
        ("UV", "%.0f"),
        ("radiation", "%.0f"),
        ("luminosity", "%.0f"),
    ]

    def _current_conditions_json(self, record):
        """Pre-formatted current-conditions values for the dashboard's
        live polling/MQTT update path. Built here (not directly in
        data/current.json.tmpl) so the exact same ValueHelper.format()
        calls run as in index.html.tmpl — a live update must render
        identically to a full page regeneration, not a JS
        reimplementation of the formatting/unit-conversion rules."""
        if not record:
            return "{}"

        out = {"generated": record.get("dateTime")}
        for key, format_string in self._LIVE_FIELDS:
            if record.get(key) is None:
                out[key] = None
                continue
            helper = weewx.units.ValueHelper(
                weewx.units.as_value_tuple(record, key),
                context="current",
                formatter=self.generator.formatter,
                converter=self.generator.converter,
            )
            if key == "barometer":
                format_string = self._pressure_format()
            out[key] = helper.format(add_label=False, format_string=format_string)

        wind_dir = record.get("windDir")
        out["windDirCompass"] = None
        if wind_dir is not None:
            out["windDirCompass"] = weewx.units.ValueHelper(
                (wind_dir, "degree_compass", "group_direction"),
                context="current",
                formatter=self.generator.formatter,
                converter=self.generator.converter,
            ).ordinal_compass()

        return json.dumps(out)

    def _almanac_at(self, ts):
        """A fresh weewx.almanac.Almanac for an arbitrary timestamp — the
        built-in $almanac tag (weewx.cheetahgenerator.Almanac) is always
        pinned to the report's generation time, so anything needing a
        DIFFERENT day (e.g. a full year of day lengths) has to build its
        own instance the same way that class does internally."""
        altitude_m = weewx.units.convert(self.generator.stn_info.altitude_vt, "meter")[0]
        return weewx.almanac.Almanac(
            ts,
            self.generator.stn_info.latitude_f,
            self.generator.stn_info.longitude_f,
            altitude=altitude_m)

    # Phase index 0..7 (same order as $almanac.moon_index) -> English
    # $gettext key, so Venus/Mercury phases translate like everything else.
    PHASE_KEYS = ["New", "Waxing crescent", "First quarter", "Waxing gibbous",
                  "Full", "Waning gibbous", "Last quarter", "Waning crescent"]
    PLANETS = [("mercury", "Mercury"), ("venus", "Venus"), ("mars", "Mars"),
               ("jupiter", "Jupiter"), ("saturn", "Saturn")]

    @staticmethod
    def _num(value, decimals=1):
        """A number for display, with the same decimal separator as the
        values WeeWX formats itself. Never use this for SVG coordinates."""
        return locale.format_string("%.*f", (decimals, value))

    @staticmethod
    def _fmt_ts(ts, fmt="%H:%M"):
        """strftime for a raw timestamp (or '–' for None) — for values that
        come out of Python as plain numbers rather than ValueHelpers."""
        if ts is None:
            return "–"
        try:
            return time.strftime(fmt, time.localtime(float(ts)))
        except (TypeError, ValueError, OverflowError):
            return "–"

    @staticmethod
    def _skyfield_active():
        """True once the optional weewx-skyfield-almanac extension is
        installed AND has finished loading its ephemeris (that can take a
        few archive intervals after a WeeWX start). Vane never requires it:
        without it, the extra almanac content is simply not rendered."""
        for alm_type in getattr(weewx.almanac, "almanacs", []):
            if type(alm_type).__name__ == "SkyfieldAlmanacType":
                try:
                    return bool(alm_type.hasExtras)
                except Exception:
                    return False
        return False

    @classmethod
    def _skymap_active(cls):
        """True when the optional weewx-skymap-almanac extension (which
        builds on weewx-skyfield-almanac) is installed and ready: it
        registers a SkymapSubalmanacType in the Skyfield extension's
        `subalmanacs` list. Enables $almanac.skymap / .moon_symbol."""
        if not cls._skyfield_active():
            return False
        mod = sys.modules.get("user.skyfieldalmanac")
        return any(type(s).__name__ == "SkymapSubalmanacType"
                   for s in getattr(mod, "subalmanacs", []))

    def _skyfield_extras(self, timespan):
        """Extra almanac content that only the Skyfield almanac provides
        (PyEphem has none of it): Moon perigee/apogee incl. supermoon,
        Earth perihelion/aphelion, constellations, Venus/Mercury phases,
        planet rise/set, solar time. None when Skyfield isn't active.
        Cached per generator run — get_extension_list() runs per file."""
        if not self._skyfield_active():
            return None
        stamp = int(timespan.stop // 60)
        cached = getattr(self, "_skyfield_cache", None)
        if cached and cached[0] == stamp:
            return cached[1]

        alm = self._almanac_at(timespan.stop)
        out = {"events": [], "planets": [], "skymap": self._skymap_active()}

        def safe(fn):
            try:
                return fn()
            except Exception as e:
                log.debug("Vane: skyfield value unavailable: %s", e)
                return None

        out["moon_constellation"] = safe(lambda: str(alm.moon.constellation))
        out["sun_constellation"] = safe(lambda: str(alm.sun.constellation))
        dist = safe(lambda: float(alm.moon.dist))  # km
        if dist:
            unit = self._report_unit("group_distance")
            shown = self._to_report_unit(dist, "km", "group_distance")
            # No-break space as thousands separator: "." or "," would read
            # as a decimal point in some of the languages.
            out["moon_distance"] = "{:,}".format(int(round(shown))).replace(",", "\u00a0") + \
                self.generator.formatter.get_label_string(unit)
        else:
            out["moon_distance"] = None

        full = safe(lambda: float(alm.next_full_moon.raw))
        perigee = safe(lambda: float(alm.next_perigee_moon.raw))
        # "Supermoon": a full moon within ~1.5 days of perigee.
        out["supermoon"] = bool(full and perigee and abs(full - perigee) < 1.5 * 86400)
        out["supermoon_ts"] = full if out["supermoon"] else None
        for key, attr in (("Moon closest (perigee)", "next_perigee_moon"),
                          ("Moon farthest (apogee)", "next_apogee_moon"),
                          ("Earth closest to the Sun (perihelion)", "next_perihelion"),
                          ("Earth farthest from the Sun (aphelion)", "next_aphelion")):
            ts = safe(lambda a=attr: float(getattr(alm, a).raw))
            if ts:
                out["events"].append({"label": key, "ts": ts})
        out["events"].sort(key=lambda e: e["ts"])

        for body, label in self.PLANETS:
            p = {"label": label,
                 "rise": safe(lambda b=body: getattr(alm, b).rise.raw),
                 "set": safe(lambda b=body: getattr(alm, b).set.raw),
                 "up": safe(lambda b=body: float(getattr(alm, b).alt) > 0),
                 "phase": None, "fullness": None}
            if body in ("venus", "mercury"):
                idx = safe(lambda b=body: int(getattr(alm, b + "_index")))
                if idx is not None:
                    p["phase"] = self.PHASE_KEYS[idx & 7]
                full_pct = safe(lambda b=body: float(getattr(getattr(alm, b), b + "_fullness")))
                if full_pct is not None:
                    p["fullness"] = int(round(full_pct))
            out["planets"].append(p)

        # solar_time = hour angle of the Sun counted from midnight, degrees.
        sol = safe(lambda: float(alm.solar_time))
        if sol is not None:
            minutes = int(round(sol / 15.0 * 60)) % (24 * 60)
            out["solar_time"] = "%02d:%02d" % (minutes // 60, minutes % 60)
        else:
            out["solar_time"] = None
        eot = safe(lambda: float(alm.equation_of_time.raw))  # seconds
        if eot is not None:
            sign = "+" if eot >= 0 else "-"
            eot = abs(int(round(eot)))
            out["equation_of_time"] = "%s%dm %02ds" % (sign, eot // 60, eot % 60)
        else:
            out["equation_of_time"] = None

        self._skyfield_cache = (stamp, out)
        return out

    def _sun_arc_data(self, timespan):
        """Real sun-elevation arc for today, sampled between sunrise and
        sunset (not a stylized generic dome — the whole point of this
        card is to show today's *actual* sun path, including where the
        sun genuinely is right now). Cheap enough not to bother thinning:
        365 full days of rise/set benchmarked at ~30ms, ~50 altitude
        samples for one day is negligible in comparison."""
        now = timespan.stop
        alm = self._almanac_at(now)
        rise = alm.sun.rise.raw
        set_ = alm.sun.set.raw
        if rise is None or set_ is None or set_ <= rise:
            return {"has_data": False}

        n = 48
        samples = []
        for i in range(n + 1):
            t = rise + (set_ - rise) * i / n
            samples.append((t, self._almanac_at(t).sun.alt))
        peak_alt = max(alt for _, alt in samples)
        peak_alt = max(peak_alt, 1.0)  # guard against div-by-zero at very low sun angles

        width, height, pad_top = 600.0, 200.0, 20.0
        baseline_y = height - pad_top

        def point(t, alt):
            x = (t - rise) / (set_ - rise) * width
            y = baseline_y - max(alt, 0.0) / peak_alt * (baseline_y - pad_top)
            return x, y

        path_d = "M" + " L".join("%.1f,%.1f" % point(t, a) for t, a in samples)

        dot = None
        if rise <= now <= set_:
            now_alt = self._almanac_at(now).sun.alt
            x, y = point(now, now_alt)
            dot = {"x": round(x, 1), "y": round(y, 1)}

        transit = alm.sun.transit.raw
        peak_altitude = (int(round(self._almanac_at(transit).sun.alt, 0))
                          if transit is not None else None)

        return {
            "has_data": True,
            "path_d": path_d,
            "width": width,
            "height": height,
            "baseline_y": baseline_y,
            "dot": dot,
            "peak_altitude": peak_altitude,
        }

    # (attribute name on Almanac, "started" gettext key, "event name"
    # gettext key) — two separate whole-phrase keys per season since
    # word order/compounding differs by language (Dutch "Winterzonnewende"
    # is one compound word, English "Winter solstice" is two — these
    # can't be built by concatenating a season name with a translated
    # "equinox"/"solstice" word). Northern-hemisphere naming; a Southern-
    # hemisphere station gets correct dates with swapped season names,
    # which is a lang/*.conf labeling concern, not something this code
    # needs to branch on.
    _SEASON_EVENTS = [
        ("vernal_equinox", "Spring started", "Spring equinox"),
        ("summer_solstice", "Summer started", "Summer solstice"),
        ("autumnal_equinox", "Autumn started", "Autumn equinox"),
        ("winter_solstice", "Winter started", "Winter solstice"),
    ]

    def _season_events(self, timespan):
        """Which season most recently started, and which starts next —
        picked generically (closest past / closest future event) rather
        than assuming a specific current season, so this works the same
        in any hemisphere or time of year."""
        alm = self._almanac_at(timespan.stop)
        now = timespan.stop

        past = []
        future = []
        for attr, started_label, event_label in self._SEASON_EVENTS:
            prev_vh = getattr(alm, "previous_" + attr)
            next_vh = getattr(alm, "next_" + attr)
            if prev_vh.raw is not None:
                past.append((prev_vh.raw, started_label))
            if next_vh.raw is not None:
                future.append((next_vh.raw, event_label))

        most_recent_past = max(past, key=lambda p: p[0]) if past else None
        nearest_future = min(future, key=lambda f: f[0]) if future else None

        date_format = self.generator.skin_dict.get("Vane", {}).get(
            "DateFormats", {}).get("archive_day", "%m-%d")

        return {
            "past_date_str": (time.strftime(date_format, time.localtime(most_recent_past[0]))
                               if most_recent_past else None),
            "past_time_str": (time.strftime("%H:%M", time.localtime(most_recent_past[0]))
                               if most_recent_past else None),
            "past_label": most_recent_past[1] if most_recent_past else None,
            "future_date_str": (time.strftime(date_format, time.localtime(nearest_future[0]))
                                 if nearest_future else None),
            "future_time_str": (time.strftime("%H:%M", time.localtime(nearest_future[0]))
                                 if nearest_future else None),
            "future_label": nearest_future[1] if nearest_future else None,
            "future_days": (round((nearest_future[0] - now) / 86400.0)
                             if nearest_future else None),
        }

    def _day_length_year_data(self, timespan):
        """Day length (sunrise to sunset) for every day of the current
        calendar year — the actual informative content of the
        day-length-through-the-year chart, so (unlike the sun-arc's
        decorative dome) this one needs the real per-day computation,
        not a stylized shape.

        Cost: ~0.1 s for 365 days with PyEphem, but ~2 s with the Skyfield
        almanac — and get_extension_list() runs for EVERY generated file
        (~30 s per report). The result only depends on the date, so it's
        cached at module level: computed once per day per language."""
        now = timespan.stop
        lat = self.generator.stn_info.latitude_f
        lon = self.generator.stn_info.longitude_f
        altitude_m = weewx.units.convert(self.generator.stn_info.altitude_vt, "meter")[0]

        now_local = time.localtime(now)
        date_format = self.generator.skin_dict.get("Vane", {}).get(
            "DateFormats", {}).get("archive_day", "%m-%d")
        cache_key = (now_local.tm_year, now_local.tm_yday, lat, lon, altitude_m, date_format)
        cached = _DAY_LENGTH_CACHE.get(cache_key)
        if cached is not None:
            return cached
        result = self._compute_day_length_year(now_local, lat, lon, altitude_m, date_format)
        _DAY_LENGTH_CACHE.clear()  # keep only today's entries
        _DAY_LENGTH_CACHE[cache_key] = result
        return result

    def _compute_day_length_year(self, now_local, lat, lon, altitude_m, date_format):
        year = now_local.tm_year
        is_leap = year % 4 == 0 and (year % 100 != 0 or year % 400 == 0)
        n_days = 366 if is_leap else 365
        # Local noon on Jan 1st, so DST transitions later in the year
        # can't shift a given day's index by falling on the wrong side
        # of midnight.
        jan1_noon = time.mktime((year, 1, 1, 12, 0, 0, 0, 0, -1))

        lengths_hours = []
        for i in range(n_days):
            alm = weewx.almanac.Almanac(jan1_noon + i * 86400, lat, lon, altitude=altitude_m)
            rise = alm.sun.rise.raw
            set_ = alm.sun.set.raw
            if rise is not None and set_ is not None and set_ > rise:
                lengths_hours.append((set_ - rise) / 3600.0)
            else:
                # Polar day/night edge case at extreme latitudes — no
                # sunrise/sunset that day.
                lengths_hours.append(0.0)

        max_hours = max(lengths_hours)
        min_hours = min(lengths_hours)
        max_i = lengths_hours.index(max_hours)
        min_i = lengths_hours.index(min_hours)

        today_i = min(now_local.tm_yday - 1, n_days - 1)
        today_hours = lengths_hours[today_i]
        yesterday_hours = lengths_hours[today_i - 1] if today_i > 0 else lengths_hours[-1]
        delta_seconds = (today_hours - yesterday_hours) * 3600.0

        width, height, pad_top = 600.0, 160.0, 12.0
        usable_h = height - pad_top

        def point(i, hours):
            x = i / (n_days - 1) * width
            y = pad_top + usable_h * (1 - hours / max_hours) if max_hours else height
            return x, y

        pts = [point(i, h) for i, h in enumerate(lengths_hours)]
        path_d = "M" + " L".join("%.1f,%.1f" % p for p in pts)
        area_d = path_d + " L%.1f,%.1f L0,%.1f Z" % (width, height, height)
        today_x, today_y = point(today_i, today_hours)

        def hm(hours):
            h = int(hours)
            m = int(round((hours - h) * 60))
            if m == 60:
                h, m = h + 1, 0
            return h, m

        today_h, today_m = hm(today_hours)
        max_h, max_m = hm(max_hours)
        min_h, min_m = hm(min_hours)
        delta_sign = "-" if delta_seconds < 0 else "+"
        delta_m, delta_s = divmod(int(round(abs(delta_seconds))), 60)

        return {
            "path_d": path_d,
            "area_d": area_d,
            "width": width,
            "height": height,
            "today_x": round(today_x, 1),
            "today_y": round(today_y, 1),
            # Percentage position for an HTML (not SVG) marker dot — the
            # chart's SVG uses preserveAspectRatio="none" (fixed height,
            # full-width stretch), which scales x/y non-uniformly and
            # turns an SVG <circle> into a visible ellipse. A plain HTML
            # div positioned by percentage and sized in real pixels stays
            # perfectly round regardless of that stretch.
            "today_x_pct": round(100.0 * today_x / width, 2),
            "today_y_pct": round(100.0 * today_y / height, 2),
            "today_h": today_h,
            "today_m": today_m,
            "delta_sign": delta_sign,
            "delta_m": delta_m,
            "delta_s": delta_s,
            "max_h": max_h,
            "max_m": max_m,
            "max_date_str": time.strftime(date_format, time.localtime(jan1_noon + max_i * 86400)),
            "min_h": min_h,
            "min_m": min_m,
            "min_date_str": time.strftime(date_format, time.localtime(jan1_noon + min_i * 86400)),
        }

    MOON_ICONS = [
        "moon-new", "moon-waxing-crescent", "moon-first-quarter",
        "moon-waxing-gibbous", "moon-full", "moon-waning-gibbous",
        "moon-last-quarter", "moon-waning-crescent",
    ]

    @classmethod
    def _moon_icon(cls, moon_index):
        """moon_index comes from $almanac.moon_index (0-7, language-
        independent — don't parse the translated $almanac.moon_phase
        text)."""
        try:
            return cls.MOON_ICONS[int(moon_index) & 7]
        except (TypeError, ValueError):
            return "moon-full"

    def _run_command(self, cmd, timeout=5):
        """Runs an arbitrary shell command configured in skin.conf and
        returns its stdout, or None on any failure (not configured,
        missing binary, timeout, non-zero exit). Vane's core only ever
        parses the OUTPUT format of these commands, never assumes what
        the command itself is (journalctl, vcgencmd, tail, ...) — same
        provider-agnostic pattern as [Vane][[Lightning]] api_url and
        [Vane][[MQTT]] broker_ws_url: the specific host/OS integration
        is something the installer configures, not something the
        publishable skin hardcodes."""
        if not cmd:
            return None
        try:
            result = subprocess.run(
                cmd, shell=True, capture_output=True, text=True, timeout=timeout)
            if result.returncode != 0:
                log.info("Vane: telemetry command failed (rc=%s): %s", result.returncode, cmd)
                return None
            return result.stdout
        except Exception as e:
            log.info("Vane: telemetry command error running '%s': %s", cmd, e)
            return None

    # WeeWX's own standard log lines for StdRESTful uploaders (see
    # weewx/restx.py RESTThread — every uploader, WOW/Wunderground/
    # PWSweather/Windy/CWOP/..., logs through this same base class), not
    # a format Vane invents or ties to one specific provider.
    _RESTX_PUBLISHED_RE = re.compile(r'(\S+): Published record\b')
    # Matches weeutil.weeutil.timestamp_to_string()'s exact format
    # ("2026-09-29 03:30:00 CEST (1790645700)") explicitly, rather than
    # a generic "up to the last colon" — the record's own timestamp
    # contains colons too, and so can the failure reason itself (e.g.
    # "HTTP Error 503: Service Unavailable"), so neither the first nor
    # the last colon in the line reliably marks the boundary.
    _RESTX_FAILED_RE = re.compile(
        r'(\S+): Failed to publish record '
        r'\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} \S+ \(\d+\):\s*(.+)$')

    def _telemetry_services(self):
        """Parses recent WeeWX log lines (skin.conf [Vane][[Telemetry]]
        log_command — fully generic, see _run_command) for per-service
        upload status, and keeps the same raw lines for the system-log
        display. Both are simply absent (no error) if log_command isn't
        configured or the command fails."""
        cfg = self.generator.skin_dict.get("Vane", {}).get("Telemetry", {})
        text = self._run_command((cfg.get("log_command") or "").strip())
        if text is None:
            return {"has_data": False, "services": [], "log_lines": []}

        max_lines = int(cfg.get("log_max_lines", 12))
        lines = [l for l in text.splitlines() if l.strip()]

        services = {}
        for line in lines:
            m = self._RESTX_FAILED_RE.search(line)
            if m:
                services[m.group(1)] = {"ok": False, "detail": m.group(2).strip()}
                continue
            m = self._RESTX_PUBLISHED_RE.search(line)
            if m:
                services[m.group(1)] = {"ok": True, "detail": None}

        service_list = [{"name": name, "ok": info["ok"], "detail": info["detail"]}
                         for name, info in sorted(services.items())]

        return {
            "has_data": True,
            "services": service_list,
            "log_lines": lines[-max_lines:] if max_lines > 0 else lines,
        }

    _FIRST_NUMBER_RE = re.compile(r'[-+]?\d*\.?\d+')

    def _power_voltage(self):
        """Reads a single voltage number from skin.conf
        [Vane][[Telemetry]] power_voltage_command output — deliberately
        just 'run this command, extract the first number', not tied to
        any specific board (Raspberry Pi vcgencmd, or anything else the
        installer's own hardware provides)."""
        cfg = self.generator.skin_dict.get("Vane", {}).get("Telemetry", {})
        text = self._run_command((cfg.get("power_voltage_command") or "").strip())
        if text is None:
            return None
        m = self._FIRST_NUMBER_RE.search(text)
        return float(m.group(0)) if m else None

    def _storage_info(self):
        """Database file size + host disk usage — pure Python stdlib
        (os.path/shutil), portable across OSes, unlike the log/power
        commands above. Only meaningful for a SQLite binding (a file);
        gracefully returns None for MySQL/other backends, where a
        single 'database file size' doesn't apply."""
        try:
            config_dict = self.generator.config_dict
            binding = self.generator.skin_dict.get("data_binding", "wx_binding")
            db_key = config_dict["DataBindings"][binding]["database"]
            db_section = config_dict["Databases"][db_key]
            db_type = db_section.get("database_type", "SQLite")
            if "sqlite" not in db_type.lower():
                return None
            sqlite_root = config_dict["DatabaseTypes"][db_type]["SQLITE_ROOT"]
            db_path = os.path.join(config_dict["WEEWX_ROOT"], sqlite_root,
                                    db_section["database_name"])
            size_mb = os.path.getsize(db_path) / (1024.0 * 1024.0)
            total, used, _free = shutil.disk_usage(os.path.dirname(db_path))
            return {
                "db_size_mb": size_mb,
                "disk_total_gb": total / (1024.0 ** 3),
                "disk_used_pct": (used / total * 100.0) if total else None,
            }
        except Exception as e:
            log.info("Vane: storage info unavailable: %s", e)
            return None

    @staticmethod
    def _record_count(db_manager):
        try:
            row = db_manager.getSql("SELECT COUNT(*) FROM %s" % db_manager.table_name)
            return row[0] if row else None
        except Exception:
            return None

    def _archive_history(self, db_manager):
        """Extracts monthly and yearly summaries across all recorded history.
        Returns a list of year dicts in descending order."""
        if not db_manager:
            return []

        try:
            t_unit, t_group = weewx.units.getStandardUnitType(db_manager.std_unit_system, "outTemp")
            r_unit, r_group = weewx.units.getStandardUnitType(db_manager.std_unit_system, "rain")
            w_unit, w_group = weewx.units.getStandardUnitType(db_manager.std_unit_system, "windSpeed")
        except Exception:
            t_unit = t_group = r_unit = r_group = w_unit = w_group = None

        def conv(val, u, g):
            if val is None or u is None or g is None:
                return val
            try:
                return self.generator.converter.convert((val, u, g))[0]
            except Exception:
                return val

        # Cached per generator run: get_extension_list() runs once per
        # generated FILE (every template, every archive-YYYY-MM page), and
        # this result only changes when new data arrives.
        try:
            stamp = db_manager.lastGoodStamp()
        except Exception:
            pass
        cached = getattr(self, "_archive_history_cache", None)
        if cached and cached[0] == stamp:
            return cached[1]

        try:
            db_type = db_manager.connection.dbtype.lower()
        except Exception:
            db_type = "sqlite"
        if "mysql" in db_type:
            yr_expr = "YEAR(FROM_UNIXTIME(dateTime))"
            mo_expr = "MONTH(FROM_UNIXTIME(dateTime))"
        else:
            yr_expr = "strftime('%Y', dateTime, 'unixepoch', 'localtime')"
            mo_expr = "strftime('%m', dateTime, 'unixepoch', 'localtime')"

        month_names = {
            1: "Jan", 2: "Feb", 3: "Mar", 4: "Apr", 5: "May", 6: "Jun",
            7: "Jul", 8: "Aug", 9: "Sep", 10: "Oct", 11: "Nov", 12: "Dec"
        }

        # Read from the daily summaries (one row per day per type) instead of
        # the raw archive (one row per archive interval) — ~288x fewer rows
        # at a 5-minute interval. Each type has its own archive_day_<obs>
        # table, so they're queried separately; a missing one is skipped.
        daykeys = getattr(db_manager, "daykeys", None) or set()
        gust_key = "windGust" if "windGust" in daykeys else "wind"

        def monthly(obs, columns):
            if obs not in daykeys:
                return {}
            query = (
                "SELECT " + yr_expr + " AS yr, " + mo_expr + " AS mo, " + columns +
                " FROM " + db_manager.table_name + "_day_" + obs +
                " GROUP BY yr, mo"
            )
            out = {}
            try:
                for row in db_manager.genSql(query):
                    try:
                        out[(int(row[0]), int(row[1]))] = row[2:]
                    except (ValueError, TypeError):
                        continue
            except Exception as e:
                log.info("Vane: archive history query error (%s): %s", obs, e)
            return out

        # wsum/sumtime is the time-weighted average WeeWX itself uses for
        # $month.outTemp.avg; kept as raw sums so the YEAR average can be
        # weighted the same way (not an average of monthly averages).
        temp = monthly("outTemp", "MIN(min), MAX(max), SUM(wsum), SUM(sumtime)")
        rain = monthly("rain", "SUM(sum)")
        gust = monthly(gust_key, "MAX(max)")

        years_dict = {}
        for (yr, mo_int) in sorted(set(temp) | set(rain) | set(gust)):
            t_min, t_max, t_wsum, t_time = temp.get((yr, mo_int), (None,) * 4)
            r_sum = rain.get((yr, mo_int), (None,))[0]
            w_max = gust.get((yr, mo_int), (None,))[0]
            t_avg = (t_wsum / t_time) if t_wsum is not None and t_time else None

            mo_data = {
                "month": mo_int,
                "month_str": "%02d" % mo_int,
                "name": month_names.get(mo_int, str(mo_int)),
                "full_name": MONTH_FULL_NAMES.get(mo_int, str(mo_int)),
                "temp_avg": conv(t_avg, t_unit, t_group),
                "temp_min": conv(t_min, t_unit, t_group),
                "temp_max": conv(t_max, t_unit, t_group),
                "rain_sum": conv(r_sum, r_unit, r_group),
                "wind_max": conv(w_max, w_unit, w_group),
                "noaa_url": "NOAA/NOAA-%d-%02d.txt" % (yr, mo_int),
                "archive_url": "archive-%d-%02d.html" % (yr, mo_int),
                "_wsum": t_wsum,
                "_sumtime": t_time,
            }

            if yr not in years_dict:
                years_dict[yr] = {
                    "year": str(yr),
                    "months": [],
                    "noaa_url": "NOAA/NOAA-%d.txt" % yr,
                }
            years_dict[yr]["months"].append(mo_data)

        result = []
        for yr in sorted(years_dict.keys(), reverse=True):
            y_info = years_dict[yr]
            months = y_info["months"]

            t_mins = [m["temp_min"] for m in months if m["temp_min"] is not None]
            t_maxs = [m["temp_max"] for m in months if m["temp_max"] is not None]
            r_sums = [m["rain_sum"] for m in months if m["rain_sum"] is not None]
            w_maxs = [m["wind_max"] for m in months if m["wind_max"] is not None]
            y_wsum = sum(m.pop("_wsum") or 0.0 for m in months)
            y_time = sum(m.pop("_sumtime") or 0 for m in months)

            y_info["temp_avg"] = conv(y_wsum / y_time, t_unit, t_group) if y_time else None
            y_info["temp_min"] = min(t_mins) if t_mins else None
            y_info["temp_max"] = max(t_maxs) if t_maxs else None
            y_info["rain_sum"] = sum(r_sums) if r_sums else None
            y_info["wind_max"] = max(w_maxs) if w_maxs else None

            result.append(y_info)

        self._archive_history_cache = (stamp, result)
        return result
