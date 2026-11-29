"""Statements a library connection runs, recorded as it runs them."""

from kalinka_plugin_localfiles.db_connection import SharedSqlite


async def trace_statements(connection, statements: list) -> None:
    """Append every statement ``connection`` runs from now on to
    ``statements``, whichever kind of connection it is."""
    if isinstance(connection, SharedSqlite):
        connection._conn.set_trace_callback(statements.append)
    else:
        await connection.set_trace_callback(statements.append)
