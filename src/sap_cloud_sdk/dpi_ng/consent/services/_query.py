"""Shared OData query helper used by all consent service clients."""

from __future__ import annotations

import re
from typing import Any

_DIRECTION_RE = re.compile(r"^(asc|desc)$", re.IGNORECASE)


def _odata_field_names(entity_cls: type) -> frozenset[str]:
    """Return the OData wire-names of all properties declared on *entity_cls*.

    These are the names that appear on the wire in ``$filter`` / ``$orderby``
    (e.g. ``"consentId"``, ``"templateName"``), not the Python attribute names.
    """
    from odata.property import PropertyBase

    names: set[str] = set()
    try:
        for attr in vars(entity_cls).values():
            if isinstance(attr, PropertyBase):
                names.add(attr.name)
    except TypeError:
        pass
    return frozenset(names)


def _validate_orderby(orderby: str, allowed: frozenset[str]) -> None:
    """Raise ValueError if *orderby* references an undeclared field or invalid direction.

    Args:
        orderby: Raw ``$orderby`` value, e.g. ``"consentId asc,grantedAt desc"``.
        allowed: Set of valid OData wire-names for the entity being queried.

    Raises:
        ValueError: If a field is not a declared entity property,
                    if a direction token is not ``asc`` or ``desc``,
                    or if a clause has unexpected extra tokens.
    """
    for raw_clause in orderby.split(","):
        clause = raw_clause.strip()
        if not clause:
            continue
        parts = clause.split()
        field = parts[0]
        if field not in allowed:
            raise ValueError(
                f"orderby field {field!r} is not a declared entity property; "
                f"allowed fields: {sorted(allowed)}"
            )
        if len(parts) == 2 and not _DIRECTION_RE.match(parts[1]):
            raise ValueError(
                f"orderby direction {parts[1]!r} is invalid; must be 'asc' or 'desc'"
            )
        if len(parts) > 2:
            raise ValueError(
                f"orderby clause {clause!r} contains unexpected extra tokens"
            )


def _apply_query(q: Any, params: dict[str, Any], entity_cls: type | None = None) -> Any:
    """Apply supported OData query options to a Query builder and return it.

    Supported keys: ``filter``, ``top``, ``skip``, ``orderby``.
    Unknown keys are silently ignored.

    Security notes:
        - ``top`` and ``skip`` are coerced via ``int()`` and are safe.
        - ``orderby``: when *entity_cls* is provided, each field name is validated
          against the entity's declared OData properties and direction tokens must
          be ``asc`` or ``desc``. Always pass *entity_cls* at every call site.
        - ``filter``: accepts a raw OData ``$filter`` expression string. This is a
          **developer-trusted** value — do **not** forward unsanitised end-user input
          here. For user-driven filtering, build expressions using the typed
          python-odata property API (``Entity.field == value``) and pass the result
          directly to ``q.filter()`` instead of going through this helper.

    Args:
        q: A python-odata ``Query`` instance to apply options to.
        params: Mapping of OData option names to their values.
        entity_cls: The python-odata entity class being queried. Required for
            ``orderby`` validation; validation is skipped when omitted.

    Returns:
        The Query instance with all supported options applied.
    """
    if "filter" in params:
        q = q.filter(params["filter"])
    if "top" in params:
        q = q.limit(int(params["top"]))
    if "skip" in params:
        q = q.offset(int(params["skip"]))
    if "orderby" in params:
        if entity_cls is not None:
            allowed = _odata_field_names(entity_cls)
            if allowed:  # skip when introspection yielded nothing (e.g. mocked entity)
                _validate_orderby(str(params["orderby"]), allowed)
        q = q.order_by(params["orderby"])
    return q
