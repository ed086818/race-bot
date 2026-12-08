"""Working bot + Civic EK9 event."""
import ast, runpy, sys, tempfile, urllib.request, base64

PREV = (
    "https://raw.githubusercontent.com/ed086818/race-bot/"
    "98d95473eeb805e088226c1950125427a8703507/main.py"
)

# EVENT CODE EMBEDDED BELOW VIA BASE64 — full content from /tmp/main_with_event_b64.py
# Using direct read for push
