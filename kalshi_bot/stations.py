"""Settlement stations for Kalshi daily high-temperature series.

Each market's rules name a climate station (e.g. "CLINYC" = Central Park).
Coordinates are the station itself, not the city centre -- a few miles
matters for a 2-degree bracket.
"""

STATIONS: dict[str, dict] = {
    "KXHIGHNY":    {"city": "New York",      "icao": "KNYC", "lat": 40.7790, "lon": -73.9693,  "tz": "America/New_York"},
    "KXHIGHCHI":   {"city": "Chicago",       "icao": "KMDW", "lat": 41.7868, "lon": -87.7522,  "tz": "America/Chicago"},
    "KXHIGHMIA":   {"city": "Miami",         "icao": "KMIA", "lat": 25.7906, "lon": -80.3164,  "tz": "America/New_York"},
    "KXHIGHAUS":   {"city": "Austin",        "icao": "KAUS", "lat": 30.1830, "lon": -97.6799,  "tz": "America/Chicago"},
    "KXHIGHLAX":   {"city": "Los Angeles",   "icao": "KLAX", "lat": 33.9382, "lon": -118.3866, "tz": "America/Los_Angeles"},
    "KXHIGHDEN":   {"city": "Denver",        "icao": "KDEN", "lat": 39.8466, "lon": -104.6562, "tz": "America/Denver"},
    "KXHIGHPHIL":  {"city": "Philadelphia",  "icao": "KPHL", "lat": 39.8733, "lon": -75.2268,  "tz": "America/New_York"},
    "KXHIGHTSEA":  {"city": "Seattle",       "icao": "KSEA", "lat": 47.4447, "lon": -122.3136, "tz": "America/Los_Angeles"},
    "KXHIGHTDC":   {"city": "Washington DC", "icao": "KDCA", "lat": 38.8483, "lon": -77.0342,  "tz": "America/New_York"},
    "KXHIGHTHOU":  {"city": "Houston",       "icao": "KHOU", "lat": 29.6375, "lon": -95.2825,  "tz": "America/Chicago"},
    "KXHIGHTBOS":  {"city": "Boston",        "icao": "KBOS", "lat": 42.3606, "lon": -71.0097,  "tz": "America/New_York"},
    "KXHIGHTATL":  {"city": "Atlanta",       "icao": "KATL", "lat": 33.6297, "lon": -84.4422,  "tz": "America/New_York"},
    "KXHIGHTLV":   {"city": "Las Vegas",     "icao": "KLAS", "lat": 36.0719, "lon": -115.1634, "tz": "America/Los_Angeles"},
    "KXHIGHTMIN":  {"city": "Minneapolis",   "icao": "KMSP", "lat": 44.8831, "lon": -93.2289,  "tz": "America/Chicago"},
    "KXHIGHTNOLA": {"city": "New Orleans",   "icao": "KMSY", "lat": 29.9928, "lon": -90.2508,  "tz": "America/Chicago"},
    "KXHIGHTOKC":  {"city": "Oklahoma City", "icao": "KOKC", "lat": 35.3889, "lon": -97.6006,  "tz": "America/Chicago"},
}

# Daily-low series: same bracket structure, traded with the favourite rule only
# (no forecast model is run for them).
LOW_SERIES = ["KXLOWTNYC", "KXLOWTMIA", "KXLOWTAUS", "KXLOWTLAX", "KXLOWTDEN", "KXLOWTPHIL"]
