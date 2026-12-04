"""Application layer on top of the fleet: persistent state + workflows.

SQLite owns durable application state (accounts, registrations,
settings). Redis is reserved for distributed job coordination only.
"""
