import os

# Secrets must exist before the app's settings are loaded.
os.environ.setdefault("JWT_SECRET", "test-jwt-secret-0123456789abcdefghijklmnop")
os.environ.setdefault("MEMBER_JWT_SECRET", "test-member-secret-0123456789abcdefghijkl")
os.environ.setdefault("RUN_BACKGROUND_JOBS", "false")
