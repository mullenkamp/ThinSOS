ThinSOS - Python API to the 52North SOS implementation
===================================================================
Still a work in progress...but GetCapabilities, GetDataAvailability, GetFeatureOfInterest, and GetObservation have been implemented.

This package was inspired by `py4sos <https://github.com/manuGil/py4sos>`_.

ThinSOS GitHub repo is here: `ThinSOS <https://github.com/mullenkamp/ThinSOS>`_

Installation
------------
ThinSOS can be installed via pip or conda::

  pip install ThinSOS

or::

  conda install -c mullenkamp ThinSOS

Reading an offering with SOSish
-------------------------------
``SOSish`` reads a 52North server by offering, the form Aquarius publishes (``<Parameter>.<Label>@<Location>``)::

  from thinsos import SOSish

  sos = SOSish('https://example.org/service', timeout=60, retries=1)
  df = sos.get_observation('Discharge.Master@EM131', '2026-12-20 00:00', '2026-12-20 06:00')

The answer has one row per reading:

- ``time`` is the reading's time in UTC. Read it rather than ``resultTime``.
- ``result`` holds the value as served. A gap is served as the text ``'EMPTY'``.
- ``uom`` is the unit, per row.

Dates may be strings, Timestamps, datetimes, or datetime64 values. A date without a zone is taken as UTC. Both ends of
the window are included. When both dates are given, the offering is requested even if the availability listing does not
list it. That listing is a snapshot that can be weeks old. Every served stamp must end in ``Z``, or ``SOSError`` is
raised.

Changes in 0.2.0
----------------
- **New ``time`` column.** It holds each reading's time in both of the server's answer shapes. ``resultTime`` is
  unchanged: in the bulk shape it is the reading's time, but in the shape served for a one-reading window it is the
  time the server answered. Code that reads ``resultTime`` should move to ``time``.
- ``SOSish`` takes ``timeout``, ``retries``, and ``on_response``. A read timeout is retried, so a server that never
  answers costs (retries + 1) x timeout. An HTTP error status is returned at once. A 503's ``Retry-After`` header could
  hold a request for hours, so it is not honoured.
- **Stricter dates.** A date of another type raises ``TypeError``, and one date without the other raises
  ``ValueError``. In 0.1.2 both cases silently fell back to the listing's range.
- **Typed errors.** An HTTP error, a body that is not JSON, an exception report, a stamp without ``Z``, and an
  observation in neither shape raise ``SOSError``. The error carries ``status`` and ``text``. It is a ``ValueError``,
  as 0.1.2's errors were.
- ``get_observation(..., dedupe=False)`` keeps every reading as served. The default keeps the first reading at each
  ``time``, as before. ``dedupe`` is keyword-only. In 0.1.2 the fourth positional argument was an unused ``retries``.
- Each observation in an answer is read by its own shape, so an answer mixing the two shapes is read whole. The
  ``SOS`` class now removes duplicates by ``time`` too, so it keeps every reading of such an answer.
- Both ``SOS`` and ``SOSish`` request a window over 24 years in 5-year steps. pandas 3 refuses the ``'60M'`` alias
  that 0.1.2 used for them.
- A feature without a usable geometry gets ``lat`` and ``lon`` NaN, and a listing entry without a time range gets
  ``NaT``. In 0.1.2 either stopped the whole list.
- The dependencies are ``pandas>=2`` and ``urllib3>=2``. ``requests`` is no longer required.
- ``print`` became ``logging``. The unused ``retries`` argument of ``get_observation`` is gone.
- The offline tests are in ``thinsos/tests/test_sosish.py``. The live-server tests run only with ``THINSOS_LIVE=1``.
- **Known limitations.** ``SOSish.get_foi(foi=...)`` and ``SOSish.get_data_availability`` with arguments still do
  not work, so call them without arguments. Only ``time`` requires the ``Z`` suffix: ``resultTime``,
  ``phenomenonTime``, and the listing's stamps are read as UTC when they carry no zone.
