# -*- coding: utf-8 -*-
"""
Syncs local non-PII workspace assets into Neon Postgres workspace_assets:
- Reference files in data/ (Maturity Scoring Criteria, Tags, tagging_model.pkl, prompts, custom agents)
- Saved project context via backend.load_project_context()
- Policy / reference documents in context_docs/
Strictly excludes secrets (llm_config.json), Zoho caches, and raw scan Excel workbooks.
"""

import os

import backend
import custom_agents
import workspace_store

EXPLICIT_DATA_REFS = [
    "Maturity Scoring Criteria.xlsx",
    "Tags.xlsx",
    "Tags.txt",
    "tagging_model.pkl",
    "Map-procurement_filled.txt",
]

EXCLUDED_NAMES = {
    "llm_config.json",
    "zoho_local_cache.json",
}


def main():
    print("Initialising workspace_assets table and scan_jobs.job_type column...")
    workspace_store.init_workspace_schema()

    _, data_folder, _ = backend.get_paths()
    uploaded_count = 0

    # 1. Explicit data/ reference files
    data_candidates = []
    for fname in EXPLICIT_DATA_REFS:
        fpath = os.path.join(data_folder, fname)
        if os.path.isfile(fpath):
            data_candidates.append(fpath)

    # 2. Prompts file & custom agents file resolved directly from your modules
    for path_fn in (
        lambda: backend.get_prompts_file(),
        lambda: custom_agents.get_custom_agents_file(data_folder),
    ):
        fpath = path_fn()
        if fpath and os.path.isfile(fpath) and fpath not in data_candidates:
            data_candidates.append(fpath)

    for fpath in data_candidates:
        fname = os.path.basename(fpath)
        if fname.lower() in EXCLUDED_NAMES:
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

    # 3. Project context text (read via backend.py directly)
    proj_ctx = backend.load_project_context()
    if proj_ctx and proj_ctx.strip():
        res = workspace_store.upsert_asset(
            asset_group="workspace_meta",
            filename="project_context.txt",
            file_bytes=proj_ctx.encode("utf-8"),
            mime_type="text/plain",
            updated_by="local_sync",
        )
        print(f"  [workspace_meta] {res['filename']} ({res['size_bytes']:,} bytes)")
        uploaded_count += 1

    # 4. Context documents (PDFs / DOCX / TXT in context_docs/)
    ctx_dir = backend.get_context_docs_dir()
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