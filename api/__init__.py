"""HTTP API routers.

Each module owns one domain of endpoints. Routers are wired in main.py
after the runtime is defined; handlers resolve runtime names through
the `main` module at call time (import main), which keeps tests that
monkeypatch main.* working.
Import these modules only through main.py — importing them directly
before main finishes initializing would see a half-built main.
"""
