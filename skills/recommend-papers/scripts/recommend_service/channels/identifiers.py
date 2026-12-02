from __future__ import annotations

import re
from typing import Any

CONFERENCE_IDS = (
    "neurips", "iclr", "icml", "kdd", "sigir", "cikm", "aaai",
    "iccv", "www", "cvpr", "acl", "ijcai", "eccv", "emnlp",
)
ALIASES = {
    "openreviewsubmissions": "openreview_submissions",
    "nips": "neurips",
    "sigkdd": "kdd",
    "thewebconference": "www",
    "thewebconf": "www",
    "webconference": "www",
    "webconf": "www",
}
ALL_IDS = (*CONFERENCE_IDS, "arxiv", "biorxiv", "europepmc", "openreview_submissions", "journal")


def canonical(value: Any) -> str:
    token = re.sub(r"[^a-z0-9]+", "", str(value or "").lower())
    return ALIASES.get(token, token)
