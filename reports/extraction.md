# Extraction accuracy on real scanned forms (FUNSD)

Model: `gemini-3.1-flash-lite`, one call per form with the image and the labels found on it; it returns the value filled in for each label, or nothing when the field is blank. FUNSD's annotations are the truth. Percentages are given with 95% Wilson intervals. Regenerate with `python scripts/evaluate_funsd.py report runs/funsd-*.jsonl`.

| Split | Forms | Fields | Filled: exact | Filled: ANLS | Blank: value invented | Filled: returned blank |
|:--|--:|--:|--:|--:|--:|--:|
| train | 149 | 2798 | 77.1% (75% to 79%) | 0.857 | 28.4% (26% to 31%) | 3.0% (2% to 4%) |
| test | 50 | 885 | 78.2% (74% to 82%) | 0.879 | 27.3% (23% to 32%) | 1.9% (1% to 4%) |
| train, label-echo guard | 149 | 2798 | 76.3% (74% to 78%) | 0.848 | 18.1% (16% to 21%) | 5.8% (5% to 7%) |
| test, label-echo guard | 50 | 885 | 77.6% (74% to 81%) | 0.873 | 19.5% (16% to 24%) | 5.2% (4% to 8%) |

Forms the model could not read: 0.

**What the 404 values returned for fields FUNSD marks blank are** (both splits): 138 repeat the label itself, 41 are a checkbox mark or N/A, and 225 are other text. FUNSD does not link every value to its label: in the cases checked against the scans, the other text was printed on the form beside the label. So that column is an upper bound on invented values, not a rate. Echoed labels are a real error, and the guard (chosen on the training split) blanks them.

## Is the model's confidence usable for routing?

Exact-match rate by the confidence the model gave (both splits):

| Confidence | Fields | Exactly right |
|:--|--:|--:|
| 0.50 to 0.80 | 4 | 50.0% (15% to 85%) |
| 0.80 to 0.90 | 12 | 0.0% (0% to 24%) |
| 0.90 to 0.95 | 83 | 51.8% (41% to 62%) |
| 0.95 to 0.99 | 135 | 46.7% (38% to 55%) |
| 0.99 to 1.00 | 3449 | 77.2% (76% to 79%) |

**No confidence level is safe for automatic routing.** On the training split, no threshold gives fields that are exactly right 98% of the time. The model rates 94% of all fields 0.99 or higher, and those are exactly right only 77% of the time. Its confidence does not separate right from wrong, so a scan's fields are a draft for a reviewer, never a reason to skip review.

Median 4.4 s and 1331 input tokens per form.
