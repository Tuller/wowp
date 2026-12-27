"""Terminal output helpers: colors and uv-style status lines."""

import sys
from enum import Enum


class Color(Enum):
    CYAN = "\033[96m"
    GREEN = "\033[92m"
    RED = "\033[91m"
    YELLOW = "\033[93m"
    BOLD = "\033[1m"
    RESET = "\033[0m"


def colorize(text: str, *styles: Color) -> str:
    """Apply color/style to text using ANSI codes."""
    if not sys.stdout.isatty():  # Don't colorize if output is redirected
        return text

    codes = [style.value for style in styles]
    return f"{''.join(codes)}{text}{Color.RESET.value}" if codes else text


# Semantic color helpers
def error(text: str) -> str:
    return colorize(text, Color.RED)


def print_error(text: str) -> None:
    print(error(text), file=sys.stderr)


def print_warning(text: str) -> None:
    print(colorize(f"Warning: {text}", Color.YELLOW), file=sys.stderr)


def success(text: str) -> str:
    return colorize(text, Color.GREEN, Color.BOLD)


def status(verb: str, detail: str = "", **kwargs) -> None:
    print(f"{success(verb.rjust(12))} {detail}", **kwargs)


def checkmark() -> str:
    return colorize("✓", Color.GREEN)
