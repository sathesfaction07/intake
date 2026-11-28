# Rules vs Gemini on claim forms, typed and scanned

24 generated claim forms (three layouts, varied label wording, a blank field on every fourth), each as a typed PDF and as a degraded scan. Truth is known exactly. Regenerate with `python scripts/evaluate_claims.py report runs/claims.jsonl`.

| Document | Extractor | Fields exactly right | Blank fields given a value | Same route as the truth | Unreadable |
|:--|:--|--:|--:|--:|--:|
| typed | rules | 25/114 (22%) | 0/6 | 16/24 | 0 |
| typed | gemini-3.1-flash-lite | 114/114 (100%) | 0/6 | 24/24 | 0 |
| scan | rules | 0/114 (0%) | 0/6 | 16/24 | 24 |
| scan | gemini-3.1-flash-lite | 113/114 (99%) | 0/6 | 24/24 | 0 |

By layout (fields exactly right):

| Layout | typed rules | typed gemini-3.1-flash-lite | scan rules | scan gemini-3.1-flash-lite |
|:--|--:|--:|--:|--:|
| lines | 25/38 | 38/38 | 0/38 | 37/38 |
| table | 0/38 | 38/38 | 0/38 | 38/38 |
| stacked | 0/38 | 38/38 | 0/38 | 38/38 |
