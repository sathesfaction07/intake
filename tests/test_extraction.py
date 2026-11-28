"""The Gemini extractor and the FUNSD scoring, with a fake model: no key, no network."""

import json
import re
from pathlib import Path
from types import SimpleNamespace

import pytest
from google.genai import errors

from docs import CORRUPT, PNG, claim_pdf
from intake import funsd
from intake.extract import RuleExtractor, TryLater, UnreadableDocument
from intake.gemini import DEFAULT_MODEL, GeminiExtractor, read_form
from intake.main import extractor_from_env
from intake.validate import decide

ROOT = Path(__file__).resolve().parents[1]


class FakeModels:
    def __init__(self, reply=None, error=None):
        self.reply, self.error, self.calls = reply, error, []

    def generate_content(self, model, contents, config):
        self.calls.append((model, contents, config))
        if self.error:
            raise self.error
        text = self.reply if isinstance(self.reply, str) else json.dumps(self.reply)
        usage = SimpleNamespace(prompt_token_count=1200, candidates_token_count=80)
        return SimpleNamespace(text=text, usage_metadata=usage)


def _client(reply=None, error=None):
    return SimpleNamespace(models=FakeModels(reply, error))


CLAIM = {
    "policy_number": {"value": "AU10007919", "confidence": 0.97},
    "claimant_name": {"value": "Maria Garcia", "confidence": 0.99},
    "loss_date": {"value": "2025-05-03", "confidence": 1.4},  # out of range: clamped
    "amount": {"value": "$1,840.00", "confidence": 0.9},
    "description": {"value": "  ", "confidence": 0.8},  # blank: not a field
}


def test_gemini_reads_the_claim_fields_and_drops_blanks():
    client = _client(CLAIM)
    ex = GeminiExtractor(client, model="m").extract(claim_pdf(), "application/pdf")
    assert ex.fields["policy_number"] == "AU10007919"
    assert "description" not in ex.fields and "description" not in ex.confidence
    assert ex.confidence["loss_date"] == 1.0
    assert ex.method == "m" and ex.usage == {"input_tokens": 1200, "output_tokens": 80}
    ((_, contents, config),) = client.models.calls
    assert contents[0].inline_data.mime_type == "application/pdf"
    assert config.temperature == 0 and config.response_mime_type == "application/json"
    assert set(config.response_json_schema["required"]) == set(CLAIM)


def test_a_scan_goes_to_the_model_that_the_rules_cannot_read():
    with pytest.raises(UnreadableDocument):
        RuleExtractor().extract(PNG, "image/png")
    client = _client(CLAIM)
    GeminiExtractor(client).extract(PNG, "")  # type sniffed from the bytes
    assert client.models.calls[0][1][0].inline_data.mime_type == "image/png"


def _api_error(cls, code, message):
    return cls(code, {"error": {"code": code, "message": message, "status": "X"}})


def test_quota_and_outages_mean_try_later_and_bad_input_means_reject():
    quota = _api_error(errors.ClientError, 429, "Quota exceeded. Please retry in 12.5s.")
    with pytest.raises(TryLater) as e:
        GeminiExtractor(_client(error=quota)).extract(claim_pdf(), "application/pdf")
    assert e.value.retry_after_s == 13
    down = _api_error(errors.ServerError, 503, "overloaded")
    with pytest.raises(TryLater):
        GeminiExtractor(_client(error=down)).extract(claim_pdf(), "application/pdf")
    bad = _api_error(errors.ClientError, 400, "Unable to process input image")
    with pytest.raises(UnreadableDocument):
        GeminiExtractor(_client(error=bad)).extract(CORRUPT, "application/pdf")

    class ConnectError(Exception):  # the HTTP client's, by name: DNS or connection failure
        pass

    with pytest.raises(TryLater, match="cannot reach"):
        GeminiExtractor(_client(error=ConnectError("getaddrinfo failed"))).extract(
            claim_pdf(), "application/pdf"
        )
    with pytest.raises(KeyError):  # a bug is not an outage
        GeminiExtractor(_client(error=KeyError("x"))).extract(claim_pdf(), "application/pdf")
    with pytest.raises(TryLater, match="malformed"):
        GeminiExtractor(_client("not json")).extract(claim_pdf(), "application/pdf")
    with pytest.raises(UnreadableDocument):
        GeminiExtractor(_client(CLAIM)).extract(b"hello", "application/msword")


def test_a_blank_field_does_not_take_the_next_lines_value():
    fields = {"Policy number": "AU10007919", "Estimated amount": "", "Description": "Hail."}
    ex = RuleExtractor().extract(claim_pdf(fields), "application/pdf")
    assert "amount" not in ex.fields and ex.fields["description"] == "Hail."


def test_extracted_fields_go_through_the_same_routing_rules():
    ex = GeminiExtractor(_client(CLAIM)).extract(claim_pdf(), "application/pdf")
    d = decide(ex, today=__import__("datetime").date(2025, 6, 1))
    assert d.route == "review" and "missing description" in d.reasons


def test_read_form_returns_values_in_label_order():
    client = _client(
        {"f0": {"value": "9/3/92", "confidence": 1}, "f1": {"value": "", "confidence": 0.6}}
    )
    values, _ = read_form(client, "m", PNG, ["Date:", "Fax:"])
    assert values == [("9/3/92", 1.0), ("", 0.6)]
    prompt = client.models.calls[0][1][1]
    assert "f0: Date:" in prompt and "f1: Fax:" in prompt


def test_extractor_is_chosen_from_the_environment(monkeypatch):
    monkeypatch.delenv("INTAKE_EXTRACTOR", raising=False)
    assert isinstance(extractor_from_env(), RuleExtractor)
    monkeypatch.setenv("INTAKE_EXTRACTOR", "magic")
    with pytest.raises(ValueError):
        extractor_from_env()


def test_terraform_deploys_the_model_the_report_measured():
    tf = (ROOT / "infra" / "variables.tf").read_text(encoding="utf-8")
    m = re.search(r'variable "extraction_model" \{.*?default\s*=\s*"([^"]+)"', tf, re.S)
    assert m and m.group(1) == DEFAULT_MODEL


def _entity(i, label, text, box, links=()):
    return {"id": i, "label": label, "text": text, "box": box, "linking": [list(x) for x in links]}


def test_funsd_pairs_labels_with_values_and_keeps_blanks(tmp_path):
    form = {
        "form": [
            _entity(0, "question", "Date:", [10, 10, 50, 20], [(0, 1)]),
            _entity(1, "answer", "9/ 3/ 92", [60, 10, 120, 20], [(0, 1)]),
            _entity(2, "question", "Name:", [10, 40, 50, 50], [(2, 4), (2, 3)]),
            _entity(3, "answer", "Harper", [60, 60, 120, 70], [(2, 3)]),
            _entity(4, "answer", "M. Hamann", [60, 40, 120, 50], [(2, 4)]),
            _entity(5, "question", "Fax:", [10, 80, 50, 90]),
            _entity(6, "question", "Note:", [10, 100, 50, 110]),
            _entity(7, "question", "Note:", [10, 120, 50, 130]),  # ambiguous: both dropped
            _entity(8, "header", "MEMO", [0, 0, 100, 5]),
        ]
    }
    path = tmp_path / "f1.json"
    path.write_text(json.dumps(form), encoding="utf-8")
    loaded = funsd.load_form(path, tmp_path)
    assert [(f.label, f.value) for f in loaded.fields] == [
        ("Date:", "9/ 3/ 92"),
        ("Name:", "M. Hamann Harper"),  # in reading order
        ("Fax:", ""),
    ]


def test_scoring_ignores_spacing_and_punctuation_but_not_characters():
    assert funsd.exact("9/3/92", "9/ 3/ 92")
    assert funsd.exact("B.A.T. Cyprus", "B. A. T. CYPRUS")
    assert not funsd.exact("9/3/93", "9/ 3/ 92")
    assert funsd.anls("", "") == 1.0 and funsd.anls("x", "") == 0.0
    assert funsd.anls("Imitation Cork", "Imitation Cork") == 1.0
    assert 0.5 <= funsd.anls("Imitaton Cork", "Imitation Cork") < 1.0
    assert funsd.anls("completely different", "Ecusta") == 0.0
    assert funsd.levenshtein("kitten", "sitting") == 3


def test_a_value_that_repeats_its_label_counts_as_blank():
    assert funsd.echoes_label("CONFIDENTIAL", "Confidential")
    assert funsd.echoes_label("SPECIFICATION CHANGE NUMBER 84- 79", "84-79")
    assert not funsd.echoes_label("Approved By:", "N. W. Kremer")
    assert funsd.guarded("MPIO", "MPIO") == "" and funsd.guarded("Date:", "9/3/92") == "9/3/92"


def test_a_scan_is_never_routed_automatically_even_when_every_field_passes():
    good = {
        k: {"value": v, "confidence": 1.0}
        for k, v in {
            "policy_number": "AU10007919",
            "claimant_name": "Maria Garcia",
            "loss_date": "2025-05-03",
            "amount": "$1,840.00",
            "description": "Rear-ended.",
        }.items()
    }
    today = __import__("datetime").date(2025, 6, 1)
    typed = GeminiExtractor(_client(good)).extract(claim_pdf(), "application/pdf")
    scan = GeminiExtractor(_client(good)).extract(PNG, "image/png")
    assert decide(typed, today).route == "auto"
    d = decide(scan, today)
    assert d.route == "review" and any("scanned image" in r for r in d.reasons)
