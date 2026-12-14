"""The crypto service v2 (FINAL-PLAN v3, L2): one separate process, the only holder of unwrapped
data keys. Everything else (the API, capture, the pipeline, agents) asks it over a Unix socket.

* ``providers``: who wraps the class x month keys: the local KMS emulator (development), the
  interim KEK (a systemd credential of the service's own user, until the KMS keys exist) or AWS
  KMS. One setting (``provider`` in the service config) chooses; the key table and every
  envelope stay the same, and interim-wrapped keys are rewrapped under KMS later (no data is
  re-encrypted).
* ``kms_emulator``: a loopback KMS with the KMS JSON API (GenerateDataKey, Decrypt, Encrypt,
  ReEncrypt with EncryptionContext), SigV4-checked principals, key policies and a simulated
  5-20 ms round trip; plus AssumeRole with a session tag for the Restricted key.
* ``tokens``: Entra access-token validation (RS256 against the tenant's JWKS, issuer, audience,
  expiry, the calling app of the on-behalf-of flow, the scope).
* ``door``: the person's permissions, from the existing permission door's decision.
* ``audit``, ``canary``: the append-only decrypt log and both canaries.
* ``grants``: time-boxed Restricted (K2) grants from named issuers, and the builder grant.
* ``beacons``: blind-index beacon sizing (2 <= expected collisions < sqrt(population)).
* ``capture``: encrypt-only sealing for capture (no decrypt for that principal).
* ``server`` / ``client``: the process and its socket protocol.
"""
