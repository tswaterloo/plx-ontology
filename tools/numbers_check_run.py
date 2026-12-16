"""The nightly number check's entry point (``plx-numbers-check.service``).

``operating.numbers_check`` may not import ``operator_api`` (the layer contract), yet the owner's
pinned panel answer is built there (``panel_answers.stored_face``). This entry point, outside
the layers, hands that reader to the check and runs it unchanged."""

from __future__ import annotations

import sys

from operating import numbers_check
from operator_api import panel_answers


def main(argv=None) -> int:
    return numbers_check.main(argv, face_reader=panel_answers.stored_face)


if __name__ == "__main__":
    sys.exit(main())
