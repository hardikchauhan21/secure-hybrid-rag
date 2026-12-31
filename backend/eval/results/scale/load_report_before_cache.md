# Load test

Target: `http://127.0.0.1:8000`; 60.0 s per level; 10% of requests are prompt-injection attempts. Client and server share one 4-core machine.

| concurrent users | requests | req/s | p50 ms | p95 ms | p99 ms | errors | 429s | attacks blocked |
|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 1 | 144 | 2.4 | 448.8 | 592.6 | 698.6 | 0 | 0 | 12/12 |
| 4 | 182 | 2.99 | 1481.5 | 2130.6 | 2448.6 | 0 | 0 | 21/21 |
| 8 | 192 | 3.14 | 2930.8 | 3998.2 | 4456.6 | 0 | 0 | 20/20 |
| 16 | 198 | 3.16 | 5700.9 | 8326.2 | 9901.0 | 0 | 0 | 20/20 |
