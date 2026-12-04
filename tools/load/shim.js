// Load profile for the Overpass shim.
//
// One scenario per concurrency level, run in sequence, so the numbers are
// directly comparable: same query, same duration, only the number of virtual
// users changes.
//
// The query is the one the deployed consumers actually send -- a count over a
// wide bbox by tag -- so the result reflects real use rather than a synthetic
// cheap endpoint like /healthz.
import http from 'k6/http';
import { check } from 'k6';

const TARGET = __ENV.TARGET || 'https://overpass-next.ea7klk.es';
const QUERY = '[out:json];nwr["communication:amateur_radio:pota"](35,-10,60,30);out count;';
const DURATION = __ENV.DURATION || '20s';

export const options = {
  scenarios: {
    c10:  { executor: 'constant-vus', vus: 10,  duration: DURATION, tags: { level: '10' } },
    c50:  { executor: 'constant-vus', vus: 50,  duration: DURATION, tags: { level: '50' }, startTime: '25s' },
    c100: { executor: 'constant-vus', vus: 100, duration: DURATION, tags: { level: '100' }, startTime: '50s' },
  },
  thresholds: {
    http_req_failed: ['rate<0.05'],
  },
  summaryTrendStats: ['min', 'med', 'avg', 'p(90)', 'p(95)', 'p(99)', 'max'],
};

export default function () {
  const res = http.get(`${TARGET}/api/interpreter?data=${encodeURIComponent(QUERY)}`, {
    tags: { name: 'count-bbox' },
    timeout: '60s',
  });
  check(res, { 'ok': (r) => r.status === 200 });
}
