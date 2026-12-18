"""Settings for the Seed Manual Studio (standalone app).

Paste your Gemini API key once, between the quotes.
Get a key at: https://aistudio.google.com/apikey

IMPORTANT
- Keep this file private. Do not email it, upload it, or put it in a shared folder.
- If this file was ever shared or uploaded, create a new key and replace the old one.
"""

# Paste your NEW key between the quotes, for example: "AIzaSy...."
GEMINI_API_KEY = ""

# Primary model
GEMINI_MODEL = "gemini-3.1-flash-lite"

# Fallbacks tried only when the current model is busy or its quota is used up.
GEMINI_MODEL_FALLBACKS = [
    "gemini-3.5-flash-lite",
    "gemma-4-31b-it",
    "gemma-4-26b-it",
]

# Websites the Studio may download source material from (subdomains included).
ALLOWED_SOURCE_DOMAINS = [
    "icar.org.in", "icar.gov.in",
    "seedtest.org",
    "seednet.gov.in",
    "agricoop.nic.in", "agricoop.gov.in", "dac.gov.in",
]
