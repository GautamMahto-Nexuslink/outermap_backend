"""models."""

from typing import Any, Optional
from pydantic import AliasChoices, BaseModel, Field


# ── Input / Output models ─────────────────────────────────────────────────────

class TrailInput(BaseModel):
    name: str
    lat: Optional[float] = Field(None, validation_alias=AliasChoices("lat", "latitude"))
    lng: Optional[float] = Field(None, validation_alias=AliasChoices("lng", "lon", "longitude"))


class MapRequest(BaseModel):
    location_name: str
    latitude: float
    longitude: float
    is_indoors: bool = False
    trails: list[TrailInput] = []


class DayHours(BaseModel):
    day: str
    open: Optional[str] = None
    close: Optional[str] = None
    is_closed: bool = False


class SeasonalClosure(BaseModel):
    start_date: Optional[str] = None  # "YYYY-MM-DD"
    end_date: Optional[str] = None
    published: bool = False


class WeatherWarning(BaseModel):
    date: str               # "YYYY-MM-DDTHH:MM", local to the location
    alert_types: list[str]  # e.g. ["Extreme Heat"], ["Heavy Rain", "High Wind"], ["Other"]
    message: str
    severity: str           # "low" | "medium" | "high"
    published: bool = False


class TipBlock(BaseModel):
    text: str = ""
    published: bool = False


class Permit(BaseModel):
    name: str
    description: str
    required: bool
    source: str


class Media(BaseModel):
    images: list[str]


class MapBasicInfo(BaseModel):
    map_name: str
    current_map_status: str  # "Open" | "Closed"
    open_time: Optional[str] = None  # "HH:MM"
    close_time: Optional[str] = None
    select_days: str  # "All Days" | "Weekdays" | "Weekends" | "Monday, Tuesday, …"
    city_region: Optional[str] = None
    state_province: Optional[str] = None
    country: Optional[str] = None
    contact_mobile: Optional[str] = None
    contact_email: Optional[str] = None
    website: Optional[str] = None
    metric_distance: str  # "Miles" | "Kilometers"
    detailed_overview: Optional[str] = None
    hours: list[DayHours]


class MapSafetyAlerts(BaseModel):
    seasonal_closures: SeasonalClosure
    weather_warnings: list[WeatherWarning]
    safety_tips: TipBlock
    advisory_tips: TipBlock


class MapDetails(BaseModel):
    basic_info: MapBasicInfo
    map_amenities: list[str]
    permits: list[Permit]
    safety_and_alerts: MapSafetyAlerts
    media: Media


class TrailBasicInfo(BaseModel):
    trail_name: str
    trail_status: str  # "Open" | "Closed" | "Under Maintenance"
    associated_map: str
    activity_type: str
    detailed_overview: str
    synonyms: list[str]
    trail_visibility: bool = True


class TrailMetrics(BaseModel):
    distance: Optional[float] = None
    unit: str  # "miles" | "kilometers"
    estimated_duration_min: Optional[int] = None
    elevation_gain_m: Optional[int] = None
    difficulty_level: Optional[str] = None  # "Easy" | "Moderate" | "Hard"


class TrailAlert(BaseModel):
    alert_type: str
    note: str
    published: bool = False


class TrailSafetyAlerts(BaseModel):
    seasonal_closures: SeasonalClosure
    weather_warnings: list[WeatherWarning]
    trail_alerts: list[TrailAlert]
    safety_tips: TipBlock


class TrailDetails(BaseModel):
    latitude: Optional[float] = None
    longitude: Optional[float] = None
    osm_match: Optional[str] = None  # OSM name the trail was matched to; None = no match
    basic_info: TrailBasicInfo
    metrics: TrailMetrics
    safety_and_alerts: TrailSafetyAlerts
    media: Media


class MapResponse(BaseModel):
    location_name: str
    latitude: float
    longitude: float
    is_indoors: bool
    map_details: MapDetails
    trails: list[TrailDetails]
