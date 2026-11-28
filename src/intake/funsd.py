"""FUNSD: 199 real scanned forms with every label and filled-in value annotated and linked.

The extraction test mirrors how Intake reads a claim: the fields wanted are known, the
layout is not. For each form the model is given the form image and the labels found on it
(the annotated "question" entities), and must return the value filled in for each (the
linked "answer" entities), or nothing when the form leaves it blank. Blank fields are kept on
purpose: returning a value for one is a hallucination, the error that matters most when the
result can be routed without a person.

Scoring per field, on normalised text: letters and digits must match, case, spacing and
punctuation are ignored (FUNSD's annotations space punctuation unevenly, "9/ 3/ 92"):
* exact: the value is the same as the annotation;
* ANLS: average normalised Levenshtein similarity, the standard document-VQA score, with
  similarity below 0.5 counted as 0 (so a wrong value earns nothing for being long).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path


@dataclass
class Field:
    label: str
    value: str  # "" when the form leaves it blank


@dataclass
class Form:
    id: str
    image: Path
    fields: list[Field]


def _reading_order(entities: list[dict]) -> list[dict]:
    return sorted(entities, key=lambda e: (e["box"][1] // 10, e["box"][0]))


def load_form(annotation: Path, images: Path) -> Form:
    entities = json.loads(annotation.read_text(encoding="utf-8"))["form"]
    by_id = {e["id"]: e for e in entities}
    fields: list[Field] = []
    seen: dict[str, int] = {}
    for q in entities:
        label = " ".join(q["text"].split())
        if q["label"] != "question" or not label:
            continue
        answers = [
            by_id[b]
            for a, b in q["linking"]
            if a == q["id"] and b in by_id and by_id[b]["label"] == "answer"
        ]
        value = " ".join(" ".join(a["text"].split()) for a in _reading_order(answers)).strip()
        seen[label] = seen.get(label, 0) + 1
        fields.append(Field(label, value))
    # A label that appears twice on one form ("Date:") cannot be asked about unambiguously.
    fields = [f for f in fields if seen[f.label] == 1]
    return Form(annotation.stem, images / f"{annotation.stem}.png", fields)


def load_split(root: Path, split: str) -> list[Form]:
    base = root / ("training_data" if split == "train" else "testing_data")
    return [load_form(p, base / "images") for p in sorted((base / "annotations").glob("*.json"))]


def normalise(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", text.lower())


def levenshtein(a: str, b: str) -> int:
    if len(a) < len(b):
        a, b = b, a
    previous = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        current = [i]
        for j, cb in enumerate(b, 1):
            current.append(min(previous[j] + 1, current[j - 1] + 1, previous[j - 1] + (ca != cb)))
        previous = current
    return previous[-1]


def anls(predicted: str, truth: str, threshold: float = 0.5) -> float:
    p, t = normalise(predicted), normalise(truth)
    if not p and not t:
        return 1.0
    if not p or not t:
        return 0.0
    similarity = 1 - levenshtein(p, t) / max(len(p), len(t))
    return similarity if similarity >= threshold else 0.0


def exact(predicted: str, truth: str) -> bool:
    return normalise(predicted) == normalise(truth)


def echoes_label(label: str, value: str) -> bool:
    """The model sometimes returns the label itself (or part of it) as the value: "MPIO" for
    the field labelled "MPIO". Such a value is treated as blank."""
    v = normalise(value)
    return bool(v) and v in normalise(label)


def guarded(label: str, value: str) -> str:
    return "" if echoes_label(label, value) else value
