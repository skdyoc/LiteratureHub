"""Domain services shared by legacy /api routes, /api/v1 routes and the CLI.

Layering: ``lithub.main`` (HTTP handlers) and ``lithub.cli`` call these
services; services operate on the AppContext's Config/Database/AssetStore -
they never open their own sqlite3 connections.
"""
