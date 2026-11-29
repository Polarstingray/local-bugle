"""Console entry point: ``local-bugle`` / ``python -m local_bugle``.

Foundation stub: parses arguments and loads/validates configuration. The daemon
node replaces the body of :func:`main` with ``PaperGeneratorDaemon(...).start()``.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence

from local_bugle import __version__
from local_bugle.config import ConfigError, load_settings


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="local-bugle", description=__doc__)
    parser.add_argument("--config", help="path to a JSON/TOML/YAML config file")
    parser.add_argument("--env-file", help="path to a KEY=VALUE secrets file")
    parser.add_argument(
        "--check-config", action="store_true", help="validate configuration and exit"
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        settings = load_settings(args.config, env_file=args.env_file)
    except ConfigError as exc:
        print(f"local-bugle: {exc}", file=sys.stderr)
        return 2
    if args.check_config:
        print(settings.model_dump_json(indent=2))
        return 0
    print("local-bugle: daemon not available in this build", file=sys.stderr)
    return 1


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
