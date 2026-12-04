"""ASGI entry point. Configuration comes from the environment so the shim needs
no filesystem access at all."""
import os

from .api import create_app

app = create_app(os.environ["DATABASE_URL"])
