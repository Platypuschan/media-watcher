"""Run the shared application, never the separate legacy importer."""
from .runner import main

if __name__ == '__main__':
    raise SystemExit(main())
