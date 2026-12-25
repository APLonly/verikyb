import http from 'k6/http';
import { check, sleep } from 'k6';

export const options = {
  vus: 2,
  duration: '20s',
  gracefulStop: '2s',
  thresholds: {
    http_req_failed: ['rate<0.01'],
    http_req_duration: ['p(95)<2000'],
    checks: ['rate==1'],
  },
};

export default function () {
  // Run only on the disposable Compose app network. No arbitrary target or model calls.
  const response = http.get('http://api:8000/health', { timeout: '4s', redirects: 0 });
  check(response, {
    'health returns HTTP 200': (r) => r.status === 200,
    'health payload is ready': (r) => {
      try { return r.json('status') === 'ok'; } catch (_) { return false; }
    },
  });
  sleep(1);
}
