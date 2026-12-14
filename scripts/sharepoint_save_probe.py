"""The read-only live check of saving to SharePoint (``operator_api.sharepoint_save.main``):
``python3 -m scripts.sharepoint_save_probe probe [--person a@b --drive X --folder Y]``.
GET only; prints counts and states (live check ``sharepoint.save_made_file``)."""
from __future__ import annotations

from operator_api.sharepoint_save import main

if __name__ == "__main__":
    raise SystemExit(main())
