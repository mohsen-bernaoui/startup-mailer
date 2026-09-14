"""The frontend feature inventory, pinned.

A redesign is the easiest way to lose a feature: a control that is not carried
across leaves no error behind, and the endpoint it called keeps answering
forever with nobody calling it. Nothing in the previous test suite would have
noticed.

So this file is the inventory itself, as assertions. Every destination, every
control, and every endpoint the browser depends on is named here. Removing one
on purpose means editing this file, which is a deliberate act with a diff;
removing one by accident fails.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import ClassVar

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from tests.ui_source import CSS, HTML, JS


@pytest.fixture
def client(app_db):  # type: ignore[no-untyped-def]
    with TestClient(create_app()) as test_client:
        yield test_client


#: Every screen the product has. Eight before the revamp, eight after: the
#: sidebar regrouped them, it did not merge or drop any.
VIEWS = (
    "dashboard", "recipients", "suspects", "blocklist",
    "templates", "campaign", "stats", "settings",
)

#: Every control that performs work. Grouped by the screen that owns it, which
#: is also the checklist a human would walk to verify the app by hand.
CONTROLS = {
    "dashboard": ["dash-scan"],
    "recipients": [
        "f-source", "f-quality", "f-status", "f-domain", "f-local", "f-q", "f-apply",
        "sel-all-page", "sel-clear", "add-picks", "add-filter", "add-source",
        "rec-prev", "rec-next",
    ],
    "campaign": [
        "c-select", "c-name", "c-dry", "c-ab", "c-create",
        "c-clear-selection", "c-build-queue", "c-template", "c-preview",
        "c-goto-recipients", "c-goto-message",
        "s-quota", "s-start", "s-end", "s-days", "s-delay", "s-batch", "s-pause",
        "s-domain", "s-date", "s-apply",
        "q-show", "a-check", "a-confirm", "a-approve",
        "c-pause", "c-resume", "c-clone", "c-stop",
        # Editing a campaign after it exists. All four of these were write-once
        # until now, so there was nothing here to survive.
        "c-rename", "c-delete", "c-clone-top", "c-ab-live",
        # Operating a campaign, not only building one.
        "c-pause-edit", "c-status",
        # Whole files, chosen without leaving the campaign.
        "c-sources",
    ],
    "templates": [
        "t-select", "t-sample", "t-render", "t-save",
        "t-test", "t-approve", "t-revoke", "t-subject", "t-body",
        # Writing your own message, rather than only rewording the four bundled
        # ones. POST /templates existed and nothing in the browser called it.
        "t-new", "t-duplicate", "t-delete", "t-name", "t-step", "t-variant", "t-active",
        # How the message itself reads. Everything else here measures the
        # sending; this is the one panel that measures what is being sent.
        "t-score",
    ],
    "suspects": ["sus-reason", "sus-prev", "sus-next"],
    "blocklist": ["b-pattern", "b-reason", "b-add", "b-import"],
    "stats": ["st-campaign", "st-period", "st-step", "st-apply", "st-scope",
              "st-funnel", "st-cumulative", "st-source-chart", "st-steps",
              "st-status", "st-controls", "st-pause", "st-resume", "st-stop",
              # The estimated panels. Everything above counts what happened;
              # these say what it implies, and each carries its own limits.
              "st-reply-curve", "st-owed", "st-belief", "st-control",
              "st-drift", "st-cohorts", "st-locked"],
    "settings": ["set-smtp", "set-notify", "set-extract", "set-export", "set-suppression",
                 "set-save-suppression"],
    "global": ["kill", "health", "palette-open"],
}


class TestNothingWasLost:
    @pytest.mark.parametrize("view", VIEWS)
    def test_every_screen_still_exists(self, view: str) -> None:
        assert f'<section id="{view}"' in HTML, f"the {view} screen is gone"
        assert f'data-view="{view}"' in HTML, f"the {view} screen is unreachable from the nav"

    @pytest.mark.parametrize(
        ("screen", "control"),
        [(screen, c) for screen, controls in CONTROLS.items() for c in controls],
    )
    def test_every_control_survived_the_redesign(self, screen: str, control: str) -> None:
        assert f'id="{control}"' in HTML, f"{screen}: control '{control}' was dropped"

    def test_every_control_is_wired_to_something(self) -> None:
        """Present in the markup is not the same as connected. A button that
        renders and does nothing is worse than one that is missing."""
        buttons = re.findall(r'<button id="([a-z0-9-]+)"', HTML)
        # These are anchors, form fields or handled by a loop over ids.
        handled_elsewhere = {"set-export"}
        dead = [
            b for b in buttons
            if b not in handled_elsewhere
            and f"onClick('{b}'" not in JS
            and f"$('{b}')" not in JS
            and f"'{b}'" not in JS
        ]
        assert not dead, f"buttons that render but do nothing: {dead}"


class TestBackendStillReachable:
    """Endpoints the browser depends on. A redesign that stops calling one leaves
    it answering forever with no caller."""

    def _ui_paths(self) -> set[str]:
        paths = set()
        for raw in re.findall(r"api\(\s*[`'\"]([^`'\"]+)", JS):
            path = re.sub(r"\$\{[^}]+\}", "{}", raw.split("?")[0])
            if path.startswith("/"):
                paths.add(path)
        return paths

    def test_the_ui_never_calls_an_endpoint_that_does_not_exist(self, client) -> None:  # type: ignore[no-untyped-def]
        schema = client.get("/openapi.json").json()
        routes = {
            re.sub(r"\{[^}]+\}", "{}", p).removeprefix("/api")
            for p in schema["paths"] if p.startswith("/api")
        }
        missing = {p for p in self._ui_paths() if p not in routes and not p.endswith("/{}")}
        assert not missing, f"the UI calls endpoints that do not exist: {sorted(missing)}"

    @pytest.mark.parametrize(
        "path",
        [
            "/dashboard", "/recipients", "/recipients/suspects", "/campaigns",
            "/templates", "/blocklist", "/suppression", "/sources", "/sources/status",
            "/stats", "/health", "/events", "/defaults", "/export.csv",
        ],
    )
    def test_each_screen_can_load_on_an_empty_install(self, client, path: str) -> None:  # type: ignore[no-untyped-def]
        assert client.get(f"/api{path}").status_code == 200


class TestDesignSystemHolds:
    def test_colour_is_only_ever_a_token(self) -> None:
        """One hard-coded hex is how a theme starts to drift.

        Two exemptions, both deliberate. Pure white as text on a filled button is
        not theme-dependent. The ``@media print`` block is outside the theme
        system entirely: paper is white in both themes, so a screen token would
        be the wrong value there rather than the right one.
        """
        body = CSS.split("@media (prefers-color-scheme: light)")[1] \
            if "@media (prefers-color-scheme: light)" in CSS else CSS
        body = body.split("@media print")[0]
        stray = [
            line.strip() for line in body.splitlines()
            if re.search(r":\s*#[0-9a-fA-F]{3,8}", line)
            and "--" not in line.split(":")[0]
            and "#fff" not in line.lower()
        ]
        assert not stray, f"hard-coded colours outside the token block: {stray}"

    def test_every_token_used_is_a_token_that_exists(self) -> None:
        """A misspelt token is silent: `var(--r-panel)` where the name is
        `--r-surface` does not warn, it just applies nothing, and a panel loses
        its corners in a way nobody notices in review."""
        declared = set(re.findall(r"(--[a-z0-9-]+)\s*:", CSS))
        # A token read with a fallback - `var(--x, 1)` - is explicitly allowed to
        # be absent from the stylesheet, because something else supplies it. The
        # funnel's `--share` comes from JS, one value per bar.
        used = set(re.findall(r"var\((--[a-z0-9-]+)\s*\)", CSS))
        missing = sorted(used - declared)
        assert not missing, f"CSS uses tokens that are never declared: {missing}"

    def test_both_themes_define_the_same_tokens(self) -> None:
        """A token defined in one theme and not the other renders as whatever the
        other theme happened to inherit."""
        dark = set(re.findall(r"(--[a-z0-9-]+):", CSS.split("@media")[0]))
        light_block = CSS.split("@media (prefers-color-scheme: light)")[1].split("}")[0:20]
        light = set(re.findall(r"(--[a-z0-9-]+):", "".join(light_block)))
        # The light theme overrides a subset; every override must name a real token.
        assert light <= dark, f"light theme defines tokens dark mode never declares: {light - dark}"

    def test_motion_is_disabled_under_reduced_motion(self) -> None:
        assert "prefers-reduced-motion: reduce" in CSS

    def test_hover_effects_are_gated_for_touch(self) -> None:
        """A touch device fires :hover on tap, so an ungated hover state sticks
        to whatever was last pressed."""
        assert "(hover: hover) and (pointer: fine)" in CSS

    def test_the_layout_is_responsive(self) -> None:
        assert "max-width: 860px" in CSS, "no mobile breakpoint"
        assert "100dvh" in CSS, "uses a viewport unit that jumps on mobile Safari"


class TestNewCapabilities:
    def test_the_setup_checklist_is_present_and_data_driven(self) -> None:
        assert 'id="setup-check"' in HTML
        # Driven by real endpoints rather than a hardcoded list of steps.
        for endpoint in ("'/sources'", "'/templates'", "'/campaigns'"):
            assert endpoint in JS, f"the checklist does not read {endpoint}"

    def test_the_command_palette_reaches_every_view(self) -> None:
        for view in VIEWS:
            assert f"show('{view}')" in JS or "Object.entries(VIEWS)" in JS

    def test_commands_click_real_controls_rather_than_duplicating_logic(self) -> None:
        """A command that reimplements what a button does is a second copy of the
        behaviour that can drift from it."""
        assert JS.count(".click()") >= 8

    def test_the_campaign_steps_are_gated_not_just_numbered(self) -> None:
        """All four panels used to be enabled at once, so the way to discover the
        dependency order was to press Approve and read the rejection."""
        for n in (1, 2, 3, 4):
            assert f'id="step-{n}"' in HTML, f"step {n} is missing"
            assert f'id="step-{n}-lock"' in HTML, f"step {n} cannot report why it is locked"
        # A locked step must be unreachable by keyboard too, not merely dimmed.
        assert ".inert = " in JS, "locked steps are only dimmed, not disabled"
        assert "gateSteps" in JS

    def test_triage_can_be_driven_from_the_keyboard(self) -> None:
        """There are 3,245 of these decisions. A mouse-only path is why the pile
        is still 3,245."""
        assert "TRIAGE_KEYS" in JS
        for key in ("k:", "d:", "f:"):
            assert key in JS.replace(" ", ""), f"triage shortcut {key} is missing"
        assert "ArrowDown" in JS, "cannot move between rows without the mouse"

    def test_a_triage_decision_does_not_reload_the_page(self) -> None:
        """Reloading a hundred rows after every decision put a network round trip
        between each judgement."""
        assert "row.remove()" in JS

    def test_filters_apply_without_a_button_press(self) -> None:
        assert "scheduleFilter" in JS
        assert "clearFilters" in JS, "no way out of a filter that matches nothing"

    def test_stats_shows_the_charts_not_only_tables(self) -> None:
        """The chart functions already existed and Stats rendered none of them."""
        assert 'id="st-chart"' in HTML
        assert 'id="st-variants"' in HTML
        # The raw numbers stay, behind a disclosure rather than deleted.
        assert 'id="st-days"' in HTML
        assert 'id="st-templates"' in HTML

    def test_every_stats_panel_says_what_it_shows(self) -> None:
        """A panel of numbers that does not say what it counts is a panel people
        learn to skip. Seven of the eight carried a description and Totals - the
        one holding the filters and the headline numbers, and the easiest to
        misread - carried none.

        Asserted so the next panel added here cannot ship without one.
        """
        section = HTML.split('<section id="stats"', 1)[1].split("</section>", 1)[0]
        panels = section.split('<div class="panel">')[1:]
        assert len(panels) >= 8, "the Stats screen lost a panel"
        # Matched as a tag rather than an exact string: a spacing class on the
        # paragraph is not a missing description.
        described = re.compile(r'<p class="note[^"]*">')
        for panel in panels:
            heading = panel.split("<h2>", 1)[1].split("</h2>", 1)[0].strip()
            assert described.search(panel), f"panel '{heading[:40]}' has no description"

    def test_stats_distinguishes_a_person_from_a_robot(self) -> None:
        """Yesterday the campaign screen learned that an automatic reply is not a
        company answering. Stats kept saying `5` with no explanation, so the two
        screens described the same campaign differently."""
        assert 'id="st-reply-mix"' in HTML, "no reply mix on Stats"
        assert 'id="st-repliers"' in HTML, "no way to see who replied"
        assert "replyMixChart(data.by_reply_kind)" in JS
        assert "replierList(data.repliers" in JS

    def test_the_replier_list_is_one_renderer(self) -> None:
        """Stats and the campaign screen show the same thing; two copies of it
        is how they start disagreeing."""
        assert JS.count("export function replierList(") == 1
        assert "withCampaign" in JS, "no way to name the campaign when none is filtered"

    def test_the_queue_is_visible_and_live(self) -> None:
        """The question this answers - "it is nine at night, what is queued and
        when does it move?" - had no answer on any screen."""
        assert 'id="upnext-panel"' in HTML
        assert 'id="upnext-state"' in HTML, "no place to say why sending is paused"
        assert "/queue/upcoming" in JS
        # Live: the stream settles a row the moment it is sent, rather than
        # waiting for the next poll.
        assert "settleUpNext" in JS
        assert "/skip" in JS, "no way to remove one address from the queue"

    def test_nav_items_are_real_links(self) -> None:
        """Focusable, Enter-activatable and openable in a new tab without any
        JavaScript standing in for it."""
        assert 'role="button"' not in HTML
        for view in VIEWS:
            assert f'href="#{view}"' in HTML


class TestReviewFixesHold:
    """Locks in the review's remaining fixes so they cannot silently regress."""

    def test_the_api_is_reachable_under_a_version(self, client) -> None:  # type: ignore[no-untyped-def]
        """Versioned while there is one consumer, so a future breaking change
        has somewhere to go. The unversioned prefix stays for the shipped UI."""
        assert client.get("/api/v1/health").status_code == 200
        assert client.get("/api/health").status_code == 200

    def test_search_treats_like_metacharacters_literally(self, client) -> None:  # type: ignore[no-untyped-def]
        """`%` used to match every row and `_` any single character."""
        everything = client.get("/api/recipients").json()["total"]
        wildcard = client.get("/api/recipients?q=%25").json()["total"]
        assert wildcard <= everything
        if everything:
            assert wildcard == 0, "a literal % matched rows that do not contain one"

    def test_the_stream_has_a_connection_cap(self) -> None:
        from app.sending.broadcast import MAX_SUBSCRIBERS

        assert MAX_SUBSCRIBERS > 0

    def test_when_a_source_was_last_read_is_exposed(self, client) -> None:  # type: ignore[no-untyped-def]
        """Recorded since the first migration and shown nowhere until now."""
        body = client.get("/api/sources").json()
        assert "extracted_at" in str(body) or body["sources"] == []
        assert "extracted_at" in JS, "the Settings table does not show it"


class TestFormsAreForms:
    """There were zero ``<form>`` elements, zero ``required``, zero
    ``aria-invalid`` and zero ``aria-describedby`` in the entire product.

    Consequences that showed up constantly: Enter never submitted anything, no
    field was marked mandatory, and every validation failure arrived as a
    floating toast four hundred pixels from the input that caused it.
    """

    #: Each create surface, and the control that submits it.
    FORMS: ClassVar[dict[str, str]] = {
        "t-form": "t-save", "c-form": "c-create", "b-form": "b-add"
    }

    @pytest.mark.parametrize(("form", "submit"), sorted(FORMS.items()))
    def test_each_create_surface_is_a_real_form(self, form: str, submit: str) -> None:
        assert f'<form id="{form}"' in HTML, f"{form} is not a form - Enter will do nothing"
        assert f'type="submit" id="{submit}"' in HTML, f"{submit} does not submit {form}"
        assert f"$('{form}').onsubmit" in JS, f"{form} has no submit handler"

    def test_mandatory_fields_say_so(self) -> None:
        for field in ("t-name", "t-subject", "t-body", "c-name", "b-pattern"):
            assert re.search(rf'id="{field}"[^>]*required|required[^>]*id="{field}"', HTML), (
                f"{field} is mandatory and does not say so"
            )

    def test_errors_land_at_the_field(self) -> None:
        assert "aria-describedby" in HTML
        assert "aria-invalid" in JS, "nothing ever marks a field invalid"
        for slot in ("t-name-err", "c-name-err", "b-pattern-err", "t-form-err"):
            assert f'id="{slot}"' in HTML, f"no error slot for {slot}"


class TestAccessibleNames:
    def test_no_checkbox_is_labelled_with_whitespace(self) -> None:
        """Both campaign checkboxes had two labels: a ``<label for=>`` holding
        ``&nbsp;`` purely to make the flex row line up, and a second one
        wrapping the input. The spacer is the one ``for=`` bound, so the
        accessible name of the two most consequential toggles on the screen was
        blank. Alignment is CSS now."""
        assert "&nbsp;</label>" not in HTML
        assert "label.check" in CSS, "the alignment the spacers provided has no replacement"

    def test_every_checkbox_carries_words(self) -> None:
        for box in re.findall(r'<input type="checkbox" id="([a-z0-9-]+)"', HTML):
            pattern = (
                rf'<label class="check[^"]*">\s*<input type="checkbox" id="{box}"[^>]*>\s*<span>'
            )
            assert re.search(pattern, HTML), f"{box} has no visible label text of its own"


class TestNothingIsDoubleClickable:
    """Exactly one control in the app used to lock while its request was in
    flight. ``t-test`` sends a real email and ``c-create`` makes a campaign;
    double-click either and you got two of them."""

    @staticmethod
    def _handlers() -> dict[str, str]:
        """Every ``onClick`` registration, mapped to its own source.

        A registration ends at the first line closing at column zero, or at its
        own line when it is a one-liner - so a handler's body cannot run on into
        the next one and report it as unlocked.
        """
        lines = JS.splitlines()
        found: dict[str, str] = {}
        for index, line in enumerate(lines):
            match = re.match(r"^onClick\('([a-z0-9-]+)',", line)
            if not match:
                continue
            if line.rstrip().endswith(");"):
                found[match.group(1)] = line
                continue
            end = next(
                (j for j in range(index + 1, len(lines)) if lines[j].startswith("}")),
                index,
            )
            found[match.group(1)] = "\n".join(lines[index : end + 1])
        return found

    def test_every_mutating_handler_locks_while_it_runs(self) -> None:
        # A handler that calls the API with a method other than GET is a
        # mutation and must pass a busy label. Counting them this way means a
        # handler added later cannot quietly skip it.
        unlocked = [
            name
            for name, body in self._handlers().items()
            if re.search(r"method: '(POST|PUT|PATCH|DELETE)'", body) and "busy:" not in body
        ]
        assert not unlocked, f"mutating handlers that do not lock: {unlocked}"

    def test_the_two_that_cost_real_money_are_covered(self) -> None:
        """``t-test`` puts a message in your inbox and two SMTP connections on
        the wire; ``c-create`` makes a campaign, and a campaign used to be
        impossible to delete."""
        handlers = self._handlers()
        for name in ("t-test", "t-new", "t-duplicate", "t-delete"):
            assert "busy:" in handlers[name], f"{name} is double-clickable"
        assert "submitting($('c-create')" in JS, "Create does not lock while it runs"

    def test_no_row_action_is_double_clickable_either(self) -> None:
        """`onClick` binds by id, and a button built inside a generated table row
        has none - so every row action escaped the rule the named controls now
        follow: Skip, Block, Unblock, Re-contact, and all four triage decisions.

        Re-contact is the worst of them. Its own handler is documented as "the
        one action here that can result in someone being mailed twice".
        """
        assert "function rowAction(" in JS
        lines = JS.splitlines()
        starts = [i for i, line in enumerate(lines) if "onclick: guard(" in line]
        assert starts, "no inline handlers found - this test has stopped checking anything"
        # `guard` alone reports an error and moves on; it does not lock. That is
        # correct for a read-only action and wrong for anything that writes.
        mutating = [
            i + 1
            for i in starts
            if re.search(
                r"method: '(POST|PUT|PATCH|DELETE)'", "\n".join(lines[i : i + 12])
            )
        ]
        assert not mutating, f"row actions that write but do not lock, at lines {mutating}"

    def test_a_keyboard_decision_cannot_repeat(self) -> None:
        """Triage runs on single keypresses - K, D, F, R - so locking the buttons
        is not enough: holding a key repeats it, and each repeat is another POST
        for a row already decided."""
        assert "let deciding = false;" in JS
        assert "if (deciding) return;" in JS

    def test_a_control_a_renderer_owns_is_not_re_enabled_behind_it(self) -> None:
        """`c-template` and `c-ab-live` go inert once a campaign is running.
        Blindly restoring `disabled = false` after a request would hand them back
        immediately after the request that made them illegal."""
        assert "data-managed" in HTML
        assert "if (!node.dataset.managed) node.disabled = false;" in JS

    def test_the_helper_restores_the_button_on_failure(self) -> None:
        assert "function submitting(" in JS
        helper = JS.split("function submitting(", 1)[1].split("\nfunction ", 1)[0]
        assert "finally" in helper, "a failed request would leave the button disabled for ever"


class TestChoosingAndSeeingWhatGoesOut:
    def test_the_campaign_screen_has_its_own_file_picker(self) -> None:
        """Sending a whole file is the common case and used to be the long way
        round: leave the campaign, go to Recipients, set a filter, press "add
        everything matching"."""
        assert 'id="c-sources"' in HTML
        assert "loadCampaignSources" in JS
        assert "/sources`" in JS, "the picker never fetches the per-campaign counts"

    def test_the_picker_shows_what_is_subtracted(self) -> None:
        """A file offering 12 of 103 has to explain itself, or it looks broken."""
        for column in ("Suspect", "Blocked", "Contacted"):
            assert f"'{column}'" in JS, f"the picker does not show {column.lower()}"

    def test_a_selection_reads_as_a_sentence(self) -> None:
        """It used to render as its own JSON: `include_source {"source":"x"}`."""
        assert "function describeSelection(" in JS

    def test_the_preview_shows_every_message_not_just_the_first(self) -> None:
        """Follow-ups went out having been seen by nobody, because the preview
        rendered step 0 and the schedule sent steps 1 and 2 weeks later."""
        assert "result.messages" in JS
        assert "details" in JS and "msg" in CSS

    def test_skips_are_always_spelled_out(self) -> None:
        """Silence about what was subtracted is how "I approved 400 and 380
        went" happens - which is the failure the blocklist table was built to
        end, and it survived in a second mechanism."""
        assert "function summarySkips(" in JS
        for key in ("own_address", "role_address", "blacklisted", "suspect_skipped"):
            assert key in JS, f"{key} is computed by the API and never shown"


class TestPickingUpWhereYouLeftOff:
    def test_the_campaign_you_are_working_on_survives_a_reload(self) -> None:
        """A campaign is a draft on the server the moment it is created, so the
        work was never lost - but the id lived only in memory, so a refresh
        dropped you back to "pick a campaign" with a half-built draft sitting
        unnamed in a dropdown. Building one is not a single sitting."""
        assert "localStorage" in JS
        assert "function rememberCampaign(" in JS
        # One setter, so none of the five assignment sites can forget it.
        strays = re.findall(r"^\s*state\.campaignId = (?!id;|remembered;)", JS, re.M)
        assert not strays, f"{len(strays)} place(s) set campaignId without remembering it"

    def test_a_deleted_campaign_is_forgotten_rather_than_restored(self) -> None:
        """Restoring an id that no longer exists wires the screen to a 404."""
        assert "campaigns.campaigns.some((c) => c.id === remembered)" in JS


class TestJudgingSuspectsPerFile:
    def test_the_suspect_count_opens_the_list(self) -> None:
        """Leaving suspects out of "everything in this file" is right by default,
        but the only ways to change your mind were a global setting or the whole
        Triage queue - neither answers "what are the 26 in *this* file?"."""
        assert "function reviewSuspects(" in JS
        assert 'id="c-suspects"' in HTML
        assert "/suspects?source=" in JS

    def test_they_are_added_as_individual_reviewed_picks(self) -> None:
        """Which is what makes them send: a hand-picked address overrides the
        blanket suspect rule, and nothing else."""
        panel = JS.split("async function reviewSuspects(", 1)[1].split("\n}\n", 1)[0]
        assert "mode: 'include_one'" in panel
        assert "suspect_chosen" in JS, "the count of reviewed suspects is never shown"

    def test_an_unusable_address_says_why(self) -> None:
        """Blocked and already-contacted outrank any review, so they are shown
        disabled with the reason rather than silently missing."""
        panel = JS.split("async function reviewSuspects(", 1)[1].split("\n}\n", 1)[0]
        assert "blacklisted" in panel and "already contacted" in panel
        assert "disabled: unusable" in panel


class TestLifecycleControlsAreGatedPerAction:
    """One boolean used to gate Pause, Resume and Stop together:

        const running = ['running', 'queued', 'done'].includes(c.state);

    `paused` was not in it, so the moment a campaign paused, Resume went grey -
    in the one state where it is the only useful action - and Stop with it. And
    `done` *was* in it, so all three were live on a finished campaign, where all
    three either 409 or do nothing.
    """

    def test_the_single_running_boolean_is_gone(self) -> None:
        assert "const running =" not in JS, "the one-boolean gate is back"
        assert "function lifecycleControls(" in JS

    def test_each_control_answers_for_itself(self) -> None:
        gates = JS.split("function lifecycleControls(", 1)[1].split("\n}", 1)[0]
        for control in ("'c-pause'", "'c-resume'", "'c-stop'", "'c-clone'"):
            assert control in gates, f"{control} is not gated individually"
        # Resume is the whole point: it must key on paused and nothing else.
        assert "c.state === 'paused'" in gates

    def test_a_disabled_control_says_why(self) -> None:
        """Silently grey is the failure this replaces - there was no way to tell
        a button that does not apply from one that is broken.

        This used to assert `node.title` directly. The reason now travels
        through `setGate`, which keeps the control focusable so the explanation
        survives keyboard and touch as well - the guarantee is the same one,
        reachable by more people, so the assertion moved off the mechanism.
        """
        gates = JS.split("function lifecycleControls(", 1)[1].split("\n}", 1)[0]
        assert "why" in gates and "setGate(" in gates
        # and setGate is what actually carries the sentence to the user
        setter = JS.split("export function setGate", 1)[1].split("\n}", 1)[0]
        assert "aria-disabled" in setter and "dataset.why" in setter

    def test_pausing_to_edit_is_a_button_not_documentation(self) -> None:
        assert 'id="c-pause-edit"' in HTML
        assert "onClick('c-pause-edit'" in JS


class TestPausedIsEditable:
    def test_editability_comes_from_the_server(self) -> None:
        """The frontend re-deriving this rule is how it ended up disagreeing
        with the backend about paused campaigns in the first place."""
        assert "c.editable" in JS
        assert "const draft = c.state === 'draft';" not in JS

    def test_a_locked_step_is_locked_for_the_keyboard_too(self) -> None:
        """Un-locking a paused campaign has to go back through `inert`, or the
        steps become visually live and keyboard-unreachable."""
        gate = JS.split("function gateSteps(", 1)[1].split("\nfunction ", 1)[0]
        assert "inert = !!locked" in gate
        assert "const frozen = !c.editable" in gate

    def test_step_four_changes_verb_rather_than_screen(self) -> None:
        """Resuming is the same four gates with a different endpoint, so it is
        the same step - not a second one somewhere else."""
        assert "'Resume sending' : 'Approve and start'" in JS
        assert "resume-check" in JS, "the pre-flight never runs for a paused campaign"
        assert "function showReadiness(" in JS


class TestAPauseIsImpossibleToMiss:
    def test_the_reason_is_rendered(self) -> None:
        """A campaign stops itself on a bounce spike, an SMTP auth failure or a
        template error. The reason was recorded on `last_error`, returned in the
        payload, and shown nowhere."""
        assert "function renderStatus(" in JS
        assert 'id="c-status"' in HTML
        assert "Paused automatically" in JS
        assert "Paused by you" in JS, "the two kinds of pause read the same"

    def test_the_live_stream_carries_it(self) -> None:
        """It was the only worker event never published, so a bounce spike could
        halt sending with the console open and the screen showing health."""
        assert "'campaign.paused'" in JS
        assert "publish_threadsafe" in (
            Path(__file__).resolve().parent.parent / "app" / "campaigns" / "service.py"
        ).read_text(encoding="utf-8")

    def test_permission_is_not_requested_on_load(self) -> None:
        """That prompt, arriving before the page has done anything, is the one
        everybody dismisses reflexively."""
        assert "function askToInterrupt(" in JS
        boot = JS.split("askToInterrupt()")
        assert len(boot) > 1
        assert "Notification.requestPermission" not in JS.split(
            "async function askToInterrupt(", 1
        )[0], "permission is requested outside the deliberate moment"

    def test_the_system_notification_only_fires_when_you_are_elsewhere(self) -> None:
        helper = JS.split("function notifyOutsideTheTab(", 1)[1].split("\n}", 1)[0]
        assert "document.visibilityState === 'visible'" in helper
        assert "Notification.permission !== 'granted'" in helper


class TestStatsCanBeFiltered:
    """Every number on the Stats screen was lifetime and global. `days` existed
    in the API since it was written with nothing driving it, and there was no
    campaign filter at all, so "how did that one do" had no answer anywhere."""

    def test_the_filter_bar_exists_and_submits(self) -> None:
        for control in ("st-campaign", "st-period", "st-step", "st-apply"):
            assert f'id="{control}"' in HTML, f"{control} is missing"
        assert '<form id="st-form"' in HTML
        assert "$('st-form').onsubmit" in JS

    def test_no_id_is_used_twice(self) -> None:
        """`st-days` already belonged to the daily-numbers list, so a Period
        select of that name would have silently broken both."""
        ids = re.findall(r'\bid="([a-z0-9-]+)"', HTML)
        duplicates = sorted({i for i in ids if ids.count(i) > 1})
        assert not duplicates, f"duplicate element ids: {duplicates}"

    def test_the_screen_says_what_it_is_showing(self) -> None:
        """Otherwise a filtered screenshot is indistinguishable from lifetime
        totals."""
        assert 'id="st-scope"' in HTML
        assert "function statsScope(" in JS

    def test_follow_ups_are_not_treated_as_one_step(self) -> None:
        """With FOLLOWUP_DAYS=7,21 a follow-up is step 1 or 2. The filter sends
        -1, which the backend reads as "any follow-up"."""
        query = JS.split("function statsQuery(", 1)[1].split("\n}", 1)[0]
        assert "'-1'" in query, "follow-ups only would select a single step"


class TestTheChartsObeyTheFilter:
    def test_stats_no_longer_borrows_the_dashboard_payload(self) -> None:
        """The two charts came from /dashboard, which knows nothing about any
        filter - so narrowing the tables would have left them showing
        everything, and the chart is the more prominent of the two."""
        body = JS.split("async function loadStats(", 1)[1].split("\n}\n", 1)[0]
        assert "api('/dashboard')" not in body, "Stats still reads the unfiltered payload"
        assert "data.daily" in body and "data.variants" in body

    def test_it_makes_one_request(self) -> None:
        body = JS.split("async function loadStats(", 1)[1].split("\n}\n", 1)[0]
        assert body.count("await api(") == 1


class TestTheRotationPanelHasRealNumbers:
    def test_it_no_longer_reads_a_key_that_does_not_exist(self) -> None:
        """`/stats` returned `by_template`; the panel read `stats.variants`, and
        `|| []` turned the undefined into `0 sent · 0 replies · —` on every row,
        for ever, instead of raising."""
        assert "stats.variants || stats.by_template" in JS


class TestTheCampaignReport:
    def test_a_finished_campaign_shows_what_it_produced(self) -> None:
        assert 'id="c-report"' in HTML
        assert "async function renderReport(" in JS
        assert "/report`" in JS

    def test_it_shows_while_the_campaign_is_still_running(self) -> None:
        """It used to render only for a campaign that had ended - "a report on
        one still sending is a half-answer" - which is true of the *rate* and was
        applied to the whole panel.

        `c-report` is the only thing on that screen that mentions replies, so a
        campaign in flight showed queue mechanics and nothing else. JAGOS ran
        five days, collected eight replies, and its screen said "403 pending ·
        154 sent". The caveat belongs on the rate, not on the numbers existing.
        """
        body = JS.split("async function renderReport(", 1)[1].split("\n}\n", 1)[0]
        assert "if (!r.sent) { node.hidden = true; return; }" in body, (
            "the panel should hide only when there is nothing to report"
        )
        assert "Results so far" in body, "no heading for a campaign still sending"

    def test_it_says_when_the_reply_rate_is_not_final(self) -> None:
        """Replies keep arriving after a message goes out, so a rate read today
        is a floor rather than the rate it will earn."""
        body = JS.split("async function renderReport(", 1)[1].split("\n}\n", 1)[0]
        assert "not final" in body

    def test_it_separates_a_person_from_a_robot(self) -> None:
        """An automatic reply is not counted in the rate, by design - so a
        campaign with eight replies reported five, and nothing said why. Both
        numbers are shown, and the reason is written down."""
        body = JS.split("async function renderReport(", 1)[1].split("\n}\n", 1)[0]
        assert "replies_auto" in body, "the automatic count is not shown"
        assert "from a person" in body
        assert "left out of the rate" in body, "the difference is not explained"

    def test_it_names_the_addresses_that_replied(self) -> None:
        """A count says something happened and not who with, and the address is
        what you go and search for in Gmail."""
        assert "function replierList(" in JS
        assert "repliers" in JS

    def test_the_reply_mix_is_charted(self) -> None:
        assert "export function replyMixChart(" in JS
        body = JS.split("async function renderReport(", 1)[1].split("\n}\n", 1)[0]
        assert "replyMixChart(" in body and "funnelChart(" in body

    @pytest.mark.parametrize(
        "kind", ["interest", "unknown", "on_file", "refusal", "opt_out", "auto"]
    )
    def test_every_reply_kind_has_a_colour_and_a_swatch(self, kind: str) -> None:
        """A fill without its swatch gives a legend of identical grey squares,
        and the chart stops explaining itself."""
        assert f".c-{kind} {{" in CSS, f"reply kind {kind} has no chart colour"
        assert f".swatch.c-{kind} {{" in CSS, f"reply kind {kind} has no legend swatch"


class TestTheFourCharts:
    """Two charts answered "what happened each day" and "which variant wins".
    Nothing showed the shape of the pipeline, progress against the list, which
    file is worth re-scraping, or whether follow-ups earn their keep."""

    CHARTS: ClassVar[dict[str, str]] = {
        "funnelChart": "st-funnel",
        "cumulativeChart": "st-cumulative",
        "sourceChart": "st-source-chart",
        "stepChart": "st-steps",
    }

    @pytest.mark.parametrize(("fn", "slot"), sorted(CHARTS.items()))
    def test_each_chart_exists_and_has_somewhere_to_render(self, fn: str, slot: str) -> None:
        assert f"function {fn}(" in JS, f"{fn} is missing"
        assert f'id="{slot}"' in HTML, f"{slot} has no slot in the markup"
        assert f"$('{slot}').replaceChildren(" in JS, f"{slot} is never filled"

    def test_they_read_the_filtered_payload(self) -> None:
        """Anything reading /dashboard here would ignore the filters and
        contradict the tables underneath."""
        body = JS.split("async function loadStats(", 1)[1].split("\n}\n", 1)[0]
        for source in ("data.by_step", "data.by_source", "data.daily", "data.list_total"):
            assert source in body, f"a chart does not read {source}"

    def test_nothing_animates_its_own_arrival_except_the_funnel(self) -> None:
        """Stats renders on every visit to the tab. A chart that animates in
        several times a day stops being information."""
        assert "funnel-bar > span" in CSS
        assert "transition: transform" in CSS

    def test_the_funnel_does_not_animate_a_layout_property(self) -> None:
        """The bar above it carries a comment explaining why it has no
        transition: width is layout, and animating it thrashes."""
        block = CSS.split(".funnel-bar > span {", 1)[1].split("}", 1)[0]
        assert "transition: width" not in block
        assert "scaleX" in block

    def test_a_thin_sample_says_so(self) -> None:
        """A reply rate on nine sends is noise, and showing it bare invites
        acting on it - the variant chart already says this and the new ones
        must not be less honest."""
        body = JS.split("function sourceChart(", 1)[1].split("\n}\n", 1)[0]
        assert "too few to trust" in body


class TestStatsCanActOnTheCampaign:
    def test_the_controls_are_there(self) -> None:
        for control in ("st-status", "st-controls", "st-pause", "st-resume", "st-stop"):
            assert f'id="{control}"' in HTML, f"{control} is missing"

    def test_they_reuse_the_campaign_screen_renderer(self) -> None:
        """Two copies of "what state is this campaign in" would drift."""
        body = JS.split("async function showStatsCampaign(", 1)[1].split("\n}\n", 1)[0]
        assert "renderStatus(campaign)" in body

    def test_they_are_hidden_until_a_campaign_is_chosen(self) -> None:
        body = JS.split("async function showStatsCampaign(", 1)[1].split("\n}\n", 1)[0]
        assert "status.hidden = true" in body and "controls.hidden = true" in body

    def test_each_control_is_gated_for_the_state(self) -> None:
        body = JS.split("async function showStatsCampaign(", 1)[1].split("\n}\n", 1)[0]
        assert "'st-resume': campaign.state === 'paused'" in body
        assert "['running', 'queued'].includes(campaign.state)" in body


class TestTheWeekendSuggestionIsActionable:
    """The schedule step offers the weekend rather than complaining about it,
    and the offer carries the button that accepts it."""

    def test_the_plan_renders_suggestions_beside_the_warnings(self) -> None:
        assert "plan.suggestions" in JS

    def test_accepting_writes_the_weekdays_the_backend_computed(self) -> None:
        """The value comes from the payload, never re-derived in the browser -
        that is what keeps the applied schedule identical to the one whose
        finish date the suggestion just promised."""
        assert "s.weekdays" in JS
        assert "$('s-days').value = s.weekdays" in JS

    def test_it_is_not_styled_as_a_warning(self) -> None:
        assert ".suggestion {" in CSS
        assert "className: 'suggestion'" in JS


class TestTheAccessibilityFixesHold:
    """Five failures a template-only scan could not see.

    The earlier audit read `index.html` and the partials and pronounced the UI
    clean. Every one of these lives in DOM that JavaScript builds, which that
    scan never looked at - so they are pinned here rather than trusted.
    """

    def test_row_checkboxes_are_named(self) -> None:
        """The recipients table's checkbox column header is empty, so without a
        per-row name the control announces as an unlabelled checkbox and there
        is no way to tell which address is being picked."""
        assert "'aria-label': `Select ${r.email}`" in JS

    def test_the_step_strip_does_not_rely_on_colour(self) -> None:
        """Done and not-done were green versus grey and nothing else, which
        WCAG 1.4.1 forbids and a red-green deficiency reads as one colour."""
        assert "step-mark" in JS and ".steps .step-mark" in CSS
        # and the state reaches a screen reader, which a bare glyph does not
        assert "'sr-only' }, done ?" in JS

    def test_the_worker_state_keeps_its_label_on_a_small_screen(self) -> None:
        """`.livedot span { display: none }` left a 6px coloured dot carrying
        the only indication of whether mail is going out, with `title` as the
        fallback - and `title` never appears on a touch device."""
        assert ".livedot span { display: none; }" not in CSS

    def test_every_table_is_named(self) -> None:
        """A table with no caption or label is announced only by its cell
        contents, so its purpose has to be inferred from the data inside it."""
        static_tables = HTML.count("<table")
        named_static = HTML.count("<table aria-label=")
        assert named_static == static_tables, f"{static_tables - named_static} unnamed in markup"
        built = JS.count("el('table'")
        named = JS.count("el('table', { 'aria-label'")
        assert named == built, f"{built - named} unnamed tables built in JS"

    def test_unavailable_controls_can_still_say_why(self) -> None:
        """`disabled` takes an element out of the tab order, so a `title` on one
        is unreachable by keyboard and never shown on touch. Every explanation
        of why a control is unavailable was written that way."""
        assert "export function setGate" in JS
        # the refusal is written once, where every button already passes
        assert "aria-disabled') === 'true'" in JS
        assert 'button[aria-disabled="true"]' in CSS

    def test_the_screen_reader_utility_is_not_display_none(self) -> None:
        """`display: none` removes the text from the accessibility tree too,
        which defeats the point of having it."""
        block = CSS.split(".sr-only {")[1].split("}")[0]
        assert "clip-path" in block and "display: none" not in block


class TestTheBounceChartsExist:
    """Bounces were counted globally and nowhere else.

    Which scraped file produces dead addresses, and whether the rate is climbing
    toward the one that pauses everything, were both unanswerable - and a bad
    file is the most likely way this account gets suspended.
    """

    @pytest.mark.parametrize("container", ["st-bounce-source", "st-deliverability"])
    def test_each_new_chart_has_somewhere_to_render(self, container: str) -> None:
        assert f'id="{container}"' in HTML
        assert f"$('{container}')" in JS

    def test_the_threshold_comes_from_the_server(self) -> None:
        """A limit typed twice is a chart that can disagree with the worker that
        enforces it."""
        assert "sustained_threshold" in JS

    def test_the_chart_draws_the_line_it_is_measured_against(self) -> None:
        """It plots a *daily* bounce rate and used to label the line "pauses at
        20%" - but 20% is the *hourly* spike limit, which a daily average can
        never reach. So the chart drew a line nothing could cross and every day
        looked safe, while the sustained rate that does stop a campaign was not
        on it at all."""
        body = JS.split("export async function loadStats(", 1)[1].split("\n}\n", 1)[0]
        assert "data.sustained_threshold" in body
        assert "data.bounce_threshold" not in body, (
            "the hourly spike limit is back on a chart of daily averages"
        )

    def test_the_per_file_table_reports_bounces(self) -> None:
        assert "row.bounce_rate" in JS and "row.bounced" in JS


class TestTheForecastPanelExplainsItself:
    """A pause said sending stopped, and nothing said when it ends.

    These are projected numbers that decide whether sending restarts by itself,
    so a date with no working shown is something you either take on faith or
    ignore. The panel prints the fraction it divided, the plausible range for
    that sample, and what left the window since the row above.
    """

    def test_it_has_somewhere_to_render(self) -> None:
        assert 'id="st-forecast"' in HTML
        assert 'id="st-forecast-panel"' in HTML
        assert "$('st-forecast')" in JS

    def test_it_hides_when_nothing_is_blocked(self) -> None:
        """A panel explaining when a block lifts, on a screen where nothing is
        blocked, is a worry the product invented for itself."""
        assert "hidden = !forecast?.blocking_now" in JS

    def test_it_shows_the_sum_not_only_the_percentage(self) -> None:
        """A percentage alone is a number to believe; the fraction beside it is
        one to check."""
        assert "bounced ÷" in JS
        assert "forecast.contacted" in JS and "forecast.bounced" in JS

    def test_it_distinguishes_abstaining_from_clearing(self) -> None:
        """Three states, not two. A row that stops blocking because the sample
        fell under the floor has not improved - the guard gave up on it, and
        colouring that like good news would say the opposite of what happened."""
        assert "no_sample" in JS
        assert "not enough evidence" in JS

    def test_it_shows_the_range_beside_the_rate(self) -> None:
        assert "row.low" in JS and "row.high" in JS

    def test_the_explanation_covers_what_is_counter_intuitive(self) -> None:
        """Four rules that are all easy to get backwards, and all load-bearing
        for reading the table at all."""
        panel = HTML.split('id="st-forecast-panel"', 1)[1].split("</div>\n\n", 1)[0]
        assert "people, not messages" in panel
        assert "abstains" in panel
        assert "rolling" in panel or "ending now" in panel
        assert "impossible" in panel, "the range is shown but does not decide - say why"

    def test_the_resume_hint_is_not_static(self) -> None:
        """The note beside the Resume button is where the decision is actually
        made. While the guard blocks, resuming costs a delivery attempt and stops
        again immediately - and the old text said only that resume re-checks the
        message, which is true and not the thing that decides it."""
        assert "function lifecycleHint" in JS
        assert "delivery attempt" in JS

    def test_the_daily_panel_shows_numbers_not_blocks(self) -> None:
        """It was a row of block characters scaled to the busiest day, directly
        under a real chart of the same series - so the one thing it could add,
        the figures, was the one thing it did not show."""
        assert "'█'.repeat" not in JS
        assert "Sending by day" in JS

    def test_the_daily_panel_marks_the_capped_days(self) -> None:
        """A short day means one thing if the allowance ran out and quite
        another if the queue did."""
        assert "daily cap reached" in JS and "d.capped" in JS

    def test_the_variant_chart_is_not_drawn_twice(self) -> None:
        """It was on the dashboard and on Stats. Only the Stats one narrows with
        the filters, so the pair could disagree about the same campaign."""
        assert 'id="chart-variants"' not in HTML
        assert 'id="st-variants"' in HTML

    def test_where_the_list_stands_is_kept_on_the_dashboard(self) -> None:
        """Not a duplicate: it covers the whole corpus, including the addresses
        never contacted, which the funnel does not describe."""
        assert 'id="chart-statuses"' in HTML


#: Each table's accessible name, paired with a column heading only that table
#: has. A name is checked against its own contents rather than merely existing,
#: because the failure this catches is not a missing label but a wrong one.
TABLE_LABELS = (
    ("Reply rate by message variant", "Rate"),
    ("Messages in rotation", "Approval"),
    ("Send list in order", "Quality"),
    ("Source files", "Will send"),
    ("Addresses in this file", "What was in the file"),
    ("Source files and extraction status", "Last read"),
    ("Reply rate by template variant", "Reply rate"),
    ("Sending by day", "Bounced"),
    ("Results by source file", "Bounce rate"),
    ("Message approval status", "Last tested"),
    ("Messages going out next", "Address"),
)


class TestEveryTableIsNamedForWhatItHolds:
    """A bulk pass named thirteen tables and put three of the names on the wrong
    ones - two of them swapped, so the queue announced itself as reply rates and
    the reply-rate table as the queue.

    That is worse than leaving them unnamed. An unlabelled table makes a screen
    reader user read the columns; a mislabelled one tells them not to bother.
    Checking that a name exists would have passed on all thirteen, so each name
    is tied here to a heading only its own table carries.
    """

    @pytest.mark.parametrize(("label", "column"), TABLE_LABELS)
    def test_the_name_matches_the_contents(self, label: str, column: str) -> None:
        marker = f"'aria-label': '{label}'"
        assert marker in JS, f"no table is named {label!r}"
        after = JS.split(marker, 1)[1][:600]
        assert f"'{column}'" in after, (
            f"{label!r} is not on the table with a {column!r} column"
        )

    def test_no_two_tables_share_a_name(self) -> None:
        """Two tables with one name is the shape the swap left behind."""
        names = re.findall(r"el\('table', \{ 'aria-label': '([^']+)' \}", JS)
        duplicates = {n for n in names if names.count(n) > 1}
        assert not duplicates, f"tables sharing a name: {sorted(duplicates)}"

    def test_every_table_built_in_js_is_named(self) -> None:
        built = JS.count("el('table'")
        named = JS.count("el('table', { 'aria-label'")
        assert named == built, f"{built - named} unnamed tables"


class TestTheStatsControlsExplainThemselves:
    def test_they_use_the_same_gate_as_the_campaign_screen(self) -> None:
        """These were left on `disabled` plus `title` when the campaign screen
        moved to `setGate`, so the same three controls answered on one screen and
        stayed silent on the other."""
        block = JS.split("async function showStatsCampaign(", 1)[1].split("\n}", 1)[0]
        assert "setGate(" in block
        assert ".disabled = " not in block and ".title = " not in block


class TestTheBounceChartsSayWhatKindOfProblemItIs:
    """The rate was charted three ways and every one of them answers "how much".

    None could answer "what kind", because the reason was parsed out of each
    bounce message and thrown away - so a rate made of guessed addresses and a
    rate made of a blocked sender looked identical while calling for opposite
    responses.
    """

    @pytest.mark.parametrize("container", ["st-bounce-reason", "st-bounce-mx"])
    def test_each_has_somewhere_to_render(self, container: str) -> None:
        assert f'id="{container}"' in HTML
        assert f"$('{container}')" in JS

    def test_the_panel_says_what_each_answer_would_mean(self) -> None:
        """A chart of five categories is only useful if the reader knows which
        one is bad news of a different kind. `blocked` is not a worse list, it is
        a different problem."""
        panel = HTML.split('<h2>Why they bounce</h2>', 1)[1].split("</div>", 1)[0]
        assert "no such mailbox" in panel.lower()
        assert "blocked" in panel.lower()
        assert "makes it worse" in panel

    def test_the_reason_carries_its_meaning_to_the_screen(self) -> None:
        """Written once, on the server, beside the classification it explains -
        rather than a second copy in JavaScript that can drift from it."""
        assert "row.means" in JS

    def test_the_mx_panel_says_what_it_is_measuring(self) -> None:
        """"Live domain" is the honest share of the bounce rate that is guessed
        addresses; "no MX record" is a bug, not a statistic.

        Whitespace-normalised, because the markup wraps and a phrase split
        across two lines is still the phrase."""
        panel = HTML.split('<h2>Could the MX check have caught it</h2>', 1)[1]
        flat = " ".join(panel.split())
        assert "no DNS check could have helped" in flat
        assert "worth investigating" in flat


class TestTheReplyAttributionIsVisible:
    def test_it_says_how_much_is_inferred(self) -> None:
        """`matched_by` shipped and nothing showed it. A figure built partly on a
        guess should say so where it is read, not only in a docstring."""
        assert 'id="st-attribution"' in HTML
        assert "attributionNote" in JS

    def test_a_guessed_row_is_marked_and_an_exact_one_is_not(self) -> None:
        """Marking the exact ones would put a badge on every row; marking the
        inferred ones is the information."""
        assert "reply.matched_by === 'recent'" in JS


class TestTheStableIdIsOnScreen:
    """`Recipient.id` is a sequence number - a re-extraction reassigns it, so
    anything written down against one points at a different company afterwards."""

    def test_the_recipients_table_shows_it(self) -> None:
        assert "r.public_id" in JS
        assert "<th style=\"width:90px\">ID</th>" in HTML

    def test_the_repliers_list_shows_it(self) -> None:
        assert "reply.id" in JS

    def test_the_export_leads_with_it(self) -> None:
        """First column, because it is the one that still means something in a
        spreadsheet six months from now."""
        from pathlib import Path

        route = (Path(__file__).resolve().parent.parent
                 / "app" / "api" / "routes_stats.py").read_text(encoding="utf-8")
        header = route.split('writer.writerow(', 1)[1].split(")", 1)[0]
        assert header.strip().startswith('["id", "email"')


class TestTheMessageIsScoredToo:
    """Every other panel in this product measures the sending. This one measures
    the message, which is the single input entirely under the owner's control and
    the only one nothing could previously say anything about."""

    def test_it_has_somewhere_to_render(self) -> None:
        assert 'id="t-score"' in HTML
        assert "$('t-score')" in JS

    def test_it_scores_the_rendered_message(self) -> None:
        """`{% if company %}` is not four words. A count taken off the template
        source reads both branches of every conditional and counts Jinja as
        prose, so the score comes back with the render."""
        assert "result.score" in JS

    def test_every_check_shows_the_figure_behind_it(self) -> None:
        """The findings here are counter-intuitive - shorter wins, boring
        subjects win - so a bare pass/fail would read as opinion. The panel
        renders each note's detail, which is where the number lives."""
        assert "note.detail" in JS

    def test_it_never_blocks_a_send(self) -> None:
        """A second opinion, not a gate. A message that scores badly and that you
        have read and approved is still yours to send, so nothing that decides
        whether a campaign may run is allowed to consult it.

        Asserted against the source rather than the browser, because that is
        where a gate would actually be added."""
        from pathlib import Path

        root = Path(__file__).resolve().parent.parent / "app"
        gatekeepers = [
            root / "campaigns" / "service.py",     # check_approval, approve, resume
            root / "sending" / "scheduler.py",     # the send loop
            root / "campaigns" / "selection.py",   # who gets written to
        ]
        for path in gatekeepers:
            assert "linter" not in path.read_text(encoding="utf-8"), (
                f"{path.name} consults the message score - it is advice, not a gate"
            )


class TestTheEstimatedPanelsExplainThemselves:
    """A chart with a confidence band invites more trust than a bar chart does,
    and has to earn it.

    Everything above these panels counts what happened. These estimate what it
    means, which is a different kind of claim - so each one states on the page
    what it is doing, what it is built from, and where it stops being able to
    tell you anything. A reader who cannot tell a measurement from a model will
    act on the model as though it were one.
    """

    def _panel(self, heading: str) -> str:
        body = HTML.split(f"<h2>{heading}</h2>", 1)[1].split("</div>", 1)[0]
        return " ".join(body.split())

    def test_the_reply_curve_explains_censoring(self) -> None:
        """The one idea a reader must have to read the chart at all: people who
        have not replied yet are still counted, and for how long."""
        panel = self._panel("When replies arrive")
        assert "not replied" in panel and "yet" in panel
        assert "refusal" in panel, "the mistake it avoids is not named"

    def test_the_owed_panel_says_it_cannot_exceed_the_plateau(self) -> None:
        """Otherwise the obvious reading is that everyone eventually replies,
        which would turn a 3% reply rate into a promise of two hundred."""
        panel = self._panel("Replies still owed")
        assert "never reply" in panel

    def test_the_rate_panel_justifies_not_showing_a_bare_percentage(self) -> None:
        panel = self._panel("What the reply rate actually is")
        assert "range" in panel
        assert "0%" in panel, "the zero-replies case is what earns the whole approach"

    def test_the_control_chart_explains_why_the_limits_move(self) -> None:
        """Limits that change per day look like a bug unless the reason is
        stated: ten messages say much less than a hundred."""
        panel = self._panel("Is the bounce rate stable")
        assert "two bounces from ten" in panel.lower() or "from ten" in panel
        assert "recomputed" in panel

    def test_the_drift_panel_gives_the_number_that_justifies_it(self) -> None:
        """Without "forty-four days against ten" this is just a second line on
        the same data."""
        panel = self._panel("Is it drifting")
        assert "forty-four" in panel and "ten" in panel

    def test_the_locked_panel_says_what_would_unlock_each_model(self) -> None:
        """"There is no model for this" and "this needs thirty replies and you
        have four" are different statements, and only the second is actionable."""
        panel = self._panel("Not enough evidence yet")
        assert "replies, not messages" in panel
        assert "noise" in panel, "the reason for not fitting it anyway is missing"

    @pytest.mark.parametrize("container", [
        "st-reply-curve", "st-owed", "st-belief",
        "st-control", "st-drift", "st-cohorts", "st-locked",
    ])
    def test_every_estimated_panel_is_rendered(self, container: str) -> None:
        assert f"$('{container}')" in JS

    def test_the_models_come_from_the_filtered_endpoint(self) -> None:
        """Not from `/dashboard`, which knows nothing about the three filters -
        the mistake that once left the charts showing everything while the tables
        below them narrowed."""
        assert "data.models" in JS

    def test_the_new_chart_styles_exist(self) -> None:
        """A chart referencing a class the stylesheet does not define renders
        invisibly and fails nothing."""
        for name in (".c-band", ".c-limit", ".c-dot"):
            assert name in CSS, f"{name} is used by a chart and not styled"
