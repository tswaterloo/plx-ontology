"""The record door (security plan v4 section 2.4, build plan 12-14 part B): the one place that
opens what the Workbench keeps encrypted (Ask history and kept answers, Assist summaries,
notes, HR/payroll/legal under a grant, the search index's keys).

It is an AWS Lambda in its own Crypto account (``handler``), called through its function URL
(IAM auth: AWS tells it which role called) with the person's Entra token. Until the accounts
exist the same code runs on the box with the interim local key (``local``), shaped so its data
keys are rewrapped under KMS later without re-encrypting any value (``rewrap``).

* ``policy``: who may open what, decided by the door from signed inputs only: the token's
  app roles and the row's access label (bound into the ciphertext: a relabelled row does not
  open). The policy file ships inside the signed code package.
* ``state``: the door's small durable state (budget counters, freezes, the global stop,
  grants, the JWKS keys first seen): DynamoDB in AWS, SQLite locally, the same conditional
  writes.
* ``budgets``: per person and per job, ``session_breaker.TRIP_FACTOR`` (10) times measured
  normal (``budgets.json``); over it the principal freezes until a named lifter (never
  themselves) lifts it; a global breaker and a stop switch.
* ``jwks``: Entra's signing keys as copied into the Crypto account, a key refused until it has
  been seen for ``min_age`` (an alarm on every new key).
* ``door``: the ops (open, open_restricted, issue/revoke grant, lift, stop, resume, status).
* ``client`` / ``sealed``: the API side: encrypt-only sealing of stored text (the box can
  write but not read back) and one batched door call per page or Ask read.
* ``cutoff`` / ``jwks_copy``: the Security Tooling functions (key disable on unusual KMS use;
  hourly copy of Entra's keys).

Nothing here is switched on: ``PLX_RECORD_SEAL`` is off by default and no unit starts a door.
"""
