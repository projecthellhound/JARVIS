# core/help_text.py
"""CLI help text for jarvis.py, kept free of GUI imports so --help stays fast."""


def print_jarvis_help() -> None:
    """Print general CLI help text for jarvis.py without importing GUI libraries."""
    help_text = """usage: python3 jarvis.py [-h] [--hud | --mini] [doctor]

J.A.R.V.I.S. : Personal Assistant & Situational Awareness System

Commands:
  doctor                Run diagnostic health checks on tools and keys
  help, -h, --help      Display this command reference and exit

Desktop Options:
  (no arguments)        Launch the full desktop interface
  --hud, --mini         Launch desktop HUD overlay mode
"""
    print(help_text)
