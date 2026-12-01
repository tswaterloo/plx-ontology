"""The identity vault's token grammar, defined once (no crypto imports, so the served-text
funnel ``operating.card_text`` can test a string for a token at no cost):
``tk_`` + 26 lower-case base32 characters (128 random bits), written by
``operating.crypto.vault.new_token``."""
from __future__ import annotations

import re

TOKEN_PREFIX = "tk_"
TOKEN_LENGTH = len(TOKEN_PREFIX) + 26
# guard-ok: syntax of the vault's own identifiers, never meaning read from text
TOKEN_RE = re.compile(r"tk_[a-z2-7]{26}(?![a-z2-7])")
