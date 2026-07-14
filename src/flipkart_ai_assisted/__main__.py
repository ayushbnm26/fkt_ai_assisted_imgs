"""Allow ``python -m flipkart_ai_assisted`` to invoke the operator CLI."""

from __future__ import annotations

from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())
