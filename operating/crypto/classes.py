"""The data classes, defined once. Each class has its own KMS key (KEK), so one class's key
opens nothing of another class. The one-byte code is written into every envelope header."""
from __future__ import annotations

import enum


class DataClass(str, enum.Enum):
    COMMS = "comms"          # email / Teams / SharePoint text, attachment text
    IDENTITY = "identity"    # the tokenisation vault: names, email addresses, phone numbers
    SEARCH = "search"        # the blind-index root key (HMAC tokens), nothing else
    BACKUP = "backup"        # backup and export archives
    RESTRICTED = "restricted"  # payroll / HR / legal content: its own KMS key (K2), opened
                               # only under a time-boxed grant (operating.crypto_service.grants)
    CONFIDENTIAL = "confidential"  # what the Workbench keeps of its own (Ask history and kept
                                   # answers, Assist summaries, notes): K1, opened only by the
                                   # record door (operating.record_door), security plan v4

    @property
    def code(self) -> int:
        return CLASS_CODES[self]

    @classmethod
    def from_code(cls, code: int) -> "DataClass":
        for member, value in CLASS_CODES.items():
            if value == code:
                return member
        raise ValueError(f"unknown data class code {code}")


CLASS_CODES = {DataClass.COMMS: 1, DataClass.IDENTITY: 2, DataClass.SEARCH: 3, DataClass.BACKUP: 4,
               DataClass.RESTRICTED: 5, DataClass.CONFIDENTIAL: 6}
