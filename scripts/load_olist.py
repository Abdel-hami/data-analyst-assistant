"""Loads the Olist CSVs into one SQLite file.

    pip install pandas
    python scripts/load_olist.py

Reads  data/olist_data/*.csv   ->   writes  data/olist.db
Then set  DB_PATH=data/olist.db  in your .env
"""
import sqlite3
import sys
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
CSV_DIR = ROOT / "data" / "olist_data"
DB_PATH = ROOT / "data" / "olist.db"

# table -> columns to index (speeds up the joins the agent will write)
INDEXES = {
    "customers": ["customer_id", "customer_unique_id"],
    "orders": ["order_id", "customer_id"],
    "order_items": ["order_id", "product_id", "seller_id"],
    "order_payments": ["order_id"],
    "order_reviews": ["order_id"],
    "products": ["product_id"],
    "sellers": ["seller_id"],
    "geolocation": ["geolocation_zip_code_prefix"],
}


def table_name(csv_path: Path) -> str:
    """olist_order_items_dataset.csv -> order_items"""
    name = csv_path.stem
    name = name.removeprefix("olist_").removesuffix("_dataset")
    return name


def main() -> None:
    csvs = sorted(CSV_DIR.glob("*.csv"))
    if not csvs:
        sys.exit(f"No CSV files found in {CSV_DIR}")

    DB_PATH.unlink(missing_ok=True)
    conn = sqlite3.connect(DB_PATH)

    for path in csvs:
        name = table_name(path)
        df = pd.read_csv(path)  # dates stay as text 'YYYY-MM-DD HH:MM:SS' (works with strftime)
        df.to_sql(name, conn, index=False, chunksize=50_000)
        print(f"{name:<35} {len(df):>9,} rows")

    for table, cols in INDEXES.items():
        for col in cols:
            try:
                conn.execute(f'CREATE INDEX IF NOT EXISTS idx_{table}_{col} ON "{table}"("{col}")')
            except sqlite3.OperationalError as e:
                print(f"skip index {table}.{col}: {e}")

    conn.commit()
    conn.close()
    print(f"\nCreated {DB_PATH}  ({DB_PATH.stat().st_size / 1e6:.0f} MB)")


if __name__ == "__main__":
    main()
