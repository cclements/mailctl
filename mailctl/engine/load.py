"""Import every command module so COMMANDS is complete."""
from . import commands_reads, commands_intel
from .registry import COMMANDS

# Importing registers each module's commands.
_ = commands_reads, commands_intel


def loaded_commands() -> list[str]:
    return sorted(COMMANDS)
