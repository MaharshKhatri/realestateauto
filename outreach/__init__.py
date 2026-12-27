"""Communication boundary. The review store and application migration are versioned separately."""

VERSION = 1
PRIMARY = "primary"
MARKETS = {
    **dict.fromkeys(
        ("Toledo", "Columbus", "Cleveland", "Dayton", "Akron"),
        ("OH", "America/New_York"),
    ),
    **dict.fromkeys(
        ("Indianapolis", "South Bend", "Fort Wayne"),
        ("IN", "America/Indiana/Indianapolis"),
    ),
    "Gary": ("IN", "America/Chicago"),
    "Detroit": ("MI", "America/Detroit"),
    "Lansing": ("MI", "America/Detroit"),
    "Memphis": ("TN", "America/Chicago"),
}
TARGETS = {"email": 1000, "sms": 500}
