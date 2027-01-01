# -*- coding: utf-8 -*-
"""
Zero-ML sync of local non-PII workspace assets into Neon Postgres workspace_assets:
- Reference files in data/ (Maturity Scoring Criteria, Tags, tagging_model.pkl, prompts_config.json, custom_agents.json)
- Policy / reference documents in context_docs/
Strictly excludes secrets (llm_config.json), Zoho caches, and raw scan Excel workbooks.
"""

import json
import os

import workspace_store

EXPLICIT_DATA_REFS = [
    "Maturity Scoring Criteria.xlsx",
    "Tags.xlsx",
    "Tags.txt",
    "tagging_model.pkl",
    "Map-procurement_filled.txt",
    "prompts_config.json",
    "custom_agents.json",
]

EXCLUDED_NAMES = {
    "llm_config.json",
    "zoho_local_cache.json",
}


def main():
    print("Initialising workspace_assets table and scan_jobs.job_type column...")
    workspace_store.init_workspace_schema()

    base_dir = os.path.dirname(os.path.abspath(__file__))
    data_folder = os.path.join(base_dir, "data")
    ctx_dir = os.path.join(base_dir, "context_docs")
    uploaded_count = 0

    for fname in EXPLICIT_DATA_REFS:
        if fname.lower() in EXCLUDED_NAMES:
            continue
        fpath = os.path.join(data_folder, fname)
        if not os.path.isfile(fpath):
            continue
        with open(fpath, "rb") as f:
            raw = f.read()
        res = workspace_store.upsert_asset(
            asset_group="data_ref",
            filename=fname,
            file_bytes=raw,
            updated_by="local_sync",
        )
        print(f"  [data_ref] {res['filename']} ({res['size_bytes']:,} bytes)")
        uploaded_count += 1

        if fname == "prompts_config.json":
            try:
                pdata = json.loads(raw.decode("utf-8"))
                proj_ctx = (pdata.get("_project_context") or "").strip()
                if proj_ctx:
                    r_ctx = workspace_store.upsert_asset(
                        asset_group="workspace_meta",
                        filename="project_context.txt",
                        file_bytes=proj_ctx.encode("utf-8"),
                        mime_type="text/plain",
                        updated_by="local_sync",
                    )
                    print(f"  [workspace_meta] {r_ctx['filename']} ({r_ctx['size_bytes']:,} bytes)")
                    uploaded_count += 1
            except Exception as exc:
                print(f"  [warn] Could not parse _project_context from prompts_config.json: {exc}")

    if os.path.isdir(ctx_dir):
        for fname in sorted(os.listdir(ctx_dir)):
            fpath = os.path.join(ctx_dir, fname)
            if not os.path.isfile(fpath) or fname.startswith("~"):
                continue
            with open(fpath, "rb") as f:
                raw = f.read()
            res = workspace_store.upsert_asset(
                asset_group="context_doc",
                filename=fname,
                file_bytes=raw,
                updated_by="local_sync",
            )
            print(f"  [context_doc] {res['filename']} ({res['size_bytes']:,} bytes)")
            uploaded_count += 1

    print(f"\nDone. Synced {uploaded_count} workspace asset(s) into Neon Postgres.")


if __name__ == "__main__":
    main()