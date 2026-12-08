import hashlib
import json
import os
import random
import time
import urllib.request
from urllib.error import HTTPError
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

WEBHOOK = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
STATE_FILE = Path("bot_state.json")
TIMEOUT = 25
MAX_SEEN = 3000
UTC = timezone.utc
NA = "Not Available"

NWS_URL = "https://api.weather.gov/alerts/active"
METEOALARM_COUNTRIES = [
    "andorra", "austria", "belgium", "bosnia-herzegovina", "bulgaria",
    "croatia", "cyprus", "czechia", "denmark", "estonia", "finland",
    "france", "germany", "greece", "hungary", "iceland", "ireland",
    "israel", "italy", "latvia", "lithuania", "luxembourg", "malta",
    "moldova", "montenegro", "netherlands", "republic-of-north-macedonia",
    "norway", "poland", "portugal", "romania", "serbia", "slovakia",
    "slovenia", "spain", "sweden", "switzerland", "ukraine",
    "united-kingdom",
]
GDACS_URL = "https://www.gdacs.org/xml/rss.xml"

USER_AGENT = "TeamVortexWeatherBot/3.2"

FAKE_CITIES = [
    "Cloudberry Bay, Exampleland",
    "North Nimbus, Fictionia",
    "Stormhaven, Imaginary Republic",
    "Cumulus Crossing, Testoria",
    "Thunderfield, Placeholder Islands",
    "Rainy Ridge, Mockland",
]

FAKE_CATEGORIES = [
    "Fictional Thunderstorm Warning",
    "Imaginary Flood Watch",
    "Simulated High Wind Advisory",
    "Fictional Tornado Watch",
    "Imaginary Coastal Flood Warning",
    "Simulated Extreme Rainfall Alert",
]


def now_utc():
    return datetime.now(UTC)


def parse_time(value):
    if not value:
        return None

    text = str(value).strip()

    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        try:
            dt = parsedate_to_datetime(text)
        except (ValueError, TypeError, OverflowError):
            return None

    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)

    return dt


def display_time(value, include_timezone=True):
    """Display 12-hour time, optionally including its timezone."""
    dt = value if isinstance(value, datetime) else parse_time(value)

    if dt is None:
        return NA

    result = dt.strftime("%b %d, %Y at %I:%M:%S %p")
    if not include_timezone:
        return result

    offset = dt.strftime("%z")
    if len(offset) == 5:
        offset = offset[:3] + ":" + offset[3:]
    elif not offset:
        offset = NA

    zone = " UTC" if dt.utcoffset() == timezone.utc.utcoffset(dt) else ""
    return result + zone + f" ({offset})"


def available(value):
    """Return a clean value or Not Available for missing fields."""
    if value is None:
        return NA

    value = str(value).strip()
    return value if value else NA


def fetch(url, accept="*/*"):
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": accept,
        },
    )
    last_error = None
    for attempt in range(3):
        try:
            with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
                return response.read()
        except HTTPError as exc:
            # Retrying rate limits and transient server errors is useful;
            # permanent client errors should fail immediately.
            if exc.code != 429 and not 500 <= exc.code <= 599:
                raise
            last_error = exc
            retry_after = exc.headers.get("Retry-After", "")
            try:
                delay = float(retry_after)
            except (TypeError, ValueError):
                delay = 1.5 * (attempt + 1)
            if attempt < 2:
                time.sleep(max(0.5, min(delay, 10.0)))
        except (TimeoutError, OSError) as exc:
            last_error = exc
            if attempt < 2:
                time.sleep(1.0 * (attempt + 1))
    raise RuntimeError(f"Fetch failed after retries for {url}: {type(last_error).__name__}") from last_error


def load_state():
    try:
        state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        if not isinstance(state, dict):
            raise ValueError("State must be a JSON object.")
    except FileNotFoundError:
        state = {}
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        raise RuntimeError(
            f"Cannot safely read {STATE_FILE}: {exc}"
        ) from exc

    state.setdefault("seen", [])
    state.setdefault("last_hourly_test", "")
    state.setdefault("baseline_saved", False)

    if not isinstance(state["seen"], list):
        raise RuntimeError("Invalid alert history in bot_state.json.")

    return state


def save_state(state):
    state["seen"] = state["seen"][-MAX_SEEN:]
    temporary = STATE_FILE.with_suffix(".tmp")

    temporary.write_text(
        json.dumps(state, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )

    temporary.replace(STATE_FILE)


def post_discord(message, image_bytes=None):
    if not WEBHOOK:
        raise RuntimeError(
            "DISCORD_WEBHOOK_URL is missing from GitHub Actions secrets."
        )

    # Split long grouped-alert summaries into complete Discord messages
    # instead of silently cutting off hazards at the 2,000-character limit.
    chunks = []
    current = ""
    for line in str(message).splitlines() or [""]:
        while len(line) > 1800:
            if current:
                chunks.append(current)
                current = ""
            chunks.append(line[:1800])
            line = line[1800:]
        candidate = f"{current}\n{line}" if current else line
        if len(candidate) > 1800:
            chunks.append(current)
            current = line
        else:
            current = candidate
    if current or not chunks:
        chunks.append(current)

    for chunk_index, chunk in enumerate(chunks):
        payload = {
            "content": chunk,
            "allowed_mentions": {"parse": []},
        }
        if image_bytes is not None and chunk_index == 0:
            boundary = "----TeamVortexWeatherBotBoundary"
            body = b"".join([
                f"--{boundary}\r\nContent-Disposition: form-data; name=\"payload_json\"\r\nContent-Type: application/json\r\n\r\n".encode(),
                json.dumps(payload).encode("utf-8"),
                f"\r\n--{boundary}\r\nContent-Disposition: form-data; name=\"files[0]\"; filename=\"alert-satellite.jpg\"\r\nContent-Type: image/jpeg\r\n\r\n".encode(),
                image_bytes,
                f"\r\n--{boundary}--\r\n".encode(),
            ])
            content_type = f"multipart/form-data; boundary={boundary}"
        else:
            body = json.dumps(payload).encode("utf-8")
            content_type = "application/json"

        # Respect Discord rate limits and retry transient server/network errors.
        delivered = False
        for attempt in range(5):
            request = urllib.request.Request(
                WEBHOOK,
                data=body,
                headers={
                    "Content-Type": content_type,
                    "User-Agent": "TeamVortexWeatherBot/3.2",
                },
                method="POST",
            )
            try:
                with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
                    if response.status not in (200, 204):
                        raise RuntimeError(
                            f"Discord returned HTTP {response.status}"
                        )
                    delivered = True
                    break
            except HTTPError as exc:
                details = exc.read().decode("utf-8", errors="replace")
                if exc.code == 429 and attempt < 4:
                    try:
                        error_data = json.loads(details)
                        delay = float(error_data.get("retry_after", 1))
                    except (ValueError, TypeError, AttributeError):
                        delay = 1.0
                    time.sleep(max(0.5, min(delay, 30.0)))
                    continue
                if 500 <= exc.code <= 599 and attempt < 4:
                    time.sleep(min(2 ** attempt, 10))
                    continue
                raise RuntimeError(
                    f"Discord HTTP {exc.code}: {details[:500]}"
                ) from exc
            except (TimeoutError, OSError) as exc:
                if attempt < 4:
                    time.sleep(min(2 ** attempt, 10))
                    continue
                raise RuntimeError(
                    f"Discord delivery failed after retries: {type(exc).__name__}"
                ) from exc

        if not delivered:
            raise RuntimeError("Discord message was not delivered after retries.")

def make_id(source, value):
    return hashlib.sha256(
        f"{source}|{value}".encode("utf-8")
    ).hexdigest()


def child_text(element, names):
    wanted = set(names)

    for child in element.iter():
        if child.tag.split("}")[-1] in wanted and child.text:
            value = child.text.strip()
            if value:
                return value

    return ""


def geometry_center(geometry):
    """Return a best-effort point inside/near an NWS alert geometry."""
    if not isinstance(geometry, dict):
        return None

    points = []

    def collect(value):
        if (
            isinstance(value, (list, tuple))
            and len(value) >= 2
            and isinstance(value[0], (int, float))
            and isinstance(value[1], (int, float))
        ):
            points.append((float(value[0]), float(value[1])))
        elif isinstance(value, (list, tuple)):
            for child in value:
                collect(child)

    collect(geometry.get("coordinates"))
    if not points:
        return None

    # GeoJSON positions are [longitude, latitude]. Average all vertices
    # to get a useful map-click point; this is a locator, not a hazard boundary.
    longitude = sum(point[0] for point in points) / len(points)
    latitude = sum(point[1] for point in points) / len(points)
    if not (-180 <= longitude <= 180 and -90 <= latitude <= 90):
        return None
    return latitude, longitude


def geometry_from_affected_zones(feature, properties):
    """Use official NWS forecast-zone polygons when an alert has no geometry."""
    zone_urls = properties.get("affectedZones") or []
    zone_geometries = []
    for zone_url in zone_urls[:12]:
        try:
            zone_data = json.loads(fetch(zone_url, "application/geo+json, application/json").decode("utf-8"))
            geometry = zone_data.get("geometry")
            if geometry and geometry.get("coordinates"):
                zone_geometries.append(geometry)
        except Exception as exc:
            print(f"Could not fetch NWS affected zone: {type(exc).__name__}")
    if not zone_geometries:
        return None
    # The geometry helpers recursively inspect coordinates, so a collection
    # preserves all fetched zone polygons for a representative map location.
    return {
        "type": "GeometryCollection",
        "geometries": zone_geometries,
        "coordinates": [geometry.get("coordinates", []) for geometry in zone_geometries],
    }


def readable_nws_url(feature):
    """Build a human-readable NWS map link from alert or affected-zone geometry."""
    center = geometry_center(feature.get("geometry"))
    if center is None:
        return "https://www.weather.gov/"
    latitude, longitude = center
    return (
        "https://forecast.weather.gov/MapClick.php"
        f"?lat={latitude:.4f}&lon={longitude:.4f}"
    )


def alert_center(feature):
    """Return a representative longitude/latitude from NWS GeoJSON geometry."""
    geometry = feature.get("geometry") or {}
    points = []
    def walk(value):
        if isinstance(value, (list, tuple)) and len(value) >= 2 and isinstance(value[0], (int, float)) and isinstance(value[1], (int, float)):
            points.append((float(value[0]), float(value[1])))
        elif isinstance(value, (list, tuple)):
            for child in value:
                walk(child)
    walk(geometry.get("coordinates"))
    if not points:
        return None
    lon = sum(p[0] for p in points) / len(points)
    lat = sum(p[1] for p in points) / len(points)
    if not (-180 <= lon <= 180 and -90 <= lat <= 90):
        return None
    return lat, lon


def satellite_image(feature):
    """Fetch overhead satellite imagery around the NWS alert area."""
    center = alert_center(feature)
    if center is None:
        return None
    import math
    lat, lon = center
    half_lat = 0.22
    half_lon = min(0.35, half_lat / max(0.25, abs(math.cos(math.radians(lat)))))
    bbox = f"{lon-half_lon:.5f},{lat-half_lat:.5f},{lon+half_lon:.5f},{lat+half_lat:.5f}"
    url = ("https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/export"
           f"?bbox={bbox}&bboxSR=4326&imageSR=4326&size=900,600&format=jpg&f=image")
    try:
        image_data = fetch(url, "image/jpeg")
        return image_data if image_data.startswith(bytes((255, 216, 255))) else None
    except Exception as exc:
        print(f"Satellite image unavailable: {type(exc).__name__}")
        return None

def get_nws_alerts():
    data = json.loads(fetch(
        NWS_URL,
        "application/geo+json, application/json",
    ).decode("utf-8"))

    features = data.get("features", [])
    superseded_ids = set()

    def alert_identifier(value):
        if isinstance(value, dict):
            value = value.get("identifier") or value.get("@id") or value.get("id")
        return str(value or "").strip().rstrip("/").rsplit("/", 1)[-1]

    # NWS updates and cancellations reference earlier messages they replace.
    # Remove those earlier messages from this snapshot so one event does not
    # accumulate its entire update history in the grouped Details field.
    for feature in features:
        p = feature.get("properties") or {}
        status = str(p.get("status") or "").strip().lower()
        scope = str(p.get("scope") or "").strip().lower()
        message_type = str(p.get("messageType") or "").strip().lower()
        event_name = str(p.get("event") or "").strip().lower()
        feature_id = str(feature.get("id") or p.get("id") or "")

        if status and status != "actual":
            continue
        if scope and scope != "public":
            continue
        if message_type and message_type not in {"alert", "update", "cancel"}:
            continue
        if "keepalive" in feature_id.lower() or event_name in {
            "test message", "system message", "test",
        }:
            continue
        # Some NWS products carry references even when messageType is "alert".
        for reference in p.get("references") or []:
            referenced_id = alert_identifier(reference)
            if referenced_id:
                superseded_ids.add(referenced_id)

    alerts = []

    for feature in features:
        p = feature.get("properties") or {}

        # Filter diagnostic, test, non-public, and cancellation records.
        status = str(p.get("status") or "").strip().lower()
        scope = str(p.get("scope") or "").strip().lower()
        message_type = str(p.get("messageType") or "").strip().lower()
        event_name = str(p.get("event") or "").strip().lower()
        feature_id = str(feature.get("id") or p.get("id") or "")

        if status and status != "actual":
            continue
        if scope and scope != "public":
            continue
        if message_type and message_type not in {"alert", "update", "cancel"}:
            continue
        if message_type == "cancel":
            continue
        if "keepalive" in feature_id.lower() or event_name in {
            "test message", "system message", "test",
        }:
            continue

        source_id = (
            feature.get("id")
            or p.get("id")
            or json.dumps(p, sort_keys=True)
        )
        source_ids = {
            alert_identifier(feature.get("id")),
            alert_identifier(p.get("id")),
        }
        if source_ids & superseded_ids:
            continue

        geometry = feature.get("geometry")
        if not geometry or not geometry.get("coordinates"):
            geometry = geometry_from_affected_zones(feature, p)

        alerts.append({
            "id": make_id("NWS", source_id),
            "source": "U.S. National Weather Service",
            "event": available(p.get("event")),
            "headline": available(p.get("headline")),
            "description": available(p.get("description")),
            "area": available(p.get("areaDesc")),
            "severity": available(p.get("severity")),
            "urgency": available(p.get("urgency")),
            "certainty": available(p.get("certainty")),
            "start": p.get("onset") or p.get("effective"),
            "end": p.get("ends") or p.get("expires"),
            # The exact official alert resource is JSON; the readable link opens
            # the NWS forecast page at a point within the alert geometry.
            "url": available(feature.get("id")),
            "human_url": readable_nws_url({"geometry": geometry}),
            "geometry": geometry,
            "kind": "weather",
        })

    return alerts


def get_europe_alerts():
    alerts = []
    current = now_utc()
    successful_feeds = 0
    feed_errors = []

    # MeteoAlarm provides separate Atom feeds by country, not one
    # aggregate "Europe" feed. Check the published country feeds.
    for country in METEOALARM_COUNTRIES:
        url = (
            "https://feeds.meteoalarm.org/feeds/"
            f"meteoalarm-legacy-atom-{country}"
        )
        try:
            root = ET.fromstring(fetch(url))
            successful_feeds += 1
        except Exception as exc:
            feed_errors.append(f"{country}: {type(exc).__name__}")
            continue

        for entry in root.iter():
            if entry.tag.split("}")[-1] != "entry":
                continue

            title = child_text(entry, ["title"])
            entry_id = child_text(entry, ["id"]) or title
            summary = child_text(entry, ["summary", "content"])
            onset = child_text(entry, ["onset", "effective"])
            expires = child_text(entry, ["expires", "expiry"])
            area = child_text(entry, ["areaDesc", "area"])

            link = ""
            for child in entry:
                if child.tag.split("}")[-1] == "link":
                    href = child.attrib.get("href", "")
                    if href and child.attrib.get(
                        "rel", "alternate"
                    ) in ("alternate", ""):
                        link = href
                        break

            expiry_dt = parse_time(expires)
            if expiry_dt is not None and expiry_dt < current:
                continue

            alerts.append({
                "id": make_id("MeteoAlarm", entry_id or title),
                "source": "MeteoAlarm Europe",
                "event": available(title),
                "headline": available(summary),
                "description": available(summary),
                "area": available(area),
                "severity": available(
                    child_text(entry, ["severity", "awareness_level"])
                ),
                "urgency": available(child_text(entry, ["urgency"])),
                "certainty": available(child_text(entry, ["certainty"])),
                "start": onset or child_text(entry, ["updated", "published"]),
                "end": expires,
                "url": available(link) if link else NA,
                "kind": "weather",
            })

    if successful_feeds == 0:
        raise RuntimeError(
            "All MeteoAlarm country feeds failed: "
            + ", ".join(feed_errors[:8])
        )

    return alerts

def get_gdacs_events():
    root = ET.fromstring(fetch(GDACS_URL))
    events = []

    for item in root.iter():
        if item.tag.split("}")[-1] != "item":
            continue

        title = child_text(item, ["title"])
        link = child_text(item, ["link"])
        description = child_text(item, ["description"])
        published = child_text(item, ["pubDate"])
        guid = child_text(item, ["guid"]) or link or title

        events.append({
            "id": make_id("GDACS", guid),
            "source": "GDACS global disaster monitoring",
            "event": available(title),
            "headline": available(description),
            "description": available(description),
            "area": NA,
            "severity": NA,
            "urgency": NA,
            "certainty": NA,
            "start": published,
            "end": None,
            "url": available(link) if link else NA,
            "kind": "disaster",
        })

    return events


def combine_same_locations(items):
    """Group feed entries by location without silently dropping hazards."""
    grouped = {}
    for item in items:
        area = " ".join(available(item.get("area")).casefold().split())
        event_key = available(item.get("event")).casefold()
        key = f"{area}|{event_key}" if area != NA.casefold() else f"unknown:{item['id']}"
        if key not in grouped:
            grouped[key] = dict(item)
            grouped[key]["_events"] = [available(item.get("event"))]
            grouped[key]["_details"] = []
            grouped[key]["_ids"] = [item["id"]]
            detail = item.get("headline") or item.get("description")
            detail = " ".join(detail.split()) if detail and detail != NA else NA
            grouped[key]["_details"].append(
                f"{available(item.get('event'))} | Severity: {available(item.get('severity'))} | "
                f"Urgency: {available(item.get('urgency'))} | Certainty: {available(item.get('certainty'))} | "
                f"{detail}"
            )
            grouped[key]["_sources"] = [available(item.get("source"))]
        else:
            current = grouped[key]
            current["_ids"].append(item["id"])
            event = available(item.get("event"))
            if event not in current["_events"]:
                current["_events"].append(event)
            detail = item.get("headline") or item.get("description")
            detail = " ".join(detail.split()) if detail and detail != NA else NA
            hazard_detail = (
                f"{event} | Severity: {available(item.get('severity'))} | "
                f"Urgency: {available(item.get('urgency'))} | Certainty: {available(item.get('certainty'))} | "
                f"{detail}"
            )
            if hazard_detail not in current["_details"]:
                current["_details"].append(hazard_detail)
            source = available(item.get("source"))
            if source not in current["_sources"]:
                current["_sources"].append(source)

    result = []
    for item in grouped.values():
        item["event"] = " / ".join(item.pop("_events"))
        item["headline"] = " | ".join(item.pop("_details")) or NA
        item["description"] = item["headline"]
        item["source"] = " / ".join(item.pop("_sources"))
        item["_ids"] = list(dict.fromkeys(item.pop("_ids")))
        if " / " in item["event"]:
            item["severity"] = "Multiple alerts"
            item["urgency"] = "See details"
            item["certainty"] = "See details"
        result.append(item)
    return result


def format_alert(alert):
    details = available(
        alert.get("headline")
        if alert.get("headline") != NA
        else alert.get("description")
    )

    if details != NA:
        details = " ".join(details.split())

    return (
        f"🚨 **{available(alert.get('event'))}**\n"
        f"**Source:** {available(alert.get('source'))}\n"
        f"**Location:** {available(alert.get('area'))}\n"
        f"**Severity:** {available(alert.get('severity'))}\n"
        f"**Urgency:** {available(alert.get('urgency'))}\n"
        f"**Certainty:** {available(alert.get('certainty'))}\n"
        f"**Start / issued:** {display_time(alert.get('start'))}\n"
        f"**End / expires:** {display_time(alert.get('end'))}\n"
        f"**Details:** {details}\n"
        f"**Official alert data (JSON):** {available(alert.get('url'))}\n"
        + (
            f"**Readable NWS page for affected area:** {available(alert.get('human_url'))}\n"
            if "U.S. National Weather Service" in available(alert.get("source"))
            else ""
        )
        + f"**Bot check time:** {display_time(now_utc(), include_timezone=False)}"
    )


def send_hourly_fake_test(state):
    now = now_utc()
    hour_key = now.strftime("%Y-%m-%d-%H")

    if state.get("last_hourly_test") == hour_key:
        return

    fake_end = now.replace(minute=59, second=59, microsecond=0)

    message = (
        "🧪 **FAKE TEST EMERGENCY — NOT REAL — DO NOT ACT ON THIS**\n"
        f"**Fictional category:** {random.choice(FAKE_CATEGORIES)}\n"
        f"**Fictional location:** {random.choice(FAKE_CITIES)}\n"
        f"**Fake start:** {display_time(now)}\n"
        f"**Fake end:** {display_time(fake_end)}\n"
        "This is a randomized bot test, not an official alert or real emergency.\n"
        f"**Official tracking link:** {NA} (fictional event)\n"
        f"**Test sent:** {display_time(now)}"
    )

    post_discord(message)
    state["last_hourly_test"] = hour_key


def main():
    if not WEBHOOK:
        raise RuntimeError("DISCORD_WEBHOOK_URL is not configured.")

    state = load_state()
    now = now_utc()

    # Only announce a startup for a manual workflow run.
    if os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch":
        post_discord(
            "🟢 **Team Vortex Weather Bot has been manually started!**\n"
            f"**Time:** {display_time(now, include_timezone=False)}"
        )

    successful_weather_feeds = []
    failed_feeds = []
    active_weather = []
    disaster_events = []

    for name, getter, category in [
        ("U.S. NWS", get_nws_alerts, "weather"),
        ("MeteoAlarm Europe", get_europe_alerts, "weather"),
        ("GDACS global disasters", get_gdacs_events, "disaster"),
    ]:
        try:
            items = getter()
            if category == "weather":
                successful_weather_feeds.append(name)
                active_weather.extend(items)
            else:
                disaster_events.extend(items)
        except Exception as exc:
            failed_feeds.append(
                f"{name}: {type(exc).__name__}: {str(exc)[:180]}"
            )

    all_items = active_weather + disaster_events
    seen = set(state["seen"])

    # On the first successful run, establish a baseline without posting
    # every historical alert into Discord.
    if not state["baseline_saved"]:
        state["seen"] = list(dict.fromkeys(
            item["id"] for item in all_items
        ))[-MAX_SEEN:]
        state["baseline_saved"] = True
        save_state(state)
        post_discord(
            "🧭 **Initial alert history created.**\n"
            "Existing feed entries were recorded silently to prevent a "
            "flood of old alerts. Newly detected alerts will be posted "
            "on later checks.\n"
            f"**Weather feeds working:** "
            f"{', '.join(successful_weather_feeds) or NA}\n"
            f"**Time:** {display_time(now_utc(), include_timezone=False)}"
        )
    else:
        # A manual run doubles as a current-alert listing: show up to ten
        # active entries even if they were already recorded in history.
        # Scheduled checks only post newly discovered entries.
        if os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch":
            selected = all_items
        else:
            selected = [item for item in all_items if item["id"] not in seen]
        # One Discord post per location; combine distinct hazards at that
        # location into one summary rather than hiding them or repeating it.
        selected = combine_same_locations(selected)[:10]

        # Only mark entries seen after their grouped Discord post succeeds.
        # This prevents the ten-message cap from permanently swallowing the
        # rest of a large backlog. Manual runs still list current active alerts.
        for item in selected:
            image_bytes = satellite_image(item) if "U.S. National Weather Service" in available(item.get("source")) else None
            post_discord(format_alert(item), image_bytes=image_bytes)
            for alert_id in item.get("_ids", [item["id"]]):
                if alert_id not in seen:
                    state["seen"].append(alert_id)
                    seen.add(alert_id)
            state["seen"] = list(dict.fromkeys(state["seen"]))[-MAX_SEEN:]
            save_state(state)

    # Keep status summaries to one concise message per check.
    if len(successful_weather_feeds) == 2:
        if active_weather:
            status = (
                "📋 **Active weather alerts listed in monitored feeds**\n"
                f"**Count:** {len(active_weather)}\n"
                f"**Sources checked:** {', '.join(successful_weather_feeds)}"
            )
        else:
            status = (
                "✅ **No active weather alerts were listed in the monitored "
                "feeds at this check.**\n"
                f"**Sources checked:** {', '.join(successful_weather_feeds)}\n"
                "This does not guarantee that no alerts exist worldwide."
            )
    else:
        status = (
            "⚠️ **Active-alert status could not be fully confirmed.**\n"
            f"**Weather feeds that worked:** "
            f"{', '.join(successful_weather_feeds) or NA}\n"
            "At least one monitored weather feed failed; a full all-clear "
            "would be unreliable."
        )

    if failed_feeds:
        status += "\n**Sources with errors:** " + "; ".join(failed_feeds[:3])
    status += f"\n**Checked:** {display_time(now_utc(), include_timezone=False)}"
    post_discord(status)

    try:
        send_hourly_fake_test(state)
    except Exception as exc:
        print(f"Hourly fake test could not be sent: {exc}")

    save_state(state)
    print(f"Check finished: {now.isoformat()}")
    print(f"Weather feeds working: {successful_weather_feeds}")
    print(f"New entries found: {len(all_items)}")
    if failed_feeds:
        print("Feed errors: " + " | ".join(failed_feeds))


if __name__ == "__main__":
    main()
