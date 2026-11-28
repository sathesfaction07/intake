"""Rules vs Gemini on claim forms, typed and scanned, on Intake's own five fields.

    python scripts/evaluate_claims.py run --out runs/claims.jsonl --resume
    python scripts/evaluate_claims.py report runs/claims.jsonl

FUNSD measures reading real scans in general; this measures the claim schema itself. The
forms are generated (seeded), so the truth is known exactly: 24 forms in three layouts
(`Label: value` lines, a two-column table, and labels above their values), with varied label
wording, and some fields left blank. Each is scored as a typed PDF and as a "scan": the same
page rendered to an image, rotated slightly, blurred, noised and JPEG-compressed. The rule
extractor is the free baseline; Gemini is one call per document. The routing decision made
from extracted fields is compared with the decision made from the true fields.
"""

from __future__ import annotations

import argparse
import io
import json
import random
import sys
import textwrap
import time
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from intake.extract import RuleExtractor, TryLater, UnreadableDocument  # noqa: E402
from intake.funsd import exact  # noqa: E402
from intake.gemini import DEFAULT_MODEL, GeminiExtractor  # noqa: E402
from intake.model import FIELDS, Extraction  # noqa: E402
from intake.validate import decide  # noqa: E402

TODAY = date(2025, 6, 30)
LABELS = {
    "policy_number": ["Policy number", "Policy No.", "Policy #", "Policy reference"],
    "claimant_name": ["Claimant name", "Insured's name", "Name of claimant", "Policyholder"],
    "loss_date": ["Date of loss", "Incident date", "Date of incident", "When did it happen"],
    "amount": ["Estimated amount", "Amount claimed", "Estimated cost", "Repair estimate"],
    "description": ["Description", "What happened", "Details of the loss", "Circumstances"],
}
NAMES = ["Maria Garcia", "Wei Chen", "Aisha Bello", "Tom O'Neill", "Priya Nair", "Lars Berg"]
EVENTS = [
    "Rear-ended at a stop light on Oak St; rear bumper and trunk damaged.",
    "Burst pipe in the upstairs bathroom flooded the kitchen ceiling.",
    "Hail storm cracked the windscreen and dented the roof.",
    "Laptop stolen from a locked car parked outside the station.",
    "Kitchen fire damaged the cooker hood and two cabinets.",
    "Fallen tree branch broke the garden fence and shed roof.",
]
DATE_STYLES = ["%Y-%m-%d", "%m/%d/%Y", "%d %B %Y", "%B %d, %Y"]
LAYOUTS = ["lines", "table", "stacked"]


def make_forms(n: int = 24, seed: int = 5) -> list[dict]:
    rng = random.Random(seed)
    forms = []
    for i in range(n):
        d = date(2025, rng.randint(1, 6), rng.randint(1, 28))
        truth = {
            "policy_number": f"{rng.choice(['AU', 'HO', 'TR'])}{rng.randint(10**7, 10**8 - 1)}",
            "claimant_name": rng.choice(NAMES),
            "loss_date": d.strftime(rng.choice(DATE_STYLES)),
            "amount": f"${rng.randint(150, 9000):,}.{rng.randint(0, 99):02d}",
            "description": rng.choice(EVENTS),
        }
        if i % 4 == 3:  # every fourth form leaves a field blank
            truth[rng.choice(["amount", "description"])] = ""
        labels = {k: rng.choice(v) for k, v in LABELS.items()}
        forms.append(
            {"id": f"claim-{i:02d}", "layout": LAYOUTS[i % 3], "truth": truth, "labels": labels}
        )
    return forms


def typed_pdf(form: dict) -> bytes:
    from fpdf import FPDF

    pdf = FPDF()
    pdf.add_page()
    pdf.set_font("Helvetica", "B", 15)
    pdf.cell(0, 12, "Property and Motor Claim Form", new_x="LMARGIN", new_y="NEXT")
    pdf.set_font("Helvetica", size=11)
    for key in FIELDS:
        label, value = form["labels"][key], form["truth"][key]
        if form["layout"] == "lines":
            pdf.cell(0, 9, f"{label}: {value}", new_x="LMARGIN", new_y="NEXT")
        elif form["layout"] == "table":
            pdf.cell(60, 10, label, border=1)
            pdf.multi_cell(120, 10, value or " ", border=1, new_x="LMARGIN", new_y="NEXT")
        else:
            pdf.set_font("Helvetica", "B", 9)
            pdf.cell(0, 6, label.upper(), new_x="LMARGIN", new_y="NEXT")
            pdf.set_font("Helvetica", size=11)
            pdf.multi_cell(0, 8, value or "-", new_x="LMARGIN", new_y="NEXT")
            pdf.ln(2)
    return bytes(pdf.output())


def scan_png(form: dict, seed: int) -> bytes:
    """The page drawn as an image, then degraded the way a phone photo or fax is."""
    from PIL import Image, ImageDraw, ImageFilter, ImageFont

    rng = random.Random(seed)
    img = Image.new("L", (1240, 1754), 255)
    draw = ImageDraw.Draw(img)
    try:
        font = ImageFont.truetype("arial.ttf", 30)
        bold = ImageFont.truetype("arialbd.ttf", 36)
    except OSError:
        font = bold = ImageFont.load_default(size=30)
    y = 90
    draw.text((90, y), "Property and Motor Claim Form", font=bold, fill=0)
    y += 90
    for key in FIELDS:
        label, value = form["labels"][key], form["truth"][key]
        if form["layout"] == "lines":
            draw.text((90, y), f"{label}: {value}", font=font, fill=0)
            y += 60
        elif form["layout"] == "table":
            rows = textwrap.wrap(value, 38) or [""]
            height = 30 + 40 * len(rows)
            draw.rectangle((90, y, 1150, y + height), outline=0, width=2)
            draw.line((480, y, 480, y + height), fill=0, width=2)
            draw.text((105, y + 18), label, font=font, fill=0)
            for r, row in enumerate(rows):
                draw.text((495, y + 18 + 40 * r), row, font=font, fill=0)
            y += height
        else:
            draw.text((90, y), label.upper(), font=font, fill=60)
            draw.text((90, y + 40), value or "-", font=font, fill=0)
            y += 110
    img = img.rotate(rng.uniform(-2.5, 2.5), fillcolor=255, expand=False)
    img = img.filter(ImageFilter.GaussianBlur(rng.uniform(0.6, 1.2)))
    noise = Image.effect_noise(img.size, rng.uniform(18, 30))
    img = Image.blend(img, noise, 0.12)
    out = io.BytesIO()
    img.convert("RGB").save(out, "JPEG", quality=rng.randint(45, 65))
    return out.getvalue()


def _score(ex: Extraction | None, truth: dict) -> dict:
    fields = ex.fields if ex else {}
    route = decide(ex, TODAY).route if ex else "review"
    return {
        "fields": {k: fields.get(k, "") for k in FIELDS},
        "right": {k: exact(fields.get(k, ""), truth[k]) for k in FIELDS},
        "route": route,
    }


def run(args) -> int:
    out = Path(args.out)
    done = set()
    if args.resume and out.exists():
        done = {json.loads(x)["key"] for x in out.read_text("utf-8").splitlines() if x}
    gemini = GeminiExtractor(model=args.model)
    rules = RuleExtractor()
    for n, form in enumerate(make_forms()):
        truth = form["truth"]
        true_route = decide(
            Extraction(
                fields={k: v for k, v in truth.items() if v},
                method="truth",
                confidence={k: 1.0 for k in truth},
            ),
            TODAY,
        ).route
        for medium, data, mime in (
            ("typed", typed_pdf(form), "application/pdf"),
            ("scan", scan_png(form, n), "image/jpeg"),
        ):
            for name, extractor in (("rules", rules), (args.model, gemini)):
                key = f"{form['id']}:{medium}:{name}"
                if key in done:
                    continue
                started = time.perf_counter()
                ex, error = None, ""
                for attempt in range(6):
                    try:
                        ex = extractor.extract(data, mime)
                        break
                    except UnreadableDocument as e:
                        error = str(e)
                        break
                    except TryLater as e:
                        if "per day" in str(e).lower() or attempt == 5:
                            print(f"stopped: {e} (run again to resume)")
                            return 3
                        time.sleep(max(30, e.retry_after_s))
                record = {
                    "key": key,
                    "form": form["id"],
                    "layout": form["layout"],
                    "medium": medium,
                    "extractor": name,
                    "error": error,
                    "truth": truth,
                    "true_route": true_route,
                    "seconds": round(time.perf_counter() - started, 2),
                    **_score(ex, truth),
                }
                with out.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(record) + "\n")
                print(
                    f"{key}: {sum(record['right'].values())}/5 right, route {record['route']}"
                    f" (true {true_route})"
                )
                if name != "rules" and args.rpm:
                    time.sleep(max(0.0, 60 / args.rpm - (time.perf_counter() - started)))
    return 0


def report(args) -> int:
    rs = [json.loads(x) for x in Path(args.runs).read_text("utf-8").splitlines() if x]
    lines = [
        "# Rules vs Gemini on claim forms, typed and scanned",
        "",
        "24 generated claim forms (three layouts, varied label wording, a blank field on every "
        "fourth), each as a typed PDF and as a degraded scan. Truth is known exactly. "
        "Regenerate with `python scripts/evaluate_claims.py report runs/claims.jsonl`.",
        "",
        "| Document | Extractor | Fields exactly right | Blank fields given a value "
        "| Same route as the truth | Unreadable |",
        "|:--|:--|--:|--:|--:|--:|",
    ]
    for medium in ("typed", "scan"):
        for name in dict.fromkeys(r["extractor"] for r in rs):
            sel = [r for r in rs if r["medium"] == medium and r["extractor"] == name]
            if not sel:
                continue
            filled = [(r, k) for r in sel for k in FIELDS if r["truth"][k]]
            blank = [(r, k) for r in sel for k in FIELDS if not r["truth"][k]]
            right = sum(r["right"][k] for r, k in filled)
            invented = sum(bool(r["fields"][k]) for r, k in blank)
            route = sum(r["route"] == r["true_route"] for r in sel)
            lines.append(
                f"| {medium} | {name} | {right}/{len(filled)} ({right / len(filled):.0%}) | "
                f"{invented}/{len(blank)} | {route}/{len(sel)} | "
                f"{sum(bool(r['error']) for r in sel)} |"
            )
    lines += [
        "",
        "By layout (fields exactly right):",
        "",
        "| Layout | "
        + " | ".join(
            f"{m} {n}" for m in ("typed", "scan") for n in dict.fromkeys(r["extractor"] for r in rs)
        )
        + " |",
        "|:--|" + "--:|" * (2 * len(dict.fromkeys(r["extractor"] for r in rs))),
    ]
    for layout in LAYOUTS:
        cells = []
        for medium in ("typed", "scan"):
            for name in dict.fromkeys(r["extractor"] for r in rs):
                sel = [
                    r
                    for r in rs
                    if r["layout"] == layout and r["medium"] == medium and r["extractor"] == name
                ]
                filled = [(r, k) for r in sel for k in FIELDS if r["truth"][k]]
                right = sum(r["right"][k] for r, k in filled)
                cells.append(f"{right}/{len(filled)}" if filled else "n/a")
        lines.append(f"| {layout} | " + " | ".join(cells) + " |")
    text = "\n".join(lines) + "\n"
    Path(args.md).write_text(text, encoding="utf-8", newline="\n")
    print(text)
    return 0


def main() -> int:
    p = argparse.ArgumentParser()
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--model", default=DEFAULT_MODEL)
    r.add_argument("--out", default="runs/claims.jsonl")
    r.add_argument("--resume", action="store_true")
    r.add_argument("--rpm", type=float, default=10)
    s = sub.add_parser("report")
    s.add_argument("runs")
    s.add_argument("--md", default=str(ROOT / "reports" / "claims.md"))
    a = p.parse_args()
    return run(a) if a.cmd == "run" else report(a)


if __name__ == "__main__":
    sys.exit(main())
