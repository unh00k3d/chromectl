__version__ = "0.5.0"           # the only place; see RELEASING.md. Above the import: cli reads it

from .cli import main
__all__ = ["main"]
