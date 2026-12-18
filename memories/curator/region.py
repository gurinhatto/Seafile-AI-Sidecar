"""Where the family lives, for the curator's prompts: the seasons and weather by month.

Left alone, the model writes northern-hemisphere seasons: a "winter" December, autumn
leaves, snow. LLM_HOME (Mozambique by default) tells it the family's own calendar. For
Mozambique each month is described; another country is only named, and an empty
LLM_HOME leaves the prompts without it.
"""

from __future__ import annotations

import calendar

from ..config import Settings

MOZAMBIQUE = {
    1: "the hot, humid rainy season (summer), with heavy rain and cyclones possible on the coast",
    2: "the hot, humid rainy season (summer), with heavy rain and cyclones possible on the coast",
    3: "the end of the hot rainy season; still hot, cyclones possible",
    4: "the end of the rains: still warm, the land green and drying out",
    5: "the start of the cool dry season: sunny days, cooler nights",
    6: "the cool dry season, Mozambique's mild winter: sunny warm days, cool nights, no snow",
    7: "the cool dry season, Mozambique's mild winter: sunny warm days, cool nights, no snow",
    8: "the end of the cool dry season: dry, dusty and windy",
    9: "the dry season warming up, before the rains",
    10: "the hot dry season before the rains, when the jacarandas flower in Maputo",
    11: "the start of the hot rainy season (summer), the jacarandas still in flower",
    12: "the hot rainy season (summer): Christmas, New Year and the long school holidays in the heat",
}

MOZAMBIQUE_YEAR = (
    "Mozambique is in the southern hemisphere and the tropics: the hot rainy season (summer) runs from "
    "November to March, the cool dry season (a mild winter, never snow) from May to August, and Christmas "
    "and New Year fall in the summer heat."
)


def home(settings: Settings) -> str:
    return (settings.llm_home or "").strip()


def context(settings: Settings) -> str:
    """One paragraph for every prompt: where the family lives and how its year goes."""
    h = home(settings)
    if not h:
        return ""
    if h.lower() == "mozambique":
        return (f"The family lives in Mozambique. {MOZAMBIQUE_YEAR} Describe seasons and weather the "
                "Mozambican way: never northern-hemisphere seasons (no winter in December, no autumn leaves, "
                "no snow) unless the photos clearly show them.\n")
    return f"The family lives in {h}: describe seasons and weather as they are there, not by another country's calendar.\n"


def _country(place: str | None) -> str | None:
    if not place or "," not in place:
        return None
    return place.rsplit(",", 1)[1].strip() or None


def season(settings: Settings, taken: str | None, places: list[str | None]) -> str:
    """The season at home in the month the photos were taken, or a note that they were taken abroad."""
    h = home(settings)
    if not h or not taken:
        return ""
    abroad = sorted({c for c in (_country(p) for p in places) if c and c.lower() != h.lower()})
    if abroad:
        return (f"These photos were taken abroad ({', '.join(abroad)}): if you mention a season or the weather, "
                f"use that place's, not {h}'s.\n")
    month = int(taken[5:7])
    if h.lower() == "mozambique":
        return f"In Mozambique, {calendar.month_name[month]} is {MOZAMBIQUE[month]}.\n"
    return ""
