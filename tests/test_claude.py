"""The Claude extractor and the two-tier escalation, with a fake client."""

import pytest
from conftest import fake_client, make_invoice, response, sample

from invoice_pipeline.extract_claude import ClaudeExtractor
from invoice_pipeline.loader import load
from invoice_pipeline.pipeline import process
from invoice_pipeline.schema import Invoice
from invoice_pipeline.tiered import TieredExtractor, same_numbers

HAIKU, OPUS = "claude-haiku-5-5", "claude-opus-5-5"


def tiered(script):
    client, msgs = fake_client(script)
    ex = TieredExtractor(ClaudeExtractor(client, HAIKU, effort="low"), ClaudeExtractor(client, OPUS, effort="high"))
    return ex, msgs


def test_request_shape_for_pdf_and_image():
    client, msgs = fake_client({OPUS: [response(OPUS, make_invoice())] * 2})
    ex = ClaudeExtractor(client, OPUS)
    res = ex.extract(load(sample("inv_*.pdf")))
    call = msgs.calls[0]
    assert call["model"] == OPUS
    assert call["output_format"] is Invoice
    assert call["thinking"] == {"type": "adaptive"}
    assert call["output_config"] == {"effort": "high"}
    assert call["messages"][0]["content"][0]["type"] == "document"
    assert res.cost_usd == pytest.approx((2000 * 4 + 500 * 20) / 1e6)

    ex.extract(load(sample("inv_*.png")))
    block = msgs.calls[1]["messages"][0]["content"][0]
    assert block["type"] == "image" and block["source"]["media_type"] == "image/png"


def test_fallback_only_requested_where_supported():
    """Haiku 5.5 returns 400 for `fallbacks`; Opus gets server-side fallback."""
    client, msgs = fake_client({HAIKU: [response(HAIKU, make_invoice())], OPUS: [response(OPUS, make_invoice())]})
    doc = load(sample("inv_*.pdf"))
    ClaudeExtractor(client, HAIKU).extract(doc)
    ClaudeExtractor(client, OPUS).extract(doc)
    assert "fallbacks" not in msgs.calls[0] and "betas" not in msgs.calls[0]
    assert msgs.calls[1]["fallbacks"] == "default"
    assert msgs.calls[1]["betas"] == ["server-side-fallback-2026-07-01"]


def test_jpeg_photo_is_sent_as_image():
    client, msgs = fake_client({OPUS: [response(OPUS, make_invoice())]})
    ClaudeExtractor(client, OPUS).extract(load(sample("inv_*_photo_jpg.jpg")))
    assert msgs.calls[0]["messages"][0]["content"][0]["source"]["media_type"] == "image/jpeg"


def test_refusal_is_reported_not_parsed():
    client, _ = fake_client({OPUS: [response(OPUS, stop_reason="refusal")]})
    r = process(sample("inv_*.pdf"), ClaudeExtractor(client, OPUS))
    assert r.status == "failed" and "ExtractionRefused" in r.issues[0]
    assert r.cost_usd > 0  # a refused call is still billed and still counted


def test_truncated_output_fails():
    client, _ = fake_client({OPUS: [response(OPUS, stop_reason="max_tokens")]})
    assert process(sample("inv_*.pdf"), ClaudeExtractor(client, OPUS)).status == "failed"


# --- two tiers ----------------------------------------------------------------

def test_valid_cheap_answer_is_not_escalated():
    ex, msgs = tiered({HAIKU: [response(HAIKU, make_invoice())]})
    r = process(sample("inv_*.pdf"), ex)
    assert r.status == "auto_approved" and not r.escalated
    assert [c["model"] for c in msgs.calls] == [HAIKU]
    assert r.cost_usd == pytest.approx((2000 * 0.10 + 500 * 0.50) / 1e6)


def test_invalid_cheap_answer_escalates_and_both_calls_are_paid_for():
    misread = make_invoice(line_items=make_invoice().line_items[:1])  # Haiku missed a line
    ex, msgs = tiered({HAIKU: [response(HAIKU, misread)], OPUS: [response(OPUS, make_invoice())]})
    r = process(sample("inv_*.pdf"), ex)
    assert [c["model"] for c in msgs.calls] == [HAIKU, OPUS]
    assert r.status == "auto_approved" and r.escalated
    assert r.attempts[0]["outcome"] == "invalid" and "line items add up" in r.attempts[0]["detail"]
    assert r.cost_usd == pytest.approx((2000 * 0.10 + 500 * 0.50 + 2000 * 4 + 500 * 20) / 1e6)
    assert "Escalated to claude-opus-5-5" in r.notes[0]


def test_cheap_tier_error_escalates():
    ex, _ = tiered({HAIKU: [ConnectionError("timeout")], OPUS: [response(OPUS, make_invoice())]})
    r = process(sample("inv_*.pdf"), ex)
    assert r.status == "auto_approved" and r.attempts[0]["outcome"] == "error"


def test_cheap_tier_refusal_escalates():
    ex, _ = tiered({HAIKU: [response(HAIKU, stop_reason="refusal")], OPUS: [response(OPUS, make_invoice())]})
    assert process(sample("inv_*.pdf"), ex).status == "auto_approved"


def test_both_models_agree_on_a_vendor_error():
    wrong_total = make_invoice(total=7844)  # printed wrong on the invoice
    ex, _ = tiered({HAIKU: [response(HAIKU, wrong_total)], OPUS: [response(OPUS, wrong_total)]})
    r = process(sample("inv_*.pdf"), ex)
    assert r.status == "needs_review"
    assert any("probably on the invoice itself" in n for n in r.notes)


def test_both_tiers_fail_keeps_cost_of_both():
    ex, _ = tiered({HAIKU: [response(HAIKU, stop_reason="max_tokens")], OPUS: [response(OPUS, stop_reason="refusal")]})
    r = process(sample("inv_*.pdf"), ex)
    assert r.status == "failed" and len(r.attempts) == 2 and r.cost_usd > 0


def test_same_numbers():
    assert same_numbers(make_invoice(), make_invoice(vendor_name="other spelling"))
    assert not same_numbers(make_invoice(), make_invoice(total=1))
