"""``python -m qc`` entry point for the drill page."""

import os

from .app import create_app

if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8080"))
    create_app().run(host="0.0.0.0", port=port, threaded=True)
