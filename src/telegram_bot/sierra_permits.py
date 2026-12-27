"""Sierra climbing objectives and their Recreation.gov entry trailheads."""

import re
import unicodedata
from urllib.request import Request

import recgov


EAST = "East Side"
WEST = "West Side · South Sierra"
PERMIT_NAMES = {
    "233262": "Inyo National Forest - Wilderness Permits",
    "233260": "Mt. Whitney",
    "445856": "Humboldt-Toiyabe National Forest – Hoover Wilderness Permits",
    "445857": "Sequoia and Kings Canyon National Parks Wilderness Permits",
}
CATALOG = (
    (EAST, "Mt. Whitney / Mt. Russell / Keeler Needle",
     "East Face / East Buttress / Mountaineer's Route / Fishhook Arête / Mithral Dihedral",
     "233262", "512", "North Fork of Lone Pine Creek", "Whitney Portal"),
    (EAST, "Mt. Whitney (Main Trail Overnight)", "",
     "233260", "166", "Mt. Whitney Trail (Overnight)", "Whitney Portal"),
    (EAST, "Incredible Hulk", "Positive Vibrations / Red Dihedral / Sunspot Dihedral",
     "445856", "8562", "Little Slide Canyon", "Twin Lakes / Robinson Creek"),
    (EAST, "Sawtooth Ridge / Matterhorn Peak", "",
     "445856", "8561", "Robinson Creek", "Twin Lakes"),
    (EAST, "Temple Crag / The Palisades",
     "Venusian Blind / Moon Goddess / Sun Ribbon Arête / North Palisade / Mount Sill / Thunderbolt",
     "233262", "495", "Big Pine Creek North Fork", "Big Pine Creek"),
    (EAST, "Lone Pine Peak", "North Ridge", "233262", "468", "Meysan Lake", "Whitney Portal"),
    (EAST, "Bear Creek Spire", "North Arête / Northeast Ridge",
     "233262", "451", "Little Lakes Valley", "Mosquito Flat"),
    (EAST, "Charlotte Dome (East Side approach)", "",
     "233262", "465", "Kearsarge Pass", "Onion Valley"),
    (EAST, "Mount Conness", "West Ridge / North Ridge", "233262", "506", "Saddlebag Lake", "Saddlebag Lake"),
    (EAST, "Cardinal Pinnacle / Mount Humphreys", "", "233262", "481", "Pine Creek", "Pine Creek"),
    (EAST, "Clyde Minaret / Ritter Range / Banner Peak", "",
     "233262", "436", "Minaret Lake", "Devils Postpile / Agnew Meadows"),
    (EAST, "Mount Mendel / Evolution Basin / Mount Darwin", "",
     "233262", "497", "Lamarck Lakes", "North Lake"),
    (EAST, "Mount Goode / Bishop Pass", "", "233262", "459", "Bishop Pass -South Lake", "South Lake"),
    (WEST, "Charlotte Dome (West Side / Kings Canyon) / East Vidette", "",
     "445857", "44585704", "Bubbs Creek", "Roads End, Kings Canyon"),
    (WEST, "Fin Dome / Painted Lady / Rae Lakes", "",
     "445857", "44585703", "Woods Creek", "Roads End, Kings Canyon"),
    (WEST, "Grand Sentinel / Granite Basin", "",
     "445857", "44585702", "Copper Creek", "Roads End, Kings Canyon"),
    (WEST, "Angel Wings / Valhalla / Hamilton Lakes", "",
     "445857", "44585711", "High Sierra Trail", "Crescent Meadow, Sequoia"),
    (WEST, "Watchtower / Pear Lake / Alta Peak", "", "445857", "44585709", "Lakes Trail", "Wolverton, Sequoia"),
    (WEST, "Sawtooth Peak / Mineral King", "", "445857", "44585717", "Sawtooth Pass", "Mineral King, Sequoia"),
)


def parse_permit_input(value):
    if type(value) is int:
        value = str(value)
    if not isinstance(value, str):
        return None
    value = value.strip()
    if re.fullmatch(r"[0-9]+", value):
        return value
    match = re.fullmatch(
        r"(?:https?://)?(?:www\.)?recreation\.gov/permits/([0-9]+)(?:[/?#]\S*)?",
        value, re.IGNORECASE,
    )
    return match[1] if match else None


def _search_text(value):
    text = unicodedata.normalize("NFKD", value.casefold()).encode("ascii", "ignore").decode()
    return re.sub(r"\bmt\b", "mount", " ".join(re.findall(r"[a-z0-9]+", text)))


def search_permits(query="", *, region="", limit=15, fetch_permit_content=None):
    if limit <= 0:
        return []
    direct_id = parse_permit_input(query)
    terms = _search_text(str(query)).split()
    region = _search_text(region)
    results = []
    for area, name, aliases, permit_id, division_id, division_name, trailhead in CATALOG:
        if region and region not in _search_text(area):
            continue
        permit_name = PERMIT_NAMES[permit_id]
        text = _search_text(" ".join((area, name, aliases, permit_name, division_name, trailhead)))
        matches = direct_id == permit_id if direct_id else all(term in text for term in terms)
        if not matches:
            continue
        results.append({
            "name": name, "region": area, "permit_id": permit_id, "permit_name": permit_name,
            "division_id": division_id, "division_name": division_name, "trailhead": trailhead,
        })
        if len(results) == limit:
            return results
    if direct_id and not results and not region:
        content = (fetch_permit_content or fetch_permit_divisions)(direct_id)
        return [{"name": content["permit_name"], "permit_id": direct_id, "permit_name": content["permit_name"]}]
    return results


def fetch_permit_divisions(permit_id, *, fetch_json_fn=None):
    permit_id = parse_permit_input(permit_id)
    if not permit_id:
        raise ValueError("Use a numeric permit ID or Recreation.gov permit URL.")
    key = f"metadata/permit-{permit_id}.json"
    entry = recgov.load(key, recgov.STATIC_TTL)
    try:
        if entry is not None:
            content = entry["content"]
        else:
            if fetch_json_fn is None:
                from mini_app import fetch_json
                fetch_json_fn = fetch_json
            request = Request(f"https://www.recreation.gov/api/permitcontent/{permit_id}",
                              headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"})
            payload = fetch_json_fn(request, 8)["payload"]
            content = {
                "name": payload["name"],
                "divisions": {
                    str(division_id): {"name": info["name"]} if "name" in info else {}
                    for division_id, info in payload["divisions"].items()
                },
            }
            recgov.save(key, content=content)
        divisions = [
            {"id": str(division_id), "name": info.get("name", str(division_id)).strip()}
            for division_id, info in content["divisions"].items()
        ]
        return {"permit_id": permit_id, "permit_name": content["name"], "divisions": divisions}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        if permit_id not in PERMIT_NAMES:
            raise
        return {
            "permit_id": permit_id, "permit_name": PERMIT_NAMES[permit_id],
            "divisions": [{"id": division_id, "name": division_name}
                          for _, _, _, resource, division_id, division_name, _ in CATALOG if resource == permit_id],
        }
