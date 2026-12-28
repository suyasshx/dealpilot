"""DealPilot to try out, for people without an account (ADR-013).

It is a program of its own and not a setting, so no wrong setting can open a real installation
to guests.

    python -m dealpilot.demo.build                         once: a database with the sample calls
    uvicorn dealpilot.demo.app:create_demo_app --factory   every guest gets a copy of it
"""
