"""``python -m darter run app:app`` — same CLI as the ``darter`` script."""

from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())
