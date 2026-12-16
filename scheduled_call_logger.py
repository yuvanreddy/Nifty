import csv
from pathlib import Path

SCHEDULED_CSV = Path("/home/ubuntu/Nifty/nifty_scheduled_calls.csv")
FIELDS = [
    "date", "time", "slot", "action", "tradingsymbol", "expiry",
    "spot", "score", "entry", "stoploss", "target", "lot_size",
    "lot_cost_rs", "iv_pct", "notes",
]


def append_scheduled_call(row: dict) -> None:
    file_exists = SCHEDULED_CSV.exists()
    with SCHEDULED_CSV.open("a", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=FIELDS, extrasaction="ignore")
        if not file_exists:
            writer.writeheader()
        writer.writerow({k: row.get(k, "") for k in FIELDS})
