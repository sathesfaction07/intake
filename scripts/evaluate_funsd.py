"""Field accuracy on FUNSD's real scanned forms, and the confidence threshold for auto-routing.

    python scripts/evaluate_funsd.py run --split train --out runs/funsd-train.jsonl --resume
    python scripts/evaluate_funsd.py run --split test --out runs/funsd-test.jsonl --resume
    python scripts/evaluate_funsd.py report runs/funsd-train.jsonl runs/funsd-test.jsonl

Needs FUNSD unpacked under data/raw/funsd (see README) and GOOGLE_API_KEY (free tier). One
model call per form. Runs are resumable; a quota stop exits 3, and running again continues.
The threshold is chosen on the training split and only reported on the test split.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from intake.extract import TryLater, UnreadableDocument  # noqa: E402
from intake.funsd import anls, echoes_label, exact, guarded, load_split, normalise  # noqa: E402
from intake.gemini import DEFAULT_MODEL, client_from_env, read_form  # noqa: E402

FUNSD = ROOT / "data" / "raw" / "funsd" / "dataset"
TARGET = 0.98  # fields at or above the threshold must be exactly right this often (train)
BUCKETS = [(0.0, 0.5), (0.5, 0.8), (0.8, 0.9), (0.9, 0.95), (0.95, 0.99), (0.99, 1.01)]


def run(args: argparse.Namespace) -> int:
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    done = set()
    if args.resume and out.exists():
        done = {json.loads(line)["form"] for line in out.read_text("utf-8").splitlines() if line}
    forms = [f for f in load_split(FUNSD, args.split) if f.fields and f.id not in done]
    if args.limit:
        forms = forms[: args.limit]
    client = client_from_env()
    gap = 60 / args.rpm if args.rpm else 0
    print(f"{len(forms)} forms to read ({len(done)} already in {out})")
    for n, form in enumerate(forms, 1):
        started = time.perf_counter()
        error, usage, values = "", {}, []
        for attempt in range(6):
            try:
                values, usage = read_form(
                    client, args.model, form.image.read_bytes(), [f.label for f in form.fields]
                )
                break
            except TryLater as e:
                if "per day" in str(e).lower() or attempt == 5:
                    print(f"stopped at form {n}: {e} (run again to resume)")
                    return 3
                wait = max(30, e.retry_after_s)
                print(f"  {e}; waiting {wait} s")
                time.sleep(wait)
            except UnreadableDocument as e:
                error = str(e)
                break
        record = {
            "form": form.id,
            "split": args.label or args.split,
            "model": args.model,
            "seconds": round(time.perf_counter() - started, 2),
            "usage": usage,
            "error": error,
            "fields": [
                {"label": f.label, "truth": f.value, "predicted": p, "confidence": c}
                for f, (p, c) in zip(
                    form.fields, values or [("", 0.0)] * len(form.fields), strict=True
                )
            ],
        }
        with out.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record) + "\n")
        right = sum(exact(x["predicted"], x["truth"]) for x in record["fields"])
        print(f"[{n}/{len(forms)}] {form.id}: {right}/{len(form.fields)} exact")
        if gap:
            time.sleep(max(0.0, gap - (time.perf_counter() - started)))
    return 0


def wilson(k: int, n: int, z: float = 1.96) -> tuple[float, float]:
    if not n:
        return 0.0, 0.0
    p = k / n
    centre = (p + z * z / (2 * n)) / (1 + z * z / n)
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / (1 + z * z / n)
    return max(0.0, centre - half), min(1.0, centre + half)


def pct(k: int, n: int) -> str:
    lo, hi = wilson(k, n)
    return f"{k / n:.1%} ({lo:.0%} to {hi:.0%})" if n else "n/a"


def load_runs(paths: list[str]) -> dict[str, list[dict]]:
    by_split: dict[str, list[dict]] = {}
    for p in paths:
        for line in Path(p).read_text("utf-8").splitlines():
            if line:
                r = json.loads(line)
                by_split.setdefault(r["split"], []).append(r)
    return by_split


def fields_of(records: list[dict]) -> list[dict]:
    return [f for r in records if not r["error"] for f in r["fields"]]


def threshold_for(fields: list[dict], target: float = TARGET) -> float:
    """The lowest confidence at which fields at or above it are exactly right `target` of
    the time: the auto-routing threshold."""
    for t in sorted({round(f["confidence"], 3) for f in fields}):
        above = [f for f in fields if f["confidence"] >= t]
        if above and sum(exact(f["predicted"], f["truth"]) for f in above) / len(above) >= target:
            return t
    return 1.01


def report(args: argparse.Namespace) -> int:
    runs = load_runs(args.runs)
    model = next(iter(runs.values()))[0]["model"]
    lines = [
        "# Extraction accuracy on real scanned forms (FUNSD)",
        "",
        f"Model: `{model}`, one call per form with the image and the labels found on it; it "
        "returns the value filled in for each label, or nothing when the field is blank. "
        "FUNSD's annotations are the truth. Percentages are given with 95% Wilson intervals. "
        "Regenerate with `python scripts/evaluate_funsd.py report runs/funsd-*.jsonl`.",
        "",
        "| Split | Forms | Fields | Filled: exact | Filled: ANLS | Blank: value invented "
        "| Filled: returned blank |",
        "|:--|--:|--:|--:|--:|--:|--:|",
    ]
    rows = [(s, False) for s in ("train", "test")] + [(s, True) for s in ("train", "test")]
    for split, guard in rows:
        records = runs.get(split, [])
        fs = fields_of(records)
        if not fs:
            continue
        if guard:
            fs = [{**f, "predicted": guarded(f["label"], f["predicted"])} for f in fs]
        filled = [f for f in fs if normalise(f["truth"])]
        blank = [f for f in fs if not normalise(f["truth"])]
        ex = sum(exact(f["predicted"], f["truth"]) for f in filled)
        score = sum(anls(f["predicted"], f["truth"]) for f in filled) / max(1, len(filled))
        invented = sum(bool(normalise(f["predicted"])) for f in blank)
        dropped = sum(not normalise(f["predicted"]) for f in filled)
        name = f"{split}, label-echo guard" if guard else split
        lines.append(
            f"| {name} | {len(records)} | {len(fs)} | {pct(ex, len(filled))} | {score:.3f} | "
            f"{pct(invented, len(blank))} | {pct(dropped, len(filled))} |"
        )
    errors = sum(bool(r["error"]) for rs in runs.values() for r in rs)
    lines += ["", f"Forms the model could not read: {errors}."]
    blanks = [
        f
        for rs in runs.values()
        for f in fields_of(rs)
        if not normalise(f["truth"]) and normalise(f["predicted"])
    ]
    if blanks:
        echo = sum(echoes_label(f["label"], f["predicted"]) for f in blanks)
        marks = sum(
            normalise(f["predicted"]) in ("x", "v", "yes", "no", "na")
            and not echoes_label(f["label"], f["predicted"])
            for f in blanks
        )
        lines += [
            "",
            f"**What the {len(blanks)} values returned for fields FUNSD marks blank are** "
            f"(both splits): {echo} repeat the label itself, {marks} are a checkbox mark or "
            f"N/A, and {len(blanks) - echo - marks} are other text. FUNSD does not link every "
            "value to its label: in the cases checked against the scans, the other text was "
            "printed on the form beside the label. So that column is an upper bound on "
            "invented values, not a rate. Echoed labels are a real error, and the guard "
            "(chosen on the training split) blanks them.",
        ]

    train, test = fields_of(runs.get("train", [])), fields_of(runs.get("test", []))
    if train and test:
        t = threshold_for(train)
        above = [f for f in test if f["confidence"] >= t]
        right = sum(exact(f["predicted"], f["truth"]) for f in above)
        lines += [
            "",
            "## Is the model's confidence usable for routing?",
            "",
            "Exact-match rate by the confidence the model gave (both splits):",
            "",
            "| Confidence | Fields | Exactly right |",
            "|:--|--:|--:|",
        ]
        for lo, hi in BUCKETS:
            b = [f for f in train + test if lo <= f["confidence"] < hi]
            if b:
                k = sum(exact(f["predicted"], f["truth"]) for f in b)
                lines.append(f"| {lo:.2f} to {min(hi, 1):.2f} | {len(b)} | {pct(k, len(b))} |")
        high = [f for f in train + test if f["confidence"] >= 0.99]
        if t > 1:
            lines += [
                "",
                f"**No confidence level is safe for automatic routing.** On the training "
                f"split, no threshold gives fields that are exactly right {TARGET:.0%} of the "
                f"time. The model rates {len(high) / len(train + test):.0%} of all fields 0.99 "
                "or higher, and those are exactly right only "
                f"{sum(exact(f['predicted'], f['truth']) for f in high) / len(high):.0%} of the "
                "time. Its confidence does not separate right from wrong, so a scan's fields "
                "are a draft for a reviewer, never a reason to skip review.",
            ]
        else:
            lines += [
                "",
                f"Threshold chosen on the training split: the lowest confidence at which fields "
                f"at or above it were exactly right {TARGET:.0%} of the time: **{t:.2f}**.",
                "",
                f"On the test split, {len(above)} of {len(test)} fields "
                f"({len(above) / len(test):.0%}) reach it, and {pct(right, len(above))} of "
                "those are exactly right.",
            ]
    secs = [r["seconds"] for rs in runs.values() for r in rs]
    tokens = [r["usage"].get("input_tokens", 0) for rs in runs.values() for r in rs if r["usage"]]
    if secs:
        lines += [
            "",
            f"Median {sorted(secs)[len(secs) // 2]:.1f} s and "
            f"{sorted(tokens)[len(tokens) // 2] if tokens else 0} input tokens per form.",
        ]
    text = "\n".join(lines) + "\n"
    if args.md:
        Path(args.md).write_text(text, encoding="utf-8", newline="\n")
    print(text)
    return 0


def main() -> int:
    p = argparse.ArgumentParser()
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--split", choices=["train", "test"], required=True)
    r.add_argument("--model", default=DEFAULT_MODEL)
    r.add_argument("--out", required=True)
    r.add_argument("--resume", action="store_true")
    r.add_argument("--rpm", type=float, default=10)
    r.add_argument("--limit", type=int, default=0)
    r.add_argument("--label", default="", help="split name to record (default: --split)")
    s = sub.add_parser("report")
    s.add_argument("runs", nargs="+")
    s.add_argument("--md", default=str(ROOT / "reports" / "extraction.md"))
    args = p.parse_args()
    return run(args) if args.cmd == "run" else report(args)


if __name__ == "__main__":
    sys.exit(main())
