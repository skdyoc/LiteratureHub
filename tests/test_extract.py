"""Metadata extraction: filename convention + markdown heuristics."""
from __future__ import annotations

from conftest import AIP_MD, INLINE_MD

from lithub.extract import extract_paper, from_filename, from_markdown


def test_filename_year_title():
    c = from_filename("2023_Thermal_performance_of_catalyst")
    assert c.year == [(2023, 0.55)]
    assert c.title == [("Thermal performance of catalyst", 0.55)]


def test_aip_layout():
    c = from_markdown(AIP_MD)
    assert ("Electrochemical performance of a test catalyst at low temperature", 0.75) \
        in c.title
    authors = max(c.authors, key=lambda x: x[1])[0]
    assert authors[:2] == ["Alex Rivera", "Bailey Chen"]

    best = extract_paper("2023_Test_catalyst_low_temperature", AIP_MD)
    title, conf, src = best["title"]
    assert "Electrochemical performance of a test catalyst" in title
    assert conf == 0.75 and src == "markdown"
    doi, dconf, _ = best["doi"]
    assert doi == "10.1063/5.0000000" and dconf == 0.9
    abstract, _, _ = best["abstract"]
    assert "low-temperature" in abstract
    assert "exclusive license" not in abstract  # publication boilerplate cut
    year, _, _ = best["year"]
    assert year == 2023
    journal, _, _ = best["journal"]
    assert journal == "Physics of Fluids"


def test_inline_abstract_layout():
    best = extract_paper("2025_Experimental_study_heat_transfer_compact_exchanger",
                         INLINE_MD)
    title, _, _ = best["title"]
    assert "compact heat exchanger" in title
    authors, _, _ = best["authors"]
    assert "Alex Morgan" in authors
    assert "Robin van Okafor" in authors
    abstract, _, _ = best["abstract"]
    assert abstract.startswith("For the largest data centers")
    assert "Intro text" not in abstract


def test_no_markdown_falls_back_to_filename():
    best = extract_paper("2022_Supercritical_fluid_extraction", None)
    title, _, src = best["title"]
    assert title == "Supercritical fluid extraction" and src == "filename"
    year, _, ysrc = best["year"]
    assert year == 2022 and ysrc == "filename"


def test_md_only_no_boilerplate_title():
    md = ("# Articles You May Be Interested In\n\nSome teaser text\n\n"
          "# Real Paper Title About Flows\n\nAuthor Name, Second Author\n")
    c = from_markdown(md)
    titles = [t for t, _ in c.title]
    assert titles == ["Real Paper Title About Flows"]


def test_doi_trailing_punctuation():
    md = "see https://doi.org/10.1016/j.example.2023.01.001, for details"
    c = from_markdown(md)
    assert c.doi[0][0] == "10.1016/j.example.2023.01.001"


def test_author_line_skips_affiliation():
    md = "# Some Title\n\nFaculty of Mechanical Engineering, Example University\n\nAbstract. Some abstract text long enough to be found later.\n"
    c = from_markdown(md)
    assert c.authors == []  # affiliation line must not become authors


def test_tcsme_journal_h1_not_used_as_title():
    """P004 layout: first H1 is the journal name, real title is a later H1."""
    md = (
        "# Transactions of the Canadian Society forMechanical Engineering\n\n"
        "Performance analysis of supercritical fluid extraction in decaffeination\n\n"
        "<table><tr><td>Journal:</td><td>TCSME</td></tr></table>\n\n"
        "# Performance analysis of supercritical fluid extraction in decaffeination\n\n"
        "Jordan Lee\n\n# ABSTRACT\n\n"
        "Decaffeination units can be considered as mild devices and the solvent is the source "
        "of selectivity and capacity for extraction, with complex thermodynamic characteristics "
        "analysed here for supercritical fluids in the extraction column.\n"
    )
    best = extract_paper(
        "2022_Performance_analysis_of_supercritical_fluid_extraction_in_decaffeination",
        md)
    title, conf, src = best["title"]
    assert title == "Performance analysis of supercritical fluid extraction in decaffeination"
    assert conf == 0.75 and src == "markdown"
    authors, _, _ = best["authors"]
    assert authors == ["Jordan Lee"]
