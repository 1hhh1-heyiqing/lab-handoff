import os
from pathlib import Path

API_KEY = os.environ.get("DEMO_API_KEY", "")
DATA = Path(__file__).parent / "data" / "scores.csv"


def average_score():
    rows = DATA.read_text().splitlines()[1:]
    return sum(int(r.split(",")[1]) for r in rows) / len(rows)


if __name__ == "__main__":
    print("avg score:", average_score())
