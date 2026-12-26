#!/usr/bin/env python3
import json
import os
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

LIVE_API = (
    "https://services.arcgis.com/S9th0jAJ7bqgIRjw/arcgis/rest/services/"
    "C4S_Public/FeatureServer/0/query"
)
AUTO_API = (
    "https://services.arcgis.com/S9th0jAJ7bqgIRjw/arcgis/rest/services/"
    "Auto_Theft_Open_Data/FeatureServer/0/query"
)
BIKE_API = (
    "https://services.arcgis.com/S9th0jAJ7bqgIRjw/arcgis/rest/services/"
    "Bicycle_Thefts_Open_Data/FeatureServer/0/query"
)

DATA_FILE = "public/data/locktrace_live.json"
MAX_HISTORY_DAYS = 90
TORONTO = ZoneInfo("America/Toronto")


def parse_event_datetime(raw_date):
    if raw_date is None:
        return None

    if isinstance(raw_date, str):
        text = raw_date.strip()
        if text.isdigit():
            raw_date = int(text)
        else:
            try:
                return datetime.fromisoformat(text.replace("Z", "+00:00")).astimezone(TORONTO)
            except Exception:
                return None

    if isinstance(raw_date, (int, float)):
        ts = float(raw_date)
        abs_ts = abs(ts)

        # Handle ArcGIS timestamps that may be in ms/us/ns as well as seconds.
        if abs_ts >= 1e18:
            ts /= 1_000_000_000
        elif abs_ts >= 1e15:
            ts /= 1_000_000
        elif abs_ts >= 1e12:
            ts /= 1_000

        try:
            dt = datetime.fromtimestamp(ts, TORONTO)
            if 2000 <= dt.year <= 2100:
                return dt
        except Exception:
            return None

    return None


def fetch_features(url, where="1=1", page_size=2000):
    all_features = []
    offset = 0
    while True:
        params = urllib.parse.urlencode(
            {
                "where": where,
                "outFields": "*",
                "outSR": "4326",
                "f": "json",
                "resultRecordCount": str(page_size),
                "resultOffset": str(offset),
            }
        )
        try:
            req = urllib.request.Request(
                f"{url}?{params}",
                headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"},
            )
            with urllib.request.urlopen(req, timeout=30) as response:
                data = json.loads(response.read().decode("utf-8"))
            if "error" in data:
                print(f"  API error: {data['error'].get('message', 'unknown')}")
                break
            batch = data.get("features", [])
            if not batch:
                break
            all_features.extend(batch)
            offset += page_size
            if not data.get("exceededTransferLimit", False) and len(batch) < page_size:
                break
            if offset >= page_size * 50:
                break
        except Exception as exc:
            print(f"  Fetch error {url}: {exc}")
            break
    return all_features


def parse_record(feature, explicit_type=None):
    attr = feature.get("attributes", {})
    geom = feature.get("geometry", {})

    lat = geom.get("y") or attr.get("LAT_WGS84") or attr.get("Y") or 0
    lng = geom.get("x") or attr.get("LONG_WGS84") or attr.get("X") or 0
    try:
        lat, lng = float(lat), float(lng)
    except (TypeError, ValueError):
        return None
    if lat == 0 or not (41 <= lat <= 57 and -95 <= lng <= -73):
        return None

    call_type = str(
        attr.get("TYPE")
        or attr.get("EVENT_TYPE")
        or attr.get("CALL_TYPE")
        or attr.get("PREMISES_TYPE")
        or ""
    ).upper()

    if explicit_type:
        theft_type = explicit_type
    else:
        is_auto = any(key in call_type for key in ["AUTO", "VEHICLE", "CAR"])
        is_bike = any(key in call_type for key in ["BIKE", "BICYCLE"])
        if is_auto:
            theft_type = "auto"
        elif is_bike:
            theft_type = "bike"
        else:
            return None

    raw_date = attr.get("OCC_DATE") or attr.get("REPORT_DATE") or attr.get("DATE")
    dt = parse_event_datetime(raw_date)
    if dt is None or dt > datetime.now(TORONTO):
        return None

    # OCC_DATE is always midnight, the real hour is in its own field
    try:
        hour = int(attr.get("OCC_HOUR"))
    except (TypeError, ValueError):
        hour = dt.hour

    obj_id = (
        attr.get("EVENT_UNIQUE_ID")
        or attr.get("OBJECTID")
        or f"{theft_type}-{int(time.time() * 1000)}"
    )

    return {
        "id": f"{theft_type}-{obj_id}",
        "type": theft_type,
        "date": dt.strftime("%Y-%m-%d"),
        "year": dt.year,
        "month": dt.month,
        "day": dt.day,
        "hour": hour,
        "neighbourhood": str(
            attr.get("NEIGHBOURHOOD_158")
            or attr.get("NEIGHBOURHOOD_140")
            or attr.get("HOOD_158")
            or attr.get("DIVISION")
            or "Unknown"
        ).strip(),
        "premiseType": str(
            attr.get("PREMISES_TYPE")
            or attr.get("PREMISE_TYPE")
            or call_type
            or "Unknown"
        ).strip(),
        "lat": round(lat, 6),
        "lng": round(lng, 6),
        "status": "ACTIVE DISPATCH"
        if not explicit_type
        else str(attr.get("STATUS") or "Unknown").strip(),
    }


def main():
    print(f"Locktrace Ingestion - {datetime.now().strftime('%Y-%m-%d %H:%M')}")
    new_records = []
    existing_records = []

    live_features = fetch_features(LIVE_API)
    if live_features:
        print(f"Live feed online: {len(live_features)} dispatches")
        for feature in live_features:
            record = parse_record(feature)
            if record:
                new_records.append(record)
    else:
        print("Live feed restricted - falling back to historical datasets")
        year = datetime.now().year
        # OCC_YEAR is a string field in the ArcGIS schema; quotes are required.
        for feature in fetch_features(AUTO_API, f"OCC_YEAR >= '{year - 1}'"):
            record = parse_record(feature, "auto")
            if record:
                new_records.append(record)
        for feature in fetch_features(BIKE_API, f"OCC_YEAR >= '{year - 1}'"):
            record = parse_record(feature, "bike")
            if record:
                new_records.append(record)

    print(f"Extracted {len(new_records)} targets")

    history = {}
    if os.path.exists(DATA_FILE):
        try:
            with open(DATA_FILE, "r", encoding="utf-8") as file_handle:
                existing_records = json.load(file_handle)
                for record in existing_records:
                    history[record["id"]] = record
        except Exception as exc:
            print(f"  Could not load existing database: {exc}")

    for record in new_records:
        history[record["id"]] = record

    if not history:
        print("Warning: no records available - leaving database unchanged")
        return

    # Police data comes out months late, so count back from the newest record, not from today
    newest = max(record["date"] for record in history.values())
    cutoff = datetime.fromisoformat(newest) - timedelta(days=MAX_HISTORY_DAYS)
    cutoff_str = cutoff.strftime("%Y-%m-%d")
    final_list = [record for record in history.values() if record["date"] >= cutoff_str]
    final_list.sort(key=lambda value: (value["date"], value["hour"]), reverse=True)

    os.makedirs(os.path.dirname(DATA_FILE), exist_ok=True)
    with open(DATA_FILE, "w", encoding="utf-8") as file_handle:
        json.dump(final_list, file_handle, ensure_ascii=False, separators=(",", ":"))

    print(f"Database updated: {len(final_list)} records")


if __name__ == "__main__":
    main()
