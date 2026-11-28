"""Offline durable workflow definition and migration bench."""

from . import bookings, definitions, desks, effects, machine, migration, runtime
from .journal import Journal

GROUPS = {
    'definitions': definitions.HANDLERS,
    'runtime': runtime.HANDLERS,
    'migration': migration.HANDLERS,
    'effects': effects.HANDLERS,
    'desks': desks.HANDLERS | bookings.HANDLERS,
}


def open_store(path):
    handlers = {op: handler for group in GROUPS.values() for op, handler in group.items()}
    return Journal(path, (definitions.SCHEMA, machine.SCHEMA, migration.SCHEMA, effects.SCHEMA,
                          desks.SCHEMA, bookings.SCHEMA), handlers)

