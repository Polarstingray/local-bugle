"""Console entry point: ``local-bugle`` / ``python -m local_bugle``.

``local-bugle [--config FILE] [--data-dir DIR] [--env-file FILE]`` loads the
bootstrap configuration and runs the :class:`~local_bugle.daemon.PaperGeneratorDaemon`
in the foreground until SIGINT/SIGTERM. All scheduling is internal, and the REST
API on the configured host and port is the configuration surface.
``--check-config`` prints the merged configuration and exits.

Precedence for bootstrap values: CLI flags > environment (``LOCAL_BUGLE_*``) >
config file > defaults.
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
from collections.abc import Sequence

from local_bugle import __version__
from local_bugle.config import ConfigError, load_settings


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="local-bugle",
        description="The Local Bugle daemon: personalized newspaper generation.",
    )
    parser.add_argument("--config", help="path to a JSON/TOML/YAML config file")
    parser.add_argument("--data-dir", help="directory for the database, papers, archive and logs")
    parser.add_argument("--env-file", help="path to a KEY=VALUE secrets file")
    parser.add_argument(
        "--check-config", action="store_true", help="validate configuration and exit"
    )
    parser.add_argument(
        "--log-level", default=os.environ.get("LOCAL_BUGLE_LOG_LEVEL", "INFO"),
        help="Python logging level for console output (default: INFO)",
    )  # fmt: skip
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    environ = dict(os.environ)
    if args.data_dir:
        environ["LOCAL_BUGLE_DATA_DIR"] = args.data_dir
    try:
        settings = load_settings(args.config, env_file=args.env_file, environ=environ)
    except ConfigError as exc:
        print(f"local-bugle: {exc}", file=sys.stderr)
        return 2
    if args.check_config:
        print(settings.model_dump_json(indent=2))
        return 0

    logging.basicConfig(
        level=getattr(logging, str(args.log_level).upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    from local_bugle.daemon import build_daemon

    try:
        daemon = build_daemon(settings, environ=environ)
    except (ConfigError, OSError) as exc:
        print(f"local-bugle: cannot start: {exc}", file=sys.stderr)
        return 2
    try:
        daemon.start(serve_api=True, block=True)
    except KeyboardInterrupt:  # pragma: no cover - interactive
        pass
    finally:
        daemon.close()
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
