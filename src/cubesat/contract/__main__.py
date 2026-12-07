"""Entry point: ``python -m cubesat.contract > contract.json``.

Writes the wire contract the dashboard is tested against. CI attaches the
output to every release; see ``common/contract.py`` for what it is and why.
"""

from __future__ import annotations

import sys

from cubesat.contract.build import dumps


def main() -> None:
    sys.stdout.write(dumps())


if __name__ == "__main__":
    main()
