"""Fail before any database probe if processing composition is unavailable."""

import asyncio

from control_api.core.settings import Settings, settings
from control_api.main import app, health_ready
from fastapi import Response


def test_text_processing_feature_defaults_off():
    assert Settings.model_fields["knowledge_text_processing_enabled"].default is False
    assert Settings.model_fields["knowledge_pdf_text_processing_enabled"].default is False
    assert Settings.model_fields["knowledge_pdf_ocr_processing_enabled"].default is False


def test_ocr_missing_or_ambiguous_resources_fail_before_database(monkeypatch):
    monkeypatch.setattr(settings, "knowledge_pdf_ocr_processing_enabled", True)
    monkeypatch.setattr(app.state, "knowledge_pdf_ocr_processing_admission", None, raising=False)
    response = Response()
    assert asyncio.run(health_ready(response))["status"] == "not_ready"
    assert response.status_code == 503
    monkeypatch.setattr(settings, "knowledge_pdf_text_processing_enabled", True)
    response = Response()
    assert asyncio.run(health_ready(response))["status"] == "not_ready"
    assert response.status_code == 503


def test_pdf_missing_resources_fail_closed(monkeypatch):
    monkeypatch.setattr(settings, "knowledge_pdf_text_processing_enabled", True)
    monkeypatch.setattr(app.state, "knowledge_pdf_processing_admission", None, raising=False)
    response = Response()
    assert asyncio.run(health_ready(response))["status"] == "not_ready"
    assert response.status_code == 503


def test_missing_processing_resources_make_readiness_fail_closed(monkeypatch):
    monkeypatch.setattr(settings, "knowledge_text_processing_enabled", True)
    monkeypatch.setattr(app.state, "knowledge_processing_admission", None, raising=False)
    response = Response()
    value = asyncio.run(health_ready(response))
    assert response.status_code == 503
    assert value["status"] == "not_ready"
    assert value["components"][0]["name"] == "knowledge_processing"
    assert value["components"][0]["message"] == "Knowledge processing resources are not provisioned"


def test_untyped_processing_configuration_is_not_accepted(monkeypatch):
    monkeypatch.setattr(settings, "knowledge_text_processing_enabled", True)
    monkeypatch.setattr(
        app.state, "knowledge_processing_admission", {"enabled": True}, raising=False
    )
    response = Response()
    value = asyncio.run(health_ready(response))
    assert response.status_code == 503
    assert value["status"] == "not_ready"
    assert value["components"][0]["name"] == "knowledge_processing"
