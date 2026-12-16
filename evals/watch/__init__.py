"""The quality watch: the system that keeps finding what is wrong with the app at scale, nightly.

Three checks over the live app and the records, each graded against an independent truth:

* ``ask``: a rotating sample of the question bank (``evals.qbank``: templates instantiated on
  real records, each with its own SQL truth), asked through the deployed app, graded on its
  numbers, names and dates and on every cited source opening (``core``);
* ``needs``: each pilot person's open Needs-you items and recent inbound mail judged by a model
  against the source messages: precision (a real ask, the right owner, still open, a sensible
  action) and recall (a real ask that got no item) (``needs``);
* ``census``: every page, route, API endpoint and Home/Insights module, enumerated from the
  code, opened as the owner reader, and set against the checks that cover it (``census``).

``nightly`` runs them, keeps the score history and writes the status record. Retired 12-15 (owner): unscheduled, no alarm reads it. See docs/quality-watch.md.
"""
