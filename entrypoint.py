"""Container entrypoint. $PORT set (sandbox) -> HTTP front door. Otherwise -> relay (your laptop)."""
import os

if os.getenv("PORT"):
    os.environ.setdefault("MODE", "factory")
    import server
    server.main()
else:
    import harness
    harness.main()
