"""Accessibility, vocabulary and progressive-enhancement contracts for admin templates."""

import re
from pathlib import Path

from bs4 import BeautifulSoup, Tag

TEMPLATES = Path("src/admin/templates")
ADMIN_SOURCES = (Path("src/admin/app.py"), Path("src/admin/maintenance.py"))
NON_CONTENT_INPUT_TYPES = {"button", "hidden", "image", "reset", "submit"}

#: ``url_for`` targets are endpoint names resolved by string at render time.
#: Templates quote them with `'`, Python `redirect(url_for(...))` calls with `"`.
_URL_FOR_TARGET = re.compile(r"""url_for\(\s*['"]([a-z_][a-z0-9_]*)['"]""")

# Jinja expressions and statements carry identifiers (scrap_id, url_for('scraps'))
# that are deliberately not renamed, so they are removed before reading prose.
_JINJA = re.compile(r"\{\{.*?\}\}|\{%.*?%\}|\{#.*?#\}", re.DOTALL)
_SCRAP_WORD = re.compile(r"\bscrap(s|ped|ping)?\b", re.IGNORECASE)


def _strip_jinja(text: str) -> str:
    return _JINJA.sub(" ", text)


def _soup(template_name: str) -> BeautifulSoup:
    return BeautifulSoup((TEMPLATES / template_name).read_text(), "html.parser")


def test_every_visible_form_control_has_an_accessible_name() -> None:
    missing: list[str] = []

    for template in sorted(TEMPLATES.glob("*.html")):
        soup = BeautifulSoup(template.read_text(), "html.parser")
        labelled_ids = {
            label["for"]
            for label in soup.find_all("label", attrs={"for": True})
            if isinstance(label, Tag)
        }
        for control in soup.find_all(["input", "select", "textarea"]):
            assert isinstance(control, Tag)
            input_type = str(control.get("type", "text")).lower()
            if control.name == "input" and input_type in NON_CONTENT_INPUT_TYPES:
                continue
            if (
                control.find_parent("label") is not None
                or control.has_attr("aria-label")
                or control.has_attr("aria-labelledby")
                or control.get("id") in labelled_ids
            ):
                continue
            identity = control.get("name") or control.get("id") or "unnamed"
            missing.append(f"{template.name}:{control.name}[{identity}]")

    assert missing == []


def test_primary_navigation_exposes_every_top_level_workflow() -> None:
    labels = {link.get_text(" ", strip=True) for link in _soup("base.html").select("nav a.navlink")}

    assert labels == {
        "Dashboard",
        "Captures",
        "Extractors",
        "Schedules",
        "Crawls",
        "Collections",
        "Search",
        "Maintenance",
        "New capture",
    }


def test_copy_controls_have_non_javascript_download_fallbacks() -> None:
    soup = _soup("scrap_detail.html")
    download_actions = {form.get("action") for form in soup.select('form[method="get"][action]')}

    copy_actions = {button.get("data-copy-url") for button in soup.select("button[data-copy-url]")}
    assert copy_actions
    assert copy_actions <= download_actions


def test_cron_presets_document_the_manual_non_javascript_fallback() -> None:
    soup = _soup("schedule_form.html")

    assert soup.select_one('label[for="cron"]') is not None
    fallback = soup.find("noscript")
    assert fallback is not None
    assert "enter" in fallback.get_text(" ", strip=True).lower()
    assert "cron" in fallback.get_text(" ", strip=True).lower()


def test_user_facing_copy_calls_a_stored_page_a_capture() -> None:
    """The API, MCP tools and nav all say "capture"; admin prose must not say "scrap".

    Route names and url_for() targets keep the scrap_id spelling on purpose —
    renaming them would break bookmarked URLs — so only rendered text is checked.
    """
    offenders: list[str] = []

    for template in sorted(TEMPLATES.glob("*.html")):
        soup = BeautifulSoup(template.read_text(), "html.parser")
        for script in soup.find_all("script"):
            script.decompose()
        for text in soup.find_all(string=True):
            for line in str(text).splitlines():
                visible = _strip_jinja(line)
                if _SCRAP_WORD.search(visible):
                    offenders.append(f"{template.name}: {visible.strip()}")

    assert offenders == []


def test_auto_refreshing_capture_status_offers_a_manual_fallback() -> None:
    soup = _soup("capture_status.html")

    assert soup.find("script") is not None, "template no longer auto-refreshes"
    fallback = soup.find("noscript")
    assert fallback is not None, "auto-refresh claim has no non-JavaScript fallback"
    assert "refresh" in fallback.get_text(" ", strip=True).lower()


def test_every_page_offers_a_skip_link_to_the_main_landmark() -> None:
    soup = _soup("base.html")

    main = soup.find("main")
    assert main is not None
    assert main.get("id"), "main landmark needs an id for the skip link to target"

    skip = soup.select_one(f'a.skip-link[href="#{main["id"]}"]')
    assert skip is not None, "no skip link targeting the main landmark"

    nav = soup.find("nav")
    assert nav is not None
    # The skip link must precede the nav, or it cannot skip it.
    assert skip in nav.find_all_previous("a")


def test_theme_control_supports_persistent_light_and_dark_modes() -> None:
    """The shared shell must expose a named control and avoid a theme flash.

    System preference is the first-run default; an operator's explicit choice
    wins on later requests because the admin console is used for long sessions.
    """
    source = (TEMPLATES / "base.html").read_text()
    soup = BeautifulSoup(source, "html.parser")

    html = soup.find("html")
    toggle = soup.select_one("button.theme-toggle")
    assert html is not None and html.has_attr("data-theme")
    assert toggle is not None
    assert toggle.get("aria-label") == "Switch to dark theme"
    assert toggle.get("aria-pressed") == "false"

    head = soup.find("head")
    assert head is not None
    head_source = str(head)
    assert "localStorage" in head_source, "saved theme is not applied before first paint"
    assert "prefers-color-scheme: dark" in source
    assert '[data-theme="light"]' in source
    assert '[data-theme="dark"]' in source


def test_search_shortcut_hint_is_scoped_to_pages_that_have_a_search_target() -> None:
    """The "/" hint must appear only where the handler has something to focus.

    The handler targets input[name=q] or input[name=url]; a page rendering
    neither would advertise a key that does nothing.
    """
    hint_endpoints = {"scraps", "scrape_new", "schedule_new"}

    source = (TEMPLATES / "base.html").read_text()
    guard = re.search(r"\{%\s*if request\.endpoint in \(([^)]*)\)\s*%\}", source)
    assert guard is not None, "hint is unconditional — it lies on pages with no search field"

    guarded = {name.strip().strip("'\"") for name in guard.group(1).split(",") if name.strip()}
    assert guarded == hint_endpoints

    # Every guarded endpoint must really render a focusable target.
    for template in ("scraps.html", "scrape_new.html", "schedule_form.html"):
        soup = _soup(template)
        assert soup.select('input[name="q"], input[name="url"]'), template


def test_crawl_detail_paginates_its_admitted_urls() -> None:
    soup = _soup("crawl_detail.html")

    assert soup.select_one(".pagination") is not None, (
        "admitted URLs are capped but the page never says so"
    )


def test_detail_pages_link_back_to_their_listing() -> None:
    for template_name, listing in (
        ("scrap_detail.html", "scraps"),
        ("crawl_detail.html", "crawls_list"),
    ):
        soup = _soup(template_name)
        back = [a for a in soup.find_all("a") if f"url_for('{listing}'" in str(a.get("href", ""))]
        assert back, f"{template_name} has no link back to its listing"


def test_capture_identity_is_ranked_above_secondary_metadata() -> None:
    """The five metadata facts are not equally useful.

    Capture state and extraction status decide what the operator does next;
    the content hash does not. A flat grid of equal cards ranks them the same
    and wraps a lone orphan card onto its own row at common widths.
    """
    soup = _soup("scrap_detail.html")

    primary = soup.select_one(".status-strip")
    assert primary is not None, "no ranked status region — metadata is still a flat grid"

    strip_text = _strip_jinja(primary.get_text(" ", strip=True)).lower()
    assert "capture state" in strip_text
    assert "extraction" in strip_text
    assert "content hash" not in strip_text, "hash is reference data, not headline status"


def test_destructive_action_is_separated_from_routine_actions() -> None:
    soup = _soup("scrap_detail.html")

    danger = soup.select_one(".actions .danger, .actions-danger .danger")
    assert danger is not None, "delete control lost its danger styling"

    group = soup.select_one(".action-group")
    assert group is not None, (
        "actions are still one flat row — routine and destructive controls read alike"
    )
    assert danger not in group.find_all(True), "destructive control sits inside a routine group"


def test_extractor_records_are_visible_without_downloading_a_file() -> None:
    """Status without data is not a result.

    'extracted / 0 errors' says the extractor ran, not what it produced. The
    page must render the records themselves, not only offer them as a download.
    """
    soup = _soup("scrap_detail.html")

    preview = soup.select_one(".record-preview")
    assert preview is not None, "extractor records are never rendered — the page is download-only"
    # A status check like `records is not none` is not a rendering of the data.
    assert "row.result.records" in str(preview), (
        "record region does not emit the records themselves"
    )


def test_document_sizes_are_labelled_by_which_document_they_measure() -> None:
    """317,673 chars (raw HTML) beside 5.5K chars (extracted text) reads as a
    contradiction unless each number names its own document."""
    soup = _soup("scrap_detail.html")

    size_label = soup.select_one(".size-figure")
    assert size_label is not None, "document size is stated without naming its document"
    label_text = _strip_jinja(size_label.get_text(" ", strip=True)).lower()
    assert "html" in label_text, f"size figure does not name its document: {label_text!r}"


def test_file_inputs_are_claimed_by_the_design_system() -> None:
    """A control the stylesheet never claims renders as a raw browser widget.

    ``input[type="file"]`` was the one field the sheet skipped, so every upload
    form fell back to an OS button and "no file chosen" sitting inline with its
    label — visibly foreign on a page where every other control is styled.
    """
    stylesheet = _soup("base.html").find("style")
    assert isinstance(stylesheet, Tag)
    css = stylesheet.get_text()

    assert 'input[type="file"]' in css, "file inputs must be styled like every other control"
    # The control itself cannot be restyled; its picker button is the only part
    # that can, so dropping this rule silently returns the grey OS button.
    assert "::file-selector-button" in css


def test_every_file_input_is_stacked_over_its_label() -> None:
    """Label and control must not run inline, which is what a bare sibling does.

    ``maintenance.html`` is exempt only until the concurrent edit holding its
    lock lands; the element-level styling above already fixes its appearance,
    and the wrapper is a follow-up. Remove the exemption when it is applied.
    """
    pending_handoff = {"maintenance.html"}
    offenders: list[str] = []

    for template in sorted(TEMPLATES.glob("*.html")):
        if template.name in pending_handoff:
            continue
        soup = BeautifulSoup(template.read_text(), "html.parser")
        for control in soup.select('input[type="file"]'):
            parent = control.parent
            classes = parent.get("class") or [] if isinstance(parent, Tag) else []
            if "form-field" not in classes:
                offenders.append(f"{template.name}:input#{control.get('id')}")

    assert offenders == [], (
        "file inputs must sit in a .form-field so the label stacks above them: "
        + ", ".join(offenders)
    )


class TestEveryUrlForTargetResolves:
    """Endpoint names are strings, so a rename is invisible to mypy and ruff.

    Jinja resolves ``url_for('x')`` against the app's endpoint registry at render
    time. Renaming a view function while missing one reference raises
    ``BuildError`` -- an HTTP 500 on that page -- and nothing before deployment
    says so: the coupling is a string lookup, so neither the type checker nor the
    linter can see it, and a reference inside a conditional branch or an unfilled
    table row is never evaluated by a render test.

    These tests enumerate both sides instead of sampling pages, which is what
    makes them proof rather than coverage.
    """

    @staticmethod
    def _registered_endpoints() -> set[str]:
        """Return the endpoint names the admin app actually registers."""
        from src.admin import app as admin_module

        return {rule.endpoint for rule in admin_module.create_app().url_map.iter_rules()}

    @staticmethod
    def _targets(paths: tuple[Path, ...] | list[Path]) -> dict[str, set[str]]:
        """Map each file to the ``url_for`` endpoint names it references."""
        found: dict[str, set[str]] = {}
        for path in paths:
            names = set(_URL_FOR_TARGET.findall(path.read_text(encoding="utf-8")))
            if names:
                found[path.name] = names
        return found

    def test_the_scanner_finds_targets_and_endpoints(self) -> None:
        """Guard the guard: two empty sets satisfy any subset assertion."""
        endpoints = self._registered_endpoints()
        template_targets = self._targets(sorted(TEMPLATES.glob("*.html")))

        assert len(endpoints) > 20, f"only {len(endpoints)} endpoints registered; app build broke"
        assert len(template_targets) > 5, "url_for scanner matched almost no templates"
        assert "dashboard" in {name for names in template_targets.values() for name in names}

    def test_every_template_url_for_target_is_a_registered_endpoint(self) -> None:
        """A target with no endpoint is a guaranteed 500 when that page renders."""
        endpoints = self._registered_endpoints()
        dangling = {
            template: sorted(names - endpoints)
            for template, names in self._targets(sorted(TEMPLATES.glob("*.html"))).items()
            if names - endpoints
        }

        assert not dangling, (
            "templates reference url_for endpoints that are not registered; each is "
            f"a BuildError (HTTP 500) when the page renders: {dangling}"
        )

    def test_every_redirect_url_for_target_is_a_registered_endpoint(self) -> None:
        """``redirect(url_for(...))`` fails the same way, on the POST path.

        Form handlers redirect after acting. A stale endpoint name there breaks
        the action's *response* rather than a page load, so the write succeeds and
        the operator sees a 500 -- the most confusing possible outcome.
        """
        endpoints = self._registered_endpoints()
        dangling = {
            source: sorted(names - endpoints)
            for source, names in self._targets(ADMIN_SOURCES).items()
            if names - endpoints
        }

        assert not dangling, f"admin Python code redirects to unregistered endpoints: {dangling}"
