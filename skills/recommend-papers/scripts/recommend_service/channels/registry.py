from __future__ import annotations

import importlib
from typing import Any

from .base import Channel
from .identifiers import ALIASES, ALL_IDS, CONFERENCE_IDS, canonical

DISPLAY_NAMES = {
    "neurips": "NeurIPS",
    "iclr": "ICLR",
    "icml": "ICML",
    "kdd": "KDD",
    "sigir": "SIGIR",
    "cikm": "CIKM",
    "aaai": "AAAI",
    "iccv": "ICCV",
    "www": "WWW",
    "cvpr": "CVPR",
    "acl": "ACL",
    "ijcai": "IJCAI",
    "eccv": "ECCV",
    "emnlp": "EMNLP",
}
DISPLAY_ALIASES = {
    "neurips": ["NIPS"],
    "kdd": ["SIGKDD"],
    "www": ["The Web Conference", "WebConf"],
}


def get_channel(channel_id: str):
    channel_id = canonical(channel_id)
    if channel_id not in ALL_IDS:
        raise KeyError(f"Unsupported channel: {channel_id}")
    module = importlib.import_module(f"{__package__}.{channel_id}")
    channel = getattr(module, "CHANNEL", None)
    if not isinstance(channel, Channel) or channel.id != channel_id:
        raise TypeError(f"Channel {channel_id} does not expose one complete Channel contract")
    return channel


def catalog_entries() -> list[dict[str, Any]]:
    entries = []
    for channel_id in CONFERENCE_IDS:
        channel = get_channel(channel_id)
        entries.append({
            "id": channel.id,
            "name": DISPLAY_NAMES[channel_id],
            "aliases": DISPLAY_ALIASES.get(channel_id, []),
            "official_source": channel.official_source,
            "metadata_schema": channel.metadata_schema,
            "metadata_workers": channel.metadata_workers,
            "pdf_workers": channel.pdf_workers,
            "required_metadata_fields": list(channel.required_metadata_fields),
            "require_complete_abstracts": True,
        })
    return entries


def channel_for_spec(spec: dict[str, Any]):
    kind = canonical(spec.get("type"))
    if kind in {"arxiv", "biorxiv", "europepmc", "openreview_submissions", "journal"}:
        return get_channel(kind)
    channel_id = canonical(spec.get("venue_id") or spec.get("venue") or spec.get("name"))
    return get_channel(channel_id)


def channel_for_paper(paper: dict[str, Any]):
    if paper.get("channel") in ("anthology", "cvf", "pmlr"):
        from .proceedings import CHANNELS
        return CHANNELS[paper["channel"]]
    metadata = paper.get("metadata") if isinstance(paper.get("metadata"), dict) else {}
    candidates = (paper.get("channel"), paper.get("venue_id"), paper.get("venue"),
                  paper.get("source"), metadata.get("venue_id"), metadata.get("venue"))
    for value in candidates:
        token = canonical(value)
        if token in ALL_IDS:
            return get_channel(token)
        for channel_id in CONFERENCE_IDS:
            if token.startswith(channel_id):
                return get_channel(channel_id)
    matches = []
    for channel_id in ALL_IDS:
        channel = get_channel(channel_id)
        if channel.owns_paper(paper):
            matches.append(channel)
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        raise KeyError(
            "Paper matches multiple acquisition channels: "
            + ", ".join(channel.id for channel in matches)
        )
    raise KeyError("Paper does not identify a supported acquisition channel")
