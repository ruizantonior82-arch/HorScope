# -*- coding: utf-8 -*-
"""
One-time / incremental seeder: initialises Neon Postgres schema and uploads local
data/*.xlsx horizon scans into the shared cloud pool with automatic PII scrubbing.
"""

import os
import sys

import pandas as pd

import db_store


def main():
    base_dir = os.path.dirname(os.path.abspath(__file__))
    data_dir = os.path.join(base_dir, "data")

    print("Initialising Neon Postgres schema (pgvector + FTS + Queue/Registry tables)...")
    db_store.init_schema()
    print("Schema ready.")

    if not os.path.exists(data_dir):
        print(f"No data/ folder found at {data_dir}. Exiting.")
        return

    files = sorted(
        f for f in os.listdir(data_dir)
        if f.endswith(".xlsx") and not f.startswith("~")
    )
    if not files:
        print("No .xlsx files found in data/.")
        return

    print(f"Found {len(files)} workbook(s) in data/. Beginning PII-scrubbed ingestion...")
    total_ins = 0
    total_merged = 0

    for idx, fname in enumerate(files, start=1):
        fpath = os.path.join(data_dir, fname)
        try:
            df = pd.read_excel(fpath)
            res = db_store.ingest_dataframe_to_pool(
                df=df,
                filename=fname,
                uploaded_by="local_seed",
                visibility="shared_pool",
            )
            total_ins += res["rows_inserted"]
            total_merged += res["rows_merged"]
            pii_txt = ", ".join(res["pii_columns_dropped"]) if res["pii_columns_dropped"] else "None"
            print(
                f"[{idx}/{len(files)}] {fname} -> "
                f"+{res['rows_inserted']} new | {res['rows_merged']} merged | "
                f"{res['rows_skipped']} skipped | PII dropped: {pii_txt}"
            )
        except Exception as e:
            print(f"[{idx}/{len(files)}] SKIPPED {fname}: {e}")

    stats = db_store.get_pool_stats()
    print(
        f"\nDone. Cloud pool totals: {stats['shared_innovations']:,} unique innovations, "
        f"{stats['observations']:,} longitudinal observations across {stats['upload_batches']} batch(es)."
    )


if __name__ == "__main__":
    main()