`toolchain_check_page.html.gz`: the page `deploy/ask-shell/web_toolchain.py` builds to check a snapshot.
It is web-artifacts-builder's React + Tailwind + shadcn/ui project (slider, tabs) with Recharts, d3 and
motion, bundled by Parcel into one HTML file (826,474 bytes) offline in the Ask sandbox on 12-15. The
bundled libraries are MIT/ISC licensed. `operator_api.tests.test_file_build` uses it to show that the
render check keeps a real bundle (it judges what a page does, not strings in it).
