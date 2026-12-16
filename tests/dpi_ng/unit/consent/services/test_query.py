"""Unit tests for _query.py — OData query helper with orderby validation."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from sap_cloud_sdk.dpi_ng.consent.services._query import (
    _apply_query,
    _odata_field_names,
    _validate_orderby,
)


# ---------------------------------------------------------------------------
# Helpers — real entity class for validation tests
# ---------------------------------------------------------------------------


def _real_consent_entity():
    """Return a real Consent entity class bound to a minimal OData service stub."""
    from sap_cloud_sdk.dpi_ng.consent.entities.consent import _make_entities
    from odata import ODataService

    svc = ODataService("http://localhost/test/", reflect_entities=False)
    (Consent,) = _make_entities(svc)
    return Consent


# ---------------------------------------------------------------------------
# _odata_field_names
# ---------------------------------------------------------------------------


class TestOdataFieldNames:
    def test_returns_declared_wire_names(self):
        Consent = _real_consent_entity()
        names = _odata_field_names(Consent)
        assert "consentId" in names
        assert "changedAt" in names
        assert "lifecycleStatusCode" in names

    def test_returns_frozenset(self):
        Consent = _real_consent_entity()
        assert isinstance(_odata_field_names(Consent), frozenset)

    def test_mock_entity_returns_empty(self):
        assert _odata_field_names(MagicMock()) == frozenset()


# ---------------------------------------------------------------------------
# _validate_orderby
# ---------------------------------------------------------------------------


class TestValidateOrderby:
    def setup_method(self):
        self.allowed = frozenset({"consentId", "changedAt", "grantedAt", "templateName"})

    def test_valid_field_no_direction(self):
        _validate_orderby("consentId", self.allowed)  # no error

    def test_valid_field_asc(self):
        _validate_orderby("changedAt asc", self.allowed)

    def test_valid_field_desc(self):
        _validate_orderby("grantedAt desc", self.allowed)

    def test_valid_multiple_clauses(self):
        _validate_orderby("changedAt desc,consentId asc", self.allowed)

    def test_case_insensitive_direction(self):
        _validate_orderby("consentId ASC", self.allowed)
        _validate_orderby("changedAt DESC", self.allowed)

    def test_undeclared_field_raises(self):
        with pytest.raises(ValueError, match="not a declared entity property"):
            _validate_orderby("unknownField asc", self.allowed)

    def test_injection_tautology_raises(self):
        with pytest.raises(ValueError, match="not a declared entity property"):
            _validate_orderby("id eq '1' or '1' eq '1'", self.allowed)

    def test_invalid_direction_raises(self):
        with pytest.raises(ValueError, match="must be 'asc' or 'desc'"):
            _validate_orderby("consentId SIDEWAYS", self.allowed)

    def test_extra_tokens_raises(self):
        with pytest.raises(ValueError, match="unexpected extra tokens"):
            _validate_orderby("consentId asc extra", self.allowed)

    def test_empty_string_no_error(self):
        _validate_orderby("", self.allowed)

    def test_comma_only_no_error(self):
        _validate_orderby(",", self.allowed)


# ---------------------------------------------------------------------------
# _apply_query — orderby validation integrated
# ---------------------------------------------------------------------------


class TestApplyQueryOrderby:
    def setup_method(self):
        self.q = MagicMock()
        self.q.filter.return_value = self.q
        self.q.order_by.return_value = self.q
        self.q.limit.return_value = self.q
        self.q.offset.return_value = self.q

    def test_valid_orderby_forwarded(self):
        Consent = _real_consent_entity()
        _apply_query(self.q, {"orderby": "changedAt desc"}, Consent)
        self.q.order_by.assert_called_once_with("changedAt desc")

    def test_invalid_orderby_raises_before_forwarding(self):
        Consent = _real_consent_entity()
        with pytest.raises(ValueError, match="not a declared entity property"):
            _apply_query(self.q, {"orderby": "DROP TABLE consents"}, Consent)
        self.q.order_by.assert_not_called()

    def test_no_entity_cls_skips_validation(self):
        _apply_query(self.q, {"orderby": "anyField desc"})
        self.q.order_by.assert_called_once_with("anyField desc")

    def test_mock_entity_cls_skips_validation(self):
        # MagicMock entity has no introspectable properties — validation skipped
        _apply_query(self.q, {"orderby": "changedAt desc"}, MagicMock())
        self.q.order_by.assert_called_once_with("changedAt desc")

    def test_top_skip_coerced(self):
        _apply_query(self.q, {"top": "10", "skip": "20"})
        self.q.limit.assert_called_once_with(10)
        self.q.offset.assert_called_once_with(20)

    def test_invalid_top_raises(self):
        with pytest.raises(ValueError):
            _apply_query(self.q, {"top": "not_a_number"})

    def test_filter_forwarded_raw(self):
        _apply_query(self.q, {"filter": "lifecycleStatusCode eq '1'"})
        self.q.filter.assert_called_once_with("lifecycleStatusCode eq '1'")
