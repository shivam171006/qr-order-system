# Copy this file to config.py for local runs.
# NEVER commit real passwords or SECRET_KEY to GitHub.
# Generate SECRET_KEY: python -c "import secrets; print(secrets.token_hex(32))"

KITCHEN_PASSWORD = "change-me"
OWNER_PASSWORD = "change-me"
SECRET_KEY = "change-me"
TABLES = 10

RESTAURANT_NAME = "Apna Restaurant"
GSTIN = ""        # GST number ho to yahan daalo (e.g. "23ABCDE1234F1Z5")
GST_PERCENT = 5   # 0 to 28 integer (0 => Bill of Supply)

# Phase 5: Free dynamic UPI QR
UPI_ID = ""       # e.g. "yourname@ptyes"
UPI_NAME = "Apna Restaurant"

# Phase 6: Optional Google Review link (shown after 4-5 star feedback)
GOOGLE_REVIEW_URL = ""

# Local dev = False; Cloud over HTTPS = True
HTTPS_ONLY = False
TRUST_PROXY_HEADERS = False
