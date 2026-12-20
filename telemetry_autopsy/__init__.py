"""Telemetry Autopsy: hostile telemetry ingest that refuses to guess."""

from .engine import VERSION, Audit, Options, process

__all__ = ["VERSION", "Audit", "Options", "process"]
__version__ = VERSION
