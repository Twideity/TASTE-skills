"""ACL event pages contain the volume index, front matter, papers and abstracts."""
import json
from pathlib import Path
import sys

import pytest
import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/recommend-papers/scripts"))
from recommend_service import cli, storage
from recommend_service.channels import anthology


def page(volumes, *, missing=""):
    index, sections = [], []
    for anchor, volume, label, ids in volumes:
        index.append(f'<li><a href="#{anchor}">{label}</a><span class="badge">{len(ids)} papers</span></li>')
        if anchor == missing:
            continue
        papers = []
        for paper_id, is_front in ids:
            abstract_id = 'abstract-' + paper_id.replace('.', '--')
            title = 'Front matter' if is_front else 'Learning with <span>RNA</span>'
            papers.append(f"""<div><div><a aria-label="Open PDF" href="/{paper_id}.pdf">pdf</a>
            <a class="text-bg-attachment" href="/attachments/{paper_id}.zip" title="Software"></a></div>
            <span><strong><a href="/{paper_id}/">{title}</a></strong>
            <a href="/people/author/">An Author</a></span></div>
            <div class="abstract-collapse" id="{abstract_id}">Observed sample evidence.</div>""")
        sections.append(f'<div id="{anchor}"><h4><a href="/volumes/{volume}/">{label}</a></h4>{"".join(papers)}</div>')
    total = sum(not is_front for *_, ids in volumes for _, is_front in ids)
    return f"""<section id="main"><h2 id="title">Event</h2><p>{len(volumes)} volumes · {total} papers</p>
    <h4 class="card-title">Volumes</h4><ul>{''.join(index)}</ul>{''.join(sections)}</section>"""


MODERN = [
    ("2025naacl-srw", "2025.naacl-srw", "Student Research", [("2025.naacl-srw.0", True), ("2025.naacl-srw.1", False)]),
    ("2025findings-naacl", "2025.findings-naacl", "Findings", [("2025.findings-naacl.1", False)]),
    ("2025aisd-main", "2025.aisd-main", "Independent Workshop", [("2025.aisd-main.1", False)]),
]
LEGACY = [("w19-52", "W19-52", "Workshop", [("W19-5200", True), ("W19-5201", False)])]


def serve(monkeypatch, tmp_path, content):
    def get(url, **kwargs):
        response = requests.Response()
        response.url, response.status_code, response._content = url, 200, content.encode()
        return response
    monkeypatch.setattr(anthology, "get", get)
    monkeypatch.setattr(storage, "METADATA_CACHE_ROOT", tmp_path)
    monkeypatch.setattr(storage, "WORK_ROOT", tmp_path.resolve())


@pytest.mark.parametrize("event,volumes", [("naacl-2025", MODERN), ("acl-2019", LEGACY)])
def test_cli_event_includes_each_volume_and_filters_saved_snapshot(monkeypatch, tmp_path, capsys, event, volumes):
    serve(monkeypatch, tmp_path, page(volumes))
    assert cli.main(["candidates", f"https://aclanthology.org/events/{event}", "--limit", "1"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["matched"] == len(volumes) and result["inventory_status"] == "complete"
    snapshot = json.loads(Path(result["metadata_path"]).read_text())
    assert set(snapshot["volumes"]) == {f"https://aclanthology.org/volumes/{volume}/" for _, volume, _, _ in volumes}
    assert [row["identifiers"]["acl_anthology_id"] for row in snapshot["papers"]] == [
        paper_id for *_, ids in volumes for paper_id, front in ids if not front]
    for row in snapshot["papers"]:
        assert row["title"] == "Learning with RNA" and row["authors"] == ["An Author"]
        assert row["metadata"]["attachments"][0]["kind"] == "Software"
    assert cli.main(["candidates", result["metadata_path"], "--match", "observed sample"]) == 0
    assert json.loads(capsys.readouterr().out)["matched"] == len(volumes)


def test_missing_workshop_keeps_successful_volumes_and_exposes_gap(monkeypatch, tmp_path):
    serve(monkeypatch, tmp_path, page(MODERN, missing="2025aisd-main"))
    result, _ = anthology.volume_inventory("https://aclanthology.org/events/naacl-2025/")
    assert result["status"] == "partial" and len(result["papers"]) == 2
    assert any("Independent Workshop" in gap for gap in result["record_gaps"])


def test_volume_entry_count_checked_even_when_only_front_matter_is_missing(monkeypatch, tmp_path):
    html = page(LEGACY).replace(">2 papers</span>", ">3 papers</span>")
    serve(monkeypatch, tmp_path, html)
    result, _ = anthology.volume_inventory("https://aclanthology.org/events/acl-2019/")
    assert len(result["papers"]) == 1 and result["status"] == "partial"
    assert any("W19-52" in gap for gap in result["record_gaps"])


def test_location_and_date_can_precede_official_statistics(monkeypatch, tmp_path):
    html = page(MODERN).replace("</h2>", "</h2><span>Suzhou, China</span><br><span>November 4-9, 2025</span><br>")
    serve(monkeypatch, tmp_path, html)
    result, _ = anthology.volume_inventory("https://aclanthology.org/events/emnlp-2025/")
    assert result["status"] == "complete" and len(result["papers"]) == 3


def test_no_event_statistics_retains_indexed_papers_as_partial(monkeypatch, tmp_path):
    html = page(MODERN).replace("<p>3 volumes · 3 papers</p>", "")
    serve(monkeypatch, tmp_path, html)
    result, _ = anthology.volume_inventory("https://aclanthology.org/events/emnlp-2025/")
    assert result["status"] == "partial" and len(result["volumes"]) == len(result["papers"]) == 3
    assert any("totals unavailable" in gap for gap in result["record_gaps"])
    serve(monkeypatch, tmp_path, "<section id='main'><h2 id='title'>Check access</h2></section>")
    with pytest.raises(ValueError, match="volume index"):
        anthology.volume_inventory("https://aclanthology.org/events/emnlp-2025/")
