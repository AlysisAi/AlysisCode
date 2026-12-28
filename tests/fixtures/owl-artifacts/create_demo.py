"""Build the expense demo and print the verified artifact receipt."""

import json
import os
import sys
from pathlib import Path

from alysis_code.acp.owl_files import OwlFileTools

if len(sys.argv) != 2:
    raise SystemExit("Pass an isolated engine data folder.")

target = Path(sys.argv[1]).resolve()
if target.exists():
    raise SystemExit("Choose a new engine data folder for the fixture.")
os.environ["ALYSIS_DATA_DIR"] = str(target)
csv = Path(__file__).with_name("expenses.csv").read_text(encoding="utf-8")
files = OwlFileTools()
files.begin("dev-owl", {"alysis": {"owlFiles": [{"name": "expenses.csv", "text": csv}]}})
tools = files.tools()
transactions = tools["read_owl_csv"].run({"name": "expenses.csv"})
totals = tools["group_owl_csv"].run(
    {
        "name": "expenses.csv",
        "groupColumn": "category",
        "dateColumn": "date",
        "per": "month",
        "sumColumn": "amount",
    }
)
currency = '#,##0.00 "€"'
receipt = tools["make_owl_file"].run(
    {
        "name": "expenses-by-category.xlsx",
        "summary": (
            f"{totals['rowCount']} rows grouped into {totals['categoryCount']} categories "
            f"across {totals['monthCount']} months"
        ),
        "sheets": [
            {
                "name": "Expenses",
                "rows": [
                    ["Date", "Category", "Amount", "Currency"],
                    *[
                        [day, cat, float(amount), code]
                        for day, cat, amount, code in transactions["rows"]
                    ],
                ],
                "formats": {"Date": "yyyy-mm-dd", "Amount": currency},
            },
            {
                "name": "By category",
                "rows": [["Category", "Month", "Total"], *totals["rows"]],
                "formats": {"Total": currency},
            },
        ],
    }
)
print(json.dumps(receipt["_owl_artifact"]))
