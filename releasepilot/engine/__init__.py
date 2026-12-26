"""Contract-driven verification for targets described by configuration.

This package holds no application knowledge: no entity names, amounts, routes or
keywords. Everything target-specific comes from a validated target profile and its
scenario contracts. The bundled quote desk's original LangGraph workflow is a separate,
evaluation-frozen path and does not import this package.
"""
