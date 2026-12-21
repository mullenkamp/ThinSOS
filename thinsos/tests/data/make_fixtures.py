"""Build the offline test fixtures from a probe of a real 52North SOS server (ORC's, 2026-12-20).

    python make_fixtures.py PROBE_DIR SAMPLES_JSON

PROBE_DIR holds the probe's saved files: `orc-availability.json` (one row per listing entry), `orc-foi.json` (the
features as served) and `orc/<quoted offering>.json` (each offering's readings as served, `[[stamp, value], ...]`).
SAMPLES_JSON is the probe's `orc-samples.json` (the first observation object of each sampled answer, as served). The bulk answer is rebuilt in the
served structure (keys, `fields` with their definitions) with a slice of the served readings; the single-measurement
answer is the one ORC served for a one-instant window (2026-12-20 21:18 UTC). The listing's `formatDescriptor` was not
saved by the probe, so the rebuilt listing entries have none (ThinSOS does not read it).
"""

import json
import pathlib
import sys

HERE = pathlib.Path(__file__).parent
OFFERINGS = ('Discharge.Master@EM140', 'Discharge.Master@EM131', 'Rainfall.Master@GT187')


def main(probe, samples):
    probe = pathlib.Path(probe)
    listing = [x for x in json.loads((probe / 'orc-availability.json').read_text()) if x['offering'] in OFFERINGS]
    availability = [{'featureOfInterest': x['foi'], 'observedProperty': x['observed_property'],
                     'offering': x['offering'], 'phenomenonTime': [x['from_'], x['to']],
                     'procedure': x['procedure']} for x in listing]
    (HERE / 'availability.json').write_text(json.dumps({'dataAvailability': availability}, indent=1))

    ids = {o.split('@')[1] for o in OFFERINGS}
    features = {f['identifier']: f for f in json.loads((probe / 'orc-foi.json').read_text()) if f['identifier'] in ids}
    (HERE / 'foi.json').write_text(json.dumps({'featureOfInterest': [features[i] for i in sorted(features)]},
                                              indent=1))

    # the bulk shape: EM140's flow around its 'EMPTY' of 2026-12-18 00:20, in the structure ORC serves
    sample = next(s for s in json.loads(pathlib.Path(samples).read_text())
                  if s['offering'] == 'Discharge.Master@EM131')
    head = sample['first_obs_object']
    fields = json.loads(head[head.index('"fields": ') + 10: head.index(', "values"')])
    values = json.loads((probe / 'orc' / 'Discharge.Master%40EM140.json').read_text())
    i = next(k for k, (_t, v) in enumerate(values) if v == 'EMPTY')
    part = values[i - 3: i + 4]
    bulk = {'type': 'http://www.opengis.net/def/observationType/OGC-OM/2.0/OM_Measurement',
            'procedure': 'Environmental_Monitoring', 'observableProperty': 'Discharge',
            'featureOfInterest': features['EM140'], 'phenomenonTime': [part[0][0], part[-1][0]],
            'resultTime': '2026-12-20T20:18:54.549Z', 'result': {'fields': fields, 'values': part}}
    (HERE / 'bulk_EM140.json').write_text(json.dumps({'observations': [bulk]}, indent=1))

    single = {'type': 'http://www.opengis.net/def/observationType/OGC-OM/2.0/OM_Measurement',
              'procedure': 'Environmental_Monitoring', 'observableProperty': 'Discharge',
              'featureOfInterest': features['EM131'], 'phenomenonTime': '2026-12-20T00:00:00.000Z',
              'resultTime': '2026-12-20T21:18:19.511Z', 'result': {'uom': 'm^3/s', 'value': 0.644}}
    (HERE / 'single_EM131.json').write_text(json.dumps({'observations': [single]}, indent=1))
    print('fixtures written to', HERE)


if __name__ == '__main__':
    main(sys.argv[1], sys.argv[2])
