"""Native deployment entry point. PYTHONPATH points at the release's server directory."""
from app.schema_preflight import main

if __name__ == "__main__":
    main()
