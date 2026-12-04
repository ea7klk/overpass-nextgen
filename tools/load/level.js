// One concurrency level per run, so each set of numbers stands alone.
import http from 'k6/http';
import { check } from 'k6';

const TARGET = __ENV.TARGET || 'https://overpass-next.ea7klk.es';
const VUS = parseInt(__ENV.LEVEL || '10', 10);
const DURATION = __ENV.DURATION || '20s';
const QUERY = '[out:json];nwr["communication:amateur_radio:pota"](35,-10,60,30);out count;';

export const options = {
  scenarios: {
    load: { executor: 'constant-vus', vus: VUS, duration: DURATION },
  },
  summaryTrendStats: ['min', 'med', 'avg', 'p(90)', 'p(95)', 'p(99)', 'max'],
};

export default function () {
  const res = http.get(`${TARGET}/api/interpreter?data=${encodeURIComponent(QUERY)}`, {
    timeout: '120s',
  });
  check(res, { ok: (r) => r.status === 200 });
}
