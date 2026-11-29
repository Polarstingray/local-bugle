"""Interest Management: InterestStore and the InterestSource strategies.

Four read-only sources (Req. 8): :class:`PlexSource`, :class:`KavitaSource`,
:class:`RssSource` and :class:`StaticFileSource`, built from ``interest_sources``
rows by :func:`build_source` / :func:`build_sources`, and merged/expired by
:class:`InterestStore`.
"""

from local_bugle.interests.base import InterestSource, InterestSourceError
from local_bugle.interests.factory import (
    InterestSourceConfigError,
    build_source,
    build_sources,
    validate_source_config,
)
from local_bugle.interests.kavita import KavitaSource
from local_bugle.interests.plex import PlexSource
from local_bugle.interests.rss import RssSource
from local_bugle.interests.static_file import StaticFileSource
from local_bugle.interests.store import InterestStore, PollResult

__all__ = [
    "InterestSource",
    "InterestSourceConfigError",
    "InterestSourceError",
    "InterestStore",
    "KavitaSource",
    "PlexSource",
    "PollResult",
    "RssSource",
    "StaticFileSource",
    "build_source",
    "build_sources",
    "validate_source_config",
]
