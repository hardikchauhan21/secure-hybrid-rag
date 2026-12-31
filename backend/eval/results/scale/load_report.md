# Load test

Target: `http://127.0.0.1:8000`; 60.0 s per level; 10% of requests are prompt-injection attempts. Client and server share one 4-core machine.

| concurrent users | requests | req/s | p50 ms | p95 ms | p99 ms | errors | 429s | attacks blocked |
|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 1 | 778 | 12.96 | 70.4 | 99.1 | 450.1 | 0 | 0 | 79/79 |
| 4 | 896 | 14.9 | 222.6 | 541.2 | 1645.9 | 0 | 0 | 83/83 |
| 8 | 1109 | 18.43 | 416.1 | 647.3 | 1011.4 | 0 | 0 | 117/117 |
| 16 | 1148 | 19.02 | 675.7 | 1907.3 | 2912.7 | 0 | 0 | 108/108 |
