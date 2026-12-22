"""The free public connectors that ride the waterfall (Phase 2 steps 2.1–2.6).

One module per source, each an independent
:class:`~mip_contracts.connectors.EnrichmentConnector` that passes
``mip_contracts.testing.conformance.connector_conformance`` and declares its own field→slot
mapping table in its module docstring. Nothing is imported here: the composition root
instantiates connectors from ``runtime.connectors`` in config, so a connector that is not
configured is never constructed and an import side effect can never register one.

:mod:`.transport` carries the shared HTTP seam — a one-method ``JsonTransport``, a
``Cassette`` that replays recorded interactions, and a live transport that is never built
unless an operator names an endpoint. A connector is free to declare its own seam instead;
what none of them may do is reach the network in CI.
"""

from __future__ import annotations

__all__: list[str] = []
