"""tips."""

import math
from datetime import date, datetime, timedelta, timezone
from typing import Any, Optional
from .weather import _current_weather_tips


# ── Tip builders ──────────────────────────────────────────────────────────────

def _map_safety_tips(weather: dict, amenities: list[str]) -> list[str]:
    tips = _current_weather_tips(weather)
    if "Drinking Water" not in amenities:
        tips.append("No drinking water is mapped here — bring enough water with you.")
    if "Restrooms" not in amenities:
        tips.append("No restrooms are mapped here — plan accordingly.")
    if "Swimming Area" in amenities:
        tips.append("Swim only in designated areas; lifeguards may not be on duty.")
    if {"Boat Launch", "Marina", "Boat Rental"} & set(amenities):
        tips.append("Wear a life jacket on the water.")
    if "Campsite" in amenities or "Fire Pit" in amenities:
        tips.append("Use fires only in designated fire rings and fully extinguish them.")
    tips.append("Stay on marked trails, carry a map and tell someone your plans; "
                "mobile coverage may be limited.")
    return tips


def _map_advisory_tips(
    tags: dict, closure: Optional[tuple[date, date]], website: Optional[str]
) -> list[str]:
    tips: list[str] = []
    if oh := tags.get("opening_hours"):
        tips.append(f"Posted opening hours: {oh}.")
    if closure:
        tips.append(f"Seasonal closure: {closure[0]:%b %d, %Y} – {closure[1]:%b %d, %Y}.")
    if tags.get("fee") == "yes" or tags.get("charge"):
        tips.append(f"An entry fee applies{': ' + tags['charge'] if tags.get('charge') else ''}.")
    if tags.get("dog") == "no":
        tips.append("Pets are not allowed.")
    elif tags.get("dog") == "leashed":
        tips.append("Pets must be kept on a leash.")
    if tags.get("access") in ("permit", "private", "no"):
        tips.append(f"Access is restricted (access={tags['access']}).")
    if tags.get("smoking") == "no":
        tips.append("Smoking is not permitted.")
    if website:
        tips.append(f"Check {website} for current conditions and closures before visiting.")
    return tips


def _trail_safety_tips(
    tags: dict, minutes: Optional[int], difficulty: str, activity: str, weather: dict
) -> list[str]:
    tips: list[str] = []
    if minutes:
        litres = max(0.5, math.ceil(minutes / 60 * 0.5 * 2) / 2)
        hours, mins = divmod(minutes, 60)
        duration = f"{hours} h {mins} min" if hours else f"{mins} min"
        tips.append(f"Allow about {duration} and carry at least {litres:g} L of water per person.")
    if surface := tags.get("surface"):
        gear = "tyres" if activity in ("Cycling", "Mountain Biking") else "footwear"
        tips.append(f"The surface is {surface.replace('_', ' ')} — use suitable {gear}.")
    if difficulty == "Hard":
        tips.append("This is a demanding trail — make sure your fitness and gear match the route.")
    if tags.get("lit") == "no":
        tips.append("The trail is not lit — plan to finish before dark.")
    if tags.get("trail_visibility") in ("bad", "horrible", "no"):
        tips.append("Markings are faint in places — carry a map or GPS.")
    if activity == "Hiking" and tags.get("bicycle") in ("yes", "designated"):
        tips.append("Shared with cyclists — keep right and listen for bikes.")
    if tags.get("horse") in ("yes", "designated"):
        tips.append("Horses may use this trail — yield to riders.")
    tips.extend(_current_weather_tips(weather))
    return tips
