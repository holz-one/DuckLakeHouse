"""Flask web server, REST API and web console. Requires the ``server`` extra.

The WSGI application is ``ducklakehouse.server.app:app``; importing it reads the
configuration and connects to PostgreSQL, so import it only in the server process.
"""
