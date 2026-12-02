"""Persistent workflow versioning and migration bench."""

from . import acceptance, condition, definitions, effects, machine, migration, monitors, runtime
from .journal import Journal

GROUPS = {
    'definitions': definitions.HANDLERS,
    'runtime': runtime.HANDLERS,
    'migration': migration.HANDLERS,
    'effects': effects.HANDLERS,
    'transit': monitors.HANDLERS | condition.HANDLERS | acceptance.HANDLERS,
    'acceptance': acceptance.HANDLERS,
}


def open_store(path):
    handlers = {op: handler for group in GROUPS.values() for op, handler in group.items()}
    return Journal(path, (definitions.SCHEMA, machine.SCHEMA, migration.SCHEMA, effects.SCHEMA,
                          monitors.SCHEMA, condition.SCHEMA, acceptance.SCHEMA), handlers)
