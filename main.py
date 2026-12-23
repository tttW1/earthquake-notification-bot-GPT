import glob
import argparse
import json
import os
import re
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import html

from datetime import datetime, timedelta, timezone

try:
    from defusedxml import ElementTree as SafeET
except ImportError:
    SafeET = ET


FEED_URL = "https://www.data.jma.go.jp/developer/xml/feed/eqvol.xml"
LONG_FEED_URL = "https://www.data.jma.go.jp/developer/xml/feed/eqvol_l.xml"
BACKFILL_HOURS = 24
BACKFILL_MINUTE_LIMIT = 10
MAX_HISTORY = 1000
TELEGRAM_RETRIES = 3
TELEGRAM_MAX_WAIT = 30
TIMEOUT = 20
SEEN_IDS_FILE = os.getenv("SEEN_IDS_FILE", "seen_ids.json")
TEST_XML_DIR = "test_data"
JST = timezone(timedelta(hours=9))

ATOM_NS = {"atom": "http://www.w3.org/2005/Atom"}

# 津波は対象外。地震・震度・震源に関係する電文だけを候補にする。
EARTHQUAKE_KEYWORDS = ("地震", "震度", "震源")


def fetch_xml(url):
    max_attempts = 3

    for attempt in range(1, max_attempts + 1):
        request = urllib.request.Request(
            url,
            headers={"User-Agent": "EarthquakeBot/1.0"},
        )

        try:
            with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
                return response.read()

        except urllib.error.HTTPError as error:
            retryable = error.code == 429 or 500 <= error.code <= 599

            if not retryable or attempt == max_attempts:
                raise

            wait_time = 2 * attempt
            print(
                f"XML取得失敗（HTTP {error.code}）。"
                f"{wait_time}秒後に再試行します "
                f"({attempt}/{max_attempts})"
            )
            time.sleep(wait_time)

        except (urllib.error.URLError, TimeoutError, OSError) as error:
            if attempt == max_attempts:
                raise

            wait_time = 2 * attempt
            print(
                f"XML取得エラー: {error}。"
                f"{wait_time}秒後に再試行します "
                f"({attempt}/{max_attempts})"
            )
            time.sleep(wait_time)

def get_text(element, *path):
    current = element
    if current is None:
        return ""

    for name in path:
        current = next(
            (
                child for child in current
                if child.tag.split("}")[-1] == name
            ),
            None,
        )
        if current is None:
            return ""

    return (current.text or "").strip()


def find_element(element, *path):
    current = element
    if current is None:
        return None

    for name in path:
        current = next(
            (
                child for child in current
                if child.tag.split("}")[-1] == name
            ),
            None,
        )
        if current is None:
            return None

    return current


def to_half_width(value):
    return unicodedata.normalize("NFKC", str(value))


def parse_datetime(value):
    if not value:
        return None

    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=JST)
        return dt.astimezone(JST)
    except (TypeError, ValueError):
        return None


def format_time(value, include_seconds=False):
    """日付と時刻の間は半角スペース。秒は指定された場合だけ表示。"""
    if not value:
        return ""

    dt = parse_datetime(value)
    if dt is None:
        return to_half_width(value)

    result = (
        f"{dt.year}年{dt.month}月{dt.day}日 "
        f"{dt.hour:02d}:{dt.minute:02d}"
    )

    if include_seconds and re.search(r"T\d{2}:\d{2}:\d{2}", value):
        result += f":{dt.second:02d}"

    return result


def extract_earthquake_details(root):
    earthquake = find_element(root, "Body", "Earthquake")
    observation = find_element(
        root, "Body", "Intensity", "Observation"
    )
    intensity = find_element(
        root, "Body", "Intensity", "Observation", "MaxInt"
    )

    origin_time = get_text(earthquake, "OriginTime")

    hypocenter = find_element(earthquake, "Hypocenter")
    area = find_element(hypocenter, "Area")

    epicenter = get_text(area, "Name")
    detailed_name = get_text(area, "DetailedName")
    if detailed_name and detailed_name != epicenter:
        epicenter = f"{epicenter}（{detailed_name}）"


    magnitude_element = find_element(earthquake, "Magnitude")
    magnitude = ""
    if magnitude_element is not None:
        magnitude = (
            magnitude_element.get("description")
            or (magnitude_element.text or "").strip()
        )

    coordinate = find_element(area, "Coordinate")
    depth = ""
    if coordinate is not None:
        description = to_half_width(
            coordinate.get("description", "")
        )
        match = re.search(r"深さ\s*([0-9]+)\s*km", description)
        if match:
            depth = match.group(1) + "km"
        elif "ごく浅い" in description:
            depth = "ごく浅い"

    latitude = None
    longitude = None
    if coordinate is not None:
        position = re.match(
            r"\s*([+-][0-9]+(?:\.[0-9]+)?)([+-][0-9]+(?:\.[0-9]+)?)",
            (coordinate.text or ""),
        )
        if position:
            lat_value = float(position.group(1))
            lon_value = float(position.group(2))
            if abs(lat_value) <= 90 and abs(lon_value) <= 180:
                latitude = lat_value
                longitude = lon_value


    max_intensity = (
        to_half_width((intensity.text or "").strip())
        if intensity is not None else ""
    )

    count_items = []
    count_element = find_element(root, "Body", "EarthquakeCount")
    if count_element is not None:
        for item in count_element:
            if item.tag.split("}")[-1] != "Item":
                continue
            count_items.append({
                "type": item.get("type", ""),
                "start": get_text(item, "StartTime"),
                "end": get_text(item, "EndTime"),
                "number": get_text(item, "Number"),
                "felt": get_text(item, "FeltNumber"),
            })
    next_advisory = get_text(root, "Body", "NextAdvisory")


    observation_stations = []
    seen_station_codes = set()

    if observation is not None:
        for pref in observation:
            if pref.tag.split("}")[-1] != "Pref":
                continue
            pref_name = get_text(pref, "Name")
            pref_code = get_text(pref, "Code")


            for area_element in pref:
                if area_element.tag.split("}")[-1] != "Area":
                    continue

                for city in area_element:
                    if city.tag.split("}")[-1] != "City":
                        continue

                    city_name = get_text(city, "Name")

                    for station in city:
                        if station.tag.split("}")[-1] != "IntensityStation":
                            continue

                        station_name = get_text(station, "Name")
                        station_code = get_text(station, "Code")
                        station_intensity = to_half_width(
                            get_text(station, "Int")
                        )

                        if not station_name or not station_intensity:
                            continue

                        # 観測点コードを使って同一地点の重複を防ぐ。
                        # コードがない場合は市町村名と観測点名を使う。
                        station_key = (
                            station_code
                            or f"{city_name}|{station_name}"
                        )

                        if station_key in seen_station_codes:
                            continue

                        seen_station_codes.add(station_key)

                        observation_stations.append({
                            "name": station_name,
                            "city": city_name,
                            "code": station_code,
                            "pref": pref_name,
                            "pref_code": pref_code,
                            "intensity": station_intensity,
                        })
    observation_areas = []

    if observation is not None:
        for pref in observation:
            if pref.tag.split("}")[-1] != "Pref":
                continue

            for area_element in pref:
                if area_element.tag.split("}")[-1] != "Area":
                    continue

                area_name = get_text(area_element, "Name")
                area_intensity = to_half_width(
                    get_text(area_element, "MaxInt")
                )

                if not area_name or not area_intensity:
                    continue

                observation_areas.append({
                    "name": area_name,
                    "code": get_text(area_element, "Code"),
                    "intensity": area_intensity,
                })

    max_lg_intensity = get_text(
        root, "Body", "Intensity", "Observation", "MaxLgInt"
    )
    lg_stations = []
    seen_lg_codes = set()

    if observation is not None:
        for pref in observation:
            if pref.tag.split("}")[-1] != "Pref":
                continue

            pref_name = get_text(pref, "Name")
            pref_code = get_text(pref, "Code")

            for area_element in pref:
                if area_element.tag.split("}")[-1] != "Area":
                    continue

                area_code = get_text(area_element, "Code")

                for station in area_element:
                    if station.tag.split("}")[-1] != "IntensityStation":
                        continue

                    station_name = get_text(station, "Name")
                    station_code = get_text(station, "Code")
                    station_lg = to_half_width(
                        get_text(station, "LgInt")
                    )

                    if not station_name or not station_lg:
                        continue

                    station_key = (
                        station_code or f"{area_code}|{station_name}"
                    )
                    if station_key in seen_lg_codes:
                        continue
                    seen_lg_codes.add(station_key)

                    lg_stations.append({
                        "name": station_name,
                        "code": station_code,
                        "pref": pref_name,
                        "pref_code": pref_code,
                        "area_code": area_code,
                        "lg_intensity": station_lg,
                    })


    max_intensity_station_count = None

    if max_intensity and observation_stations:
        max_intensity_station_count = sum(
            1
            for station in observation_stations
            if station["intensity"] == max_intensity
        )

    return {
        "origin_time": origin_time,
        "epicenter": to_half_width(epicenter),
        "depth": depth,
        "count_items": count_items,
        "next_advisory": to_half_width(next_advisory),
        "latitude": latitude,
        "longitude": longitude,
        "magnitude": to_half_width(magnitude),
        "max_intensity": max_intensity,
        "observation_stations": observation_stations,
        "observation_areas": observation_areas,
        "max_lg_intensity": to_half_width(max_lg_intensity),
        "lg_stations": lg_stations,
        "target_time": get_text(root, "Head", "TargetDateTime"),
        "max_intensity_station_count": max_intensity_station_count,
    }


def run_test():
    """テスト通知。フィード取得・履歴の読み書きはしない。"""
    paths = sorted(glob.glob(os.path.join(TEST_XML_DIR, "*.xml")))
    if not paths:
        print("テスト用XMLが見つかりません:", TEST_XML_DIR)
        return 1

    prepared = []
    for path in paths:
        with open(path, "rb") as file:
            root = SafeET.fromstring(file.read())

        detail = {
            "success": True,
            "title": (
                get_text(root, "Head", "Title")
                or get_text(root, "Control", "Title")
            ),
            "report_time": get_text(root, "Head", "ReportDateTime"),
        }
        detail.update(extract_earthquake_details(root))

        prepared.append({
            "entry": {"link": "", "updated": ""},
            "detail": detail,
            "category": (
                classify_information(detail["title"])
                or "その他の地震情報"
            ),
        })

    prepared.sort(key=chronological_key)
    print("テスト通知件数:", len(prepared))

    for index, item in enumerate(prepared):
        message = "【テスト通知】\n" + build_message(
            item["entry"], item["detail"], item["category"]
        )
        print("-" * 35)
        print(message)

        if not send_telegram(message):
            return 1

        if index < len(prepared) - 1:
            time.sleep(1.1)

    return 0

def fetch_feed():
    return fetch_xml(FEED_URL)


def parse_entries(xml_data):
    root = SafeET.fromstring(xml_data)
    entries = []

    for entry in root.findall("atom:entry", ATOM_NS):
        link = entry.find(
            "atom:link[@type='application/xml']", ATOM_NS
        )
        if link is None:
            link = entry.find("atom:link", ATOM_NS)

        entries.append({
            "id": entry.findtext(
                "atom:id", default="", namespaces=ATOM_NS
            ),
            "title": entry.findtext(
                "atom:title", default="", namespaces=ATOM_NS
            ),
            "updated": entry.findtext(
                "atom:updated", default="", namespaces=ATOM_NS
            ),
            "link": link.get("href", "") if link is not None else "",
        })

    return entries

def should_backfill():
    """長期フィードの確認は、毎時0～9分台の実行でのみ行う。"""
    if os.getenv("FORCE_BACKFILL") == "true":
        return True
    return datetime.now(JST).minute < BACKFILL_MINUTE_LIMIT


def add_backfill_entries(entries, include_all=False):
    """高頻度フィードから漏れた直近の情報を、長期フィードから補う。"""
    try:
        long_entries = parse_entries(fetch_xml(LONG_FEED_URL))
    except Exception as error:
        print("長期フィード取得エラー（補完をスキップ）:", error)
        return entries

    if not include_all:
        long_entries = filter_earthquakes(long_entries)

    known = {get_entry_id(entry) for entry in entries}
    known.update(
        entry_id
        for entry_id, record in load_seen_status().items()
        if record.get("status") == "complete"
    )
    cutoff = datetime.now(JST) - timedelta(hours=BACKFILL_HOURS)

    extra = []
    for entry in long_entries:
        entry_id = get_entry_id(entry)
        if not entry_id or entry_id in known:
            continue

        updated = parse_datetime(entry.get("updated", ""))
        if updated is None or updated < cutoff:
            continue

        known.add(entry_id)
        extra.append(entry)

    print("長期フィード候補件数:", len(long_entries))
    print("取りこぼしの補完件数:", len(extra))
    return entries + extra

def get_entry_id(entry):
    """通知履歴にはXMLのURLを優先して使用する。"""
    return entry.get("link") or entry.get("id", "")


def is_tsunami_information(title):
    return "津波" in (title or "")


def filter_earthquakes(entries):
    filtered = []
    for entry in entries:
        title = entry.get("title", "")
        if is_tsunami_information(title):
            continue
        if any(keyword in title for keyword in EARTHQUAKE_KEYWORDS):
            filtered.append(entry)
    return filtered


def classify_information(title):
    """分類名は指定された5種類の名称をそのまま使用する。"""
    if "津波" in title:
        return None

    if "震度速報" in title:
        return "震度速報"

    if "震源・震度" in title:
        return "震源・震度情報"

    if "震源に関する情報" in title:
        return "震源に関する情報"

    if "長周期地震動に関する観測情報" in title or "長周期地震動" in title:
        return "長周期地震動に関する観測情報"

    if "遠地地震に関する情報" in title or "遠地地震" in title:
        return "遠地地震に関する情報"

    if "地震回数" in title:
        return "地震回数に関する情報"

    if "震源要素更新" in title:
        return "顕著な地震の震源要素更新のお知らせ"


    return "その他の地震情報"


def fetch_detail(url):
    result = {
        "success": False,
        "title": "",
        "report_time": "",
        "origin_time": "",
        "epicenter": "",
        "depth": "",
        "magnitude": "",
        "max_intensity": "",
    }

    if not url:
        return result

    try:
        root = SafeET.fromstring(fetch_xml(url))

        result["title"] = (
            get_text(root, "Head", "Title")
            or get_text(root, "Control", "Title")
        )
        # 気象庁電文の発表時刻。取得できない場合はAtomのupdatedを使う。
        result["report_time"] = get_text(root, "Head", "ReportDateTime")
        result.update(extract_earthquake_details(root))
        result["success"] = True

    except Exception as error:
        print("詳細情報取得エラー:", error)

    return result


def load_seen_ids():
    if not os.path.exists(SEEN_IDS_FILE):
        return []

    try:
        with open(SEEN_IDS_FILE, "r", encoding="utf-8") as file:
            data = json.load(file)

        if not isinstance(data, list):
            print("通知履歴の形式が不正です。空の履歴として扱います。")
            return []

        return [item for item in data if isinstance(item, str)]

    except (json.JSONDecodeError, OSError) as error:
        print("通知履歴の読み込みに失敗しました:", error)
        return []

def load_seen_status():

    if not os.path.exists(SEEN_IDS_FILE):

        return {}

    try:

        with open(SEEN_IDS_FILE, "r", encoding="utf-8") as file:

            data = json.load(file)

        # 旧形式のリストを新形式に変換する。

        if isinstance(data, list):

            return {

                item: {"status": "complete"}

                for item in data

                if isinstance(item, str)

            }

        # 新形式の辞書を読み込む。

        if isinstance(data, dict):

            statuses = {}

            for entry_id, record in data.items():

                if (

                    isinstance(entry_id, str)

                    and isinstance(record, dict)

                    and record.get("status") in ("incomplete", "complete")

                ):

                    statuses[entry_id] = {

                        "status": record["status"]

                    }

            return statuses

        print("通知履歴の形式が不正です。空の履歴として扱います。")

        return {}

    except (json.JSONDecodeError, OSError) as error:

        print("通知履歴の読み込みに失敗しました:", error)

        return {}



def save_seen_ids(seen_ids):
    temporary_file = SEEN_IDS_FILE + ".tmp"

    try:
        with open(temporary_file, "w", encoding="utf-8") as file:
            json.dump(
                seen_ids,
                file,
                ensure_ascii=False,
                indent=2,
            )
            file.write("\n")

        os.replace(temporary_file, SEEN_IDS_FILE)
        print("通知履歴を保存しました")
        return True

    except OSError as error:
        print("通知履歴の保存に失敗しました:", error)
        try:
            if os.path.exists(temporary_file):
                os.remove(temporary_file)
        except OSError:
            pass
        return False

def split_message(message, limit=4000):
    """Telegramの1通の上限(4096文字)を超える場合に行単位で分割する。"""
    chunks = []
    current = ""
    for line in message.split("\n"):
        candidate = f"{current}\n{line}" if current else line
        if len(candidate) <= limit:
            current = candidate
            continue
        if current:
            chunks.append(current)
        current = line[:limit]
    if current:
        chunks.append(current)
    return chunks or [message]


def post_telegram(request):
    """戻り値は (成功したか, 再試行するか, 待機秒数)。"""
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
            result = json.loads(response.read().decode("utf-8"))

        if result.get("ok"):
            return True, False, 0

        print("Telegram送信失敗:", result)
        return False, False, 0

    except urllib.error.HTTPError as error:
        wait = 0
        try:
            body = json.loads(error.read().decode("utf-8"))
            wait = int(body.get("parameters", {}).get("retry_after", 0))
        except (ValueError, OSError, AttributeError):
            pass

        print(f"Telegram送信エラー: HTTP {error.code}")
        # 429(送信過多)と5xx(Telegram側の障害)だけ再試行する。
        return False, error.code == 429 or error.code >= 500, wait

    except (urllib.error.URLError, TimeoutError, OSError) as error:
        print("Telegram送信エラー:", error)
        return False, True, 0

    except ValueError as error:
        # 応答の解釈に失敗した場合は、送信済みの可能性があるため再試行しない。
        print("Telegram応答の解析エラー:", error)
        return False, False, 0


def send_telegram_chunk(message):
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    chat_id = os.getenv("TELEGRAM_CHAT_ID")

    if not token or not chat_id:
        print("Telegramの設定が見つかりません")
        return False

    url = f"https://api.telegram.org/bot{token}/sendMessage"
    text = html.escape(message, quote=False)
    text = text.replace("\x02", "<b>").replace("\x03", "</b>")

    data = urllib.parse.urlencode({
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
    }).encode("utf-8")

    request = urllib.request.Request(
        url,
        data=data,
        method="POST",
    )

    for attempt in range(1, TELEGRAM_RETRIES + 1):
        ok, retry, wait = post_telegram(request)

        if ok:
            print("Telegram送信成功")
            return True

        if not retry or attempt == TELEGRAM_RETRIES:
            return False

        if wait > TELEGRAM_MAX_WAIT:
            print(f"待機時間が長いため再試行を断念します({wait}秒)")
            return False

        delay = wait or 2 ** attempt
        print(f"{delay}秒後に再試行します({attempt}/{TELEGRAM_RETRIES})")
        time.sleep(delay)

    return False


def send_telegram(message):
    chunks = split_message(message)

    # 再試行は1通ずつ行う(分割送信の途中で失敗しても、送信済みの分は重複しない)。
    for index, chunk in enumerate(chunks):
        if not send_telegram_chunk(chunk):
            return False
        if index < len(chunks) - 1:
            time.sleep(1.1)

    return True

def bold(text):
    return f"\x02{text}\x03"


INTENSITY_ORDER = ("7", "6+", "6-", "5+", "5-", "4", "3", "2", "1")
INTENSITY_LABELS = {"5-": "5弱", "5+": "5強", "6-": "6弱", "6+": "6強"}


def format_intensity(value):
    return INTENSITY_LABELS.get(value, value)

def format_position(latitude, longitude):
    if latitude is None or longitude is None:
        return ""

    ns = "北緯" if latitude >= 0 else "南緯"
    ew = "東経" if longitude >= 0 else "西経"
    return f"{ns}{abs(latitude):.1f}度 {ew}{abs(longitude):.1f}度"


def intensity_rank(value):
    try:
        return INTENSITY_ORDER.index(value)
    except ValueError:
        return len(INTENSITY_ORDER)


def pref_sort_key(pref_code):
    try:
        return (0, int(pref_code))
    except (TypeError, ValueError):
        return (1, 0)


def build_station_lines(stations):
    if not stations:
        return []

    groups = {}
    for station in stations:
        groups.setdefault(station["intensity"], []).append(station)

    lines = ["", "【観測点ごとの震度】"]
    for index, intensity in enumerate(sorted(groups, key=intensity_rank)):
        members = groups[intensity]
        lines.append(
            f"震度{format_intensity(intensity)}（{len(members)}地点）"
        )

        prefectures = {}
        for member in members:
            key = (member.get("pref_code", ""), member.get("pref", ""))
            prefectures.setdefault(key, []).append(member)

        for key in sorted(prefectures, key=lambda k: pref_sort_key(k[0])):
            pref_members = prefectures[key]
            if index == 0:
                names = [member["name"] for member in pref_members]
            else:
                names = list(dict.fromkeys(
                    member["city"] or member["name"]
                    for member in pref_members
                ))
            lines.append(bold(key[1] or "都道府県不明"))
            lines.append("、".join(names))

    return lines

def area_sort_key(area_code):
    try:
        return (0, int(area_code))
    except (TypeError, ValueError):
        return (1, 0)

def format_count_period(start, end):
    start_dt = parse_datetime(start)
    end_dt = parse_datetime(end)
    if start_dt is None or end_dt is None:
        return ""

    start_text = f"{start_dt.month}月{start_dt.day}日 {start_dt:%H:%M}"
    if start_dt.date() == end_dt.date():
        end_text = f"{end_dt:%H:%M}"
    else:
        end_text = f"{end_dt.month}月{end_dt.day}日 {end_dt:%H:%M}"
    return f"{start_text}～{end_text}"


def format_count_numbers(number, felt):
    parts = []
    for label, value in (("全地震", number), ("有感", felt)):
        try:
            count = int(value)
        except ValueError:
            continue
        if count >= 0:
            parts.append(f"{label} {count}回")
    return "　".join(parts)

LAYOUT_FILE = os.getenv(
    "MESSAGE_LAYOUT_FILE",
    os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "message_layout.json"
    ),
)

DEFAULT_LABELS = {
    "epicenter": "震央地名",
    "max_intensity": "最大震度",
    "max_lg_intensity": "最大長周期地震動階級",
    "magnitude": "マグニチュード",
    "origin_time": "発生時刻",
    "position": "震央位置",
    "depth": "震源の深さ",
    "target_time": "観測時刻",
    "report_time": "発表時刻",
    "link": "詳細",
}

DEFAULT_LAYOUTS = {
    "標準": [
        "epicenter", "max_intensity", "magnitude", "origin_time",
        "position", "depth", "report_time", "link", "warning", "stations",
    ],
    "震度速報": [
        "target_time", "areas", "report_time", "link", "warning",
    ],
    "長周期地震動に関する観測情報": [
        "epicenter", "max_intensity", "max_lg_intensity", "magnitude",
        "origin_time", "position", "depth", "report_time", "link",
        "warning", "lg_stations",
    ],
    "地震回数に関する情報": [
        "report_time", "link", "warning", "count_items", "next_advisory",
    ],
    "海外の地震（USGS）": [
        "epicenter", "magnitude", "origin_time", "position", "depth",
        "source_note", "link",
    ],
}


DEFAULT_SETTINGS = {
    "bold_min": 5.0,
    "alert_min": 6.0,
    "alert_mark": "🔴",
    "usgs_enabled": True,
    "usgs_min_magnitude": 6.0,
    "usgs_max_age_hours": 3.0,
}



def load_message_layout():
    """項目順ファイルを読む。失敗時は標準の並びで通知を続ける。"""
    layouts = {name: list(keys) for name, keys in DEFAULT_LAYOUTS.items()}
    labels = dict(DEFAULT_LABELS)
    settings = dict(DEFAULT_SETTINGS)

    try:
        with open(LAYOUT_FILE, "r", encoding="utf-8") as file:
            data = json.load(file)
    except FileNotFoundError:
        return layouts, labels, settings
    except (json.JSONDecodeError, OSError) as error:
        print("項目順ファイルの読み込みに失敗。標準の並びを使います:", error)
        return layouts, labels, settings

    if not isinstance(data, dict):
        print("項目順ファイルの形式が不正です。標準の並びを使います。")
        return layouts, labels, settings

    file_labels = data.get("labels")
    if isinstance(file_labels, dict):
        for key, text in file_labels.items():
            if isinstance(key, str) and isinstance(text, str):
                labels[key] = text

    file_layouts = data.get("layouts")
    if isinstance(file_layouts, dict):
        for name, keys in file_layouts.items():
            if (
                isinstance(name, str)
                and isinstance(keys, list)
                and all(isinstance(key, str) for key in keys)
            ):
                layouts[name] = keys
            else:
                print("項目順ファイルの形式が不正なため無視します:", name)
    emphasis = data.get("magnitude_emphasis")
    if isinstance(emphasis, dict):
        for key in ("bold_min", "alert_min"):
            value = emphasis.get(key)
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                settings[key] = float(value)
        if isinstance(emphasis.get("alert_mark"), str):
            settings["alert_mark"] = emphasis["alert_mark"]
    usgs = data.get("usgs")
    if isinstance(usgs, dict):
        if isinstance(usgs.get("enabled"), bool):
            settings["usgs_enabled"] = usgs["enabled"]
        for key, name in (
            ("min_magnitude", "usgs_min_magnitude"),
            ("max_age_hours", "usgs_max_age_hours"),
        ):
            value = usgs.get(key)
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                settings[name] = float(value)

    return layouts, labels, settings

def emphasize_magnitude(text, settings):
    """M値に応じて太字、さらに大きい場合は太字＋印にする。"""
    match = re.search(r"M\s*(\d+(?:\.\d+)?)", text)
    if not match:
        return text  # 「M不明」などは装飾しない

    value = float(match.group(1))
    if value >= settings["alert_min"]:
        return bold(f"{settings['alert_mark']}{text}")
    if value >= settings["bold_min"]:
        return bold(text)
    return text

def render_source_note(entry, detail, labels):
    if detail.get("source") != "USGS":
        return []
    return ["※米国地質調査所（USGS）の速報値です。気象庁の発表ではありません。"]

def render_link(entry, detail, labels):
    if not entry.get("link"):
        return []
    return [f"{labels.get('link', '詳細')}：{entry['link']}"]


def render_warning(entry, detail, labels):
    if detail.get("success", False):
        return []
    return ["※詳細情報の取得に失敗したため、一部情報が未取得です"]


def render_stations(entry, detail, labels):
    return build_station_lines(detail.get("observation_stations", []))

AREA_PREFECTURE_PATTERN = re.compile(
    r"^(東京|京都|大阪|[^\s都道府県]{2,3})([都府県])"
)


def shorten_area_name(name):
    """細分区域名の頭の「県・府・都」を省く。

    北海道や、県名が付かない地名はそのまま返す。
    """
    return AREA_PREFECTURE_PATTERN.sub(
        r"\1", to_half_width(name), count=1
    )


def render_areas(entry, detail, labels):
    groups = {}
    for area in detail.get("observation_areas", []):
        groups.setdefault(area["intensity"], []).append(area)

    lines = []
    for intensity in sorted(groups, key=intensity_rank):
        members = sorted(
            groups[intensity],
            key=lambda area: area_sort_key(area["code"]),
        )
        names = list(dict.fromkeys(
            shorten_area_name(area["name"]) for area in members
        ))
        lines.append(f"震度{format_intensity(intensity)}")
        lines.append("、".join(names))
    return lines


def render_lg_stations(entry, detail, labels):
    groups = {}
    for station in detail.get("lg_stations", []):
        groups.setdefault(station["lg_intensity"], []).append(station)

    if not groups:
        return []

    lines = ["", "【観測点ごとの長周期地震動階級】"]
    for level in sorted(groups, reverse=True):
        members = groups[level]
        name = "階級1未満" if level == "0" else f"階級{level}"
        lines.append(f"{name}（{len(members)}地点）")

        prefectures = {}
        for member in members:
            key = (member["pref_code"], member["pref"])
            prefectures.setdefault(key, []).append(member)

        for key in sorted(prefectures, key=lambda k: pref_sort_key(k[0])):
            pref_members = sorted(
                prefectures[key],
                key=lambda s: (area_sort_key(s["area_code"]), s["code"]),
            )
            lines.append(bold(key[1] or "都道府県不明"))
            lines.append("、".join(m["name"] for m in pref_members))
    return lines


def render_count_items(entry, detail, labels):
    groups = {}
    for item in detail.get("count_items", []):
        period = format_count_period(item["start"], item["end"])
        numbers = format_count_numbers(item["number"], item["felt"])
        if not period or not numbers:
            continue
        groups.setdefault(
            to_half_width(item["type"] or "地震回数"), []
        ).append(f"{period}　{numbers}")

    lines = []
    for item_type, rows in groups.items():
        lines.append("")
        lines.append(item_type)
        lines.extend(rows)
    return lines


def render_next_advisory(entry, detail, labels):
    if not detail.get("next_advisory"):
        return []
    return ["", detail["next_advisory"]]


# 「ラベル：値」の1行で出す項目。値が空なら行ごと出さない。
SIMPLE_FIELDS = {
    "epicenter": lambda entry, detail: detail.get("epicenter", ""),
    "max_intensity": lambda entry, detail: format_intensity(
        detail.get("max_intensity", "")
    ),
    "max_lg_intensity": lambda entry, detail: detail.get(
        "max_lg_intensity", ""
    ),
    "magnitude": lambda entry, detail: detail.get("magnitude", ""),
    "origin_time": lambda entry, detail: format_time(
        detail.get("origin_time", "")
    ),
    "position": lambda entry, detail: format_position(
        detail.get("latitude"), detail.get("longitude")
    ),
    "depth": lambda entry, detail: detail.get("depth", ""),
    "target_time": lambda entry, detail: format_time(
        detail.get("target_time", "")
    ),
    "report_time": lambda entry, detail: format_time(
        detail.get("report_time") or entry.get("updated", "")
    ),
}

# 複数行や特別な書式で出す項目。
BLOCK_RENDERERS = {
    "link": render_link,
    "warning": render_warning,
    "stations": render_stations,
    "areas": render_areas,
    "lg_stations": render_lg_stations,
    "count_items": render_count_items,
    "next_advisory": render_next_advisory,
    "source_note": render_source_note,
}


def build_message(entry, detail, category):
    layouts, labels, settings = load_message_layout()
    layout = layouts.get(category) or layouts["標準"]

    lines = [f"【{category}】"]
    for key in layout:
        if key in SIMPLE_FIELDS:
            value = SIMPLE_FIELDS[key](entry, detail)
            if value:
                text = to_half_width(value)
                if key == "magnitude":
                    text = emphasize_magnitude(text, settings)
                label = labels.get(key, key)
                lines.append(f"{label}：{text}")

        elif key in BLOCK_RENDERERS:
            lines.extend(BLOCK_RENDERERS[key](entry, detail, labels))
        else:
            print("項目順ファイルに未知の項目があります(無視):", key)

    return "\n".join(lines)

USGS_FEED_URL = (
    "https://earthquake.usgs.gov/earthquakes/feed/v1.0/summary/"
    "4.5_day.geojson"
)
USGS_CATEGORY = "海外の地震（USGS）"
USGS_EXCLUDE_WORDS = ("japan",)  # 国内は気象庁の情報があるので除外

COUNTRY_NAMES_JA = {
    "American Samoa": "米領サモア", "Afghanistan": "アフガニスタン",
    "Alaska": "アラスカ", "Algeria": "アルジェリア",
    "Argentina": "アルゼンチン", "Australia": "オーストラリア",
    "Bolivia": "ボリビア", "California": "カリフォルニア",
    "Chile": "チリ", "China": "中国", "Colombia": "コロンビア",
    "Costa Rica": "コスタリカ", "Cuba": "キューバ",
    "Dominican Republic": "ドミニカ共和国", "Ecuador": "エクアドル",
    "El Salvador": "エルサルバドル", "Fiji": "フィジー",
    "Greece": "ギリシャ", "Guam": "グアム", "Guatemala": "グアテマラ",
    "Haiti": "ハイチ", "Hawaii": "ハワイ", "Honduras": "ホンジュラス",
    "India": "インド", "Indonesia": "インドネシア", "Iran": "イラン",
    "Italy": "イタリア", "Kazakhstan": "カザフスタン",
    "Kyrgyzstan": "キルギス", "Mexico": "メキシコ",
    "Mongolia": "モンゴル", "Morocco": "モロッコ", "Myanmar": "ミャンマー",
    "Nepal": "ネパール", "New Caledonia": "ニューカレドニア",
    "New Zealand": "ニュージーランド", "Nicaragua": "ニカラグア",
    "Northern Mariana Islands": "北マリアナ諸島", "Pakistan": "パキスタン",
    "Panama": "パナマ", "Papua New Guinea": "パプアニューギニア",
    "Peru": "ペルー", "Philippines": "フィリピン",
    "Puerto Rico": "プエルトリコ", "Russia": "ロシア", "Samoa": "サモア",
    "Solomon Islands": "ソロモン諸島", "South Korea": "韓国",
    "Taiwan": "台湾", "Tajikistan": "タジキスタン", "Tonga": "トンガ",
    "Turkey": "トルコ", "Türkiye": "トルコ", "Vanuatu": "バヌアツ",
    "Venezuela": "ベネズエラ",
}
_COUNTRY_PATTERNS = [
    (re.compile(rf"\b{re.escape(name)}\b"), ja)
    for name, ja in sorted(
        COUNTRY_NAMES_JA.items(), key=lambda item: -len(item[0])
    )
]


def describe_usgs_place(place):
    """英語の地名に、分かる場合は日本語の国名・地域名を添える。"""
    for pattern, ja in _COUNTRY_PATTERNS:
        if pattern.search(place):
            return f"{place}（{ja}）"
    return place


def fetch_usgs_events(settings):
    data = json.loads(fetch_xml(USGS_FEED_URL).decode("utf-8"))
    cutoff = datetime.now(JST) - timedelta(
        hours=settings["usgs_max_age_hours"]
    )

    events = []
    for feature in data.get("features", []):
        props = feature.get("properties") or {}
        coords = (feature.get("geometry") or {}).get("coordinates") or []
        event_id = feature.get("id")
        mag = props.get("mag")
        time_ms = props.get("time")
        place = props.get("place") or ""

        if not event_id or len(coords) < 2:
            continue
        if not isinstance(mag, (int, float)):
            continue
        if not isinstance(time_ms, (int, float)):
            continue
        if props.get("type", "earthquake") != "earthquake":
            continue
        if mag < settings["usgs_min_magnitude"]:
            continue
        if any(word in place.lower() for word in USGS_EXCLUDE_WORDS):
            continue

        occurred = datetime.fromtimestamp(time_ms / 1000, JST)
        if occurred < cutoff:
            continue

        events.append({
            "id": event_id,
            "mag": float(mag),
            "place": place,
            "time": occurred,
            "lon": coords[0],
            "lat": coords[1],
            "depth": coords[2] if len(coords) > 2 else None,
            "url": props.get("url") or "",
        })

    events.sort(key=lambda event: event["time"])
    return events


def build_usgs_message(event):
    depth = event["depth"]
    detail = {
        "success": True,
        "source": "USGS",
        "epicenter": describe_usgs_place(event["place"]),
        "magnitude": f"M{event['mag']:.1f}",
        "origin_time": event["time"].isoformat(),
        "latitude": event["lat"],
        "longitude": event["lon"],
        "depth": f"{depth:.0f}km" if isinstance(depth, (int, float)) else "",
    }
    entry = {"link": event["url"], "updated": ""}
    return build_message(entry, detail, USGS_CATEGORY)


def process_usgs():
    """USGSの海外地震を通知する。失敗しても気象庁の通知には影響させない。"""
    layouts, labels, settings = load_message_layout()
    if not settings["usgs_enabled"]:
        return 0

    try:
        events = fetch_usgs_events(settings)
    except Exception as error:
        print("USGS取得エラー（スキップ）:", error)
        return 0

    seen_status = load_seen_status()
    new_events = [
        event for event in events
        if f"usgs:{event['id']}" not in seen_status
    ]
    print("USGS通知候補件数:", len(new_events))

    for index, event in enumerate(new_events):
        message = build_usgs_message(event)
        print("-" * 35)
        print(message)

        if not send_telegram(message):
            print("USGS通知の送信に失敗。次回実行に持ち越します。")
            return 1

        seen_status[f"usgs:{event['id']}"] = {"status": "complete"}
        seen_status = dict(list(seen_status.items())[-MAX_HISTORY:])
        if not save_seen_ids(seen_status):
            print("履歴を保存できないため、後続の通知を停止します。")
            return 1

        if index < len(new_events) - 1:
            time.sleep(1.1)

    return 0

def chronological_key(prepared_entry):
    value = (
        prepared_entry.get("detail", {}).get("report_time")
        or prepared_entry.get("entry", {}).get("updated", "")
    )
    dt = parse_datetime(value)

    if dt is not None:
        return (0, dt.timestamp())

    # 日時を解釈できない場合はAtomのupdated文字列を補助キーにする。
    updated = prepared_entry.get("entry", {}).get("updated", "")
    return (1, updated)


def process_entries(entries):
    seen_status = load_seen_status()

    prepared = []

    # 詳細電文から正式な発表時刻を取得してから、時系列順に並べる。
    for entry in entries:
        entry_id = get_entry_id(entry)
        if not entry_id:
            continue

        previous_status = seen_status.get(entry_id, {}).get("status")

        # 完全版を通知済みならスキップする。
        if previous_status == "complete":
            print("完全版を通知済みのためスキップ:", entry_id)
            continue

        if is_tsunami_information(entry.get("title", "")):
            continue

        detail = fetch_detail(entry.get("link", ""))
        title = detail.get("title") or entry.get("title", "")

        if is_tsunami_information(title):
            continue

        category = classify_information(title)
        if category is None:
            continue

        # 不完全通知済みで、今回も取得失敗なら再通知しない。
        if previous_status == "incomplete" and not detail.get("success", False):
            print("詳細情報の再取得に失敗。次回再試行:", entry_id)
            continue

        prepared.append({
            "entry": entry,
            "detail": detail,
            "title": title,
            "category": category,
            "previous_status": previous_status,
        })

    prepared.sort(key=chronological_key)

    print("通知候補件数:", len(prepared))

    # 送信失敗時はそこで止める。
    for index, item in enumerate(prepared):
        message = build_message(
            item["entry"],
            item["detail"],
            item["category"],
        )

        print("-" * 35)
        print(message)

        if not send_telegram(message):
            print("送信に失敗したため、後続の通知を次回実行に持ち越します。")
            return 1

        entry_id = get_entry_id(item["entry"])

        if item["detail"].get("success", False):
            seen_status[entry_id] = {"status": "complete"}
        else:
            seen_status[entry_id] = {"status": "incomplete"}

        # 履歴は最新1000件を保持する。
        seen_status = dict(list(seen_status.items())[-MAX_HISTORY:])

        # 1件成功するごとに履歴ファイルへ保存する。
        if not save_seen_ids(seen_status):
            print("履歴を保存できないため、後続の通知を停止します。")
            return 1

        # Telegramの同一チャットへの連続送信を避ける。
        if index < len(prepared) - 1:
            time.sleep(1.1)

    return 0


def main():
    parser = argparse.ArgumentParser(
        description="気象庁の地震情報をTelegramへ通知します。"
    )
    parser.add_argument(
        "--all",
        action="store_true",
        help="地震関連以外も含めてフィード項目を処理候補にします（津波は常に除外）。",
    )
    args = parser.parse_args()
    if os.getenv("TEST_MODE") == "true":
        return run_test()


    try:
        xml_data = fetch_feed()
        all_entries = parse_entries(xml_data)
    except Exception as error:
        error_time = datetime.now(JST).strftime("%Y年%m月%d日 %H:%M:%S")
        error_message = (
            "【気象庁フィード取得エラー】\n"
            f"発生時刻：{error_time}\n"
            f"エラー内容：{type(error).__name__}: {error}"
        )

        print("フィード取得エラー:", error)
        send_telegram(error_message)
        return 1
    entries = all_entries if args.all else filter_earthquakes(all_entries)
    if should_backfill():
        entries = add_backfill_entries(entries, args.all)


    print("フィード取得件数:", len(all_entries))
    print("地震情報候補件数:", len(entries))

    result = process_entries(entries)
    usgs_result = process_usgs()
    return result or usgs_result


def run_with_error_notification():
    try:
        return main()

    except Exception as error:
        error_time = datetime.now(JST).strftime("%Y年%m月%d日 %H:%M:%S")

        error_message = (
            "【プログラム実行エラー】\n"
            f"発生時刻：{error_time}\n"
            f"エラー内容：{type(error).__name__}: {error}"
        )

        print("予期しないプログラムエラー:", error)
        send_telegram(error_message)
        return 1

if __name__ == "__main__":
    raise SystemExit(run_with_error_notification())