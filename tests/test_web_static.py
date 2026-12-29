from __future__ import annotations

import re
import unittest
from pathlib import Path

from echobot.app.console_template import assemble_console
from locale_sources import locale_sources
from css_imports import read_css_bundle


WEB_ROOT = Path(__file__).resolve().parents[1] / "echobot" / "app" / "web"


def _read_i18n_sources() -> str:
    shell = (WEB_ROOT / "shell-i18n.js").read_text(encoding="utf-8")
    return "\n".join([shell, *locale_sources()])


def _read_stage_sources() -> str:
    paths = sorted((WEB_ROOT / "features" / "stage").glob("*.js"))
    paths.append(WEB_ROOT / "stage-app.js")
    return "\n".join(path.read_text(encoding="utf-8") for path in paths)


class WebStaticAssetTests(unittest.TestCase):
    def test_dynamic_empty_session_message_refreshes_with_language(self) -> None:
        messages_js = (WEB_ROOT / "modules" / "messages.js").read_text(encoding="utf-8")
        history_js = (
            WEB_ROOT / "features" / "sessions" / "history.js"
        ).read_text(encoding="utf-8")

        self.assertIn('.message-text[data-content-key]', messages_js)
        self.assertIn("syncLocalizedMessageBody(body, options)", messages_js)
        self.assertIn('contentKey: "console.emptySessionStart"', history_js)

    def test_console_applies_operator_capabilities_without_exposing_admin_controls(self) -> None:
        html = assemble_console(WEB_ROOT)
        app_js = (WEB_ROOT / "app.js").read_text(encoding="utf-8")
        access_js = (WEB_ROOT / "features" / "access.js").read_text(encoding="utf-8")
        chat_runner_js = (
            WEB_ROOT / "features" / "chat" / "job-runner.js"
        ).read_text(encoding="utf-8")
        i18n_js = _read_i18n_sources()

        self.assertIn('id="access-role-badge"', html)
        self.assertIn("data-admin-only", html)
        self.assertIn('"console.accessRoleOperator"', i18n_js)
        self.assertIn('"console.accessRoleAdmin"', i18n_js)
        self.assertIn('from "./features/access.js"', app_js)
        self.assertIn("applyAccessContext(config", app_js)
        self.assertIn('querySelectorAll("[data-admin-only]")', access_js)
        self.assertIn("can_use_agent", access_js)
        self.assertIn("can_use_agent", chat_runner_js)

    def test_display_mode_uses_layout_mode_contract(self) -> None:
        display_mode_js = (WEB_ROOT / "shell-display-mode.js").read_text(encoding="utf-8")
        responsive_css = (WEB_ROOT / "styles" / "responsive.css").read_text(encoding="utf-8")
        shell_pages_css = read_css_bundle(WEB_ROOT / "styles", "shell-pages.css")
        i18n_js = _read_i18n_sources()

        self.assertIn("dataset.layoutMode", display_mode_js)
        self.assertIn("dataset.requestedDisplayMode", display_mode_js)
        self.assertIn('"displayMode.tablet"', i18n_js)
        self.assertIn('document.querySelectorAll("[data-display-mode-switcher]")', display_mode_js)
        self.assertIn('document.createElement("button")', display_mode_js)
        self.assertIn('button.setAttribute("aria-haspopup", "listbox")', display_mode_js)
        self.assertIn('menu.setAttribute("role", "listbox")', display_mode_js)
        self.assertIn('className = "shell-display-mode-menu"', display_mode_js)
        self.assertIn('className = "shell-display-mode-option"', display_mode_js)
        self.assertNotIn('document.createElement("select")', display_mode_js)
        self.assertNotIn('{ code: "portrait"', display_mode_js)
        self.assertNotIn('{ code: "landscape"', display_mode_js)
        self.assertNotIn('data-effective-display-mode="portrait"', responsive_css)
        self.assertNotIn('data-effective-display-mode="landscape"', responsive_css)
        self.assertNotIn('data-effective-display-mode="portrait"', shell_pages_css)
        self.assertNotIn('data-effective-display-mode="landscape"', shell_pages_css)

    def test_html_translatable_attributes_have_i18n_keys(self) -> None:
        checked_attributes = {
            "aria-label": "data-i18n-aria-label-key",
            "placeholder": "data-i18n-placeholder-key",
            "title": "data-i18n-title-key",
        }

        failures: list[str] = []
        for html_path in sorted(WEB_ROOT.glob("*.html")):
            html = assemble_console(WEB_ROOT) if html_path.name == "index.html" else html_path.read_text(encoding="utf-8")
            for match in re.finditer(r"<([A-Za-z][\w:-]*)([^<>]*)>", html):
                tag_name = match.group(1).lower()
                if tag_name in {"html", "meta", "link", "script"}:
                    continue
                attrs = match.group(2)
                for attr_name, i18n_attr_name in checked_attributes.items():
                    if re.search(rf"\b{re.escape(attr_name)}=\"[^\"]+\"", attrs):
                        if not re.search(rf"\b{re.escape(i18n_attr_name)}=\"[^\"]+\"", attrs):
                            failures.append(
                                f"{html_path.relative_to(WEB_ROOT)} <{tag_name}> missing {i18n_attr_name} for {attr_name}",
                            )

        self.assertEqual([], failures)

    def test_console_exposes_role_model_profile_and_control_groups(self) -> None:
        html = assemble_console(WEB_ROOT)
        app_js = (WEB_ROOT / "app.js").read_text(encoding="utf-8")
        sessions_js = (WEB_ROOT / "features" / "sessions.js").read_text(encoding="utf-8")
        session_sidebar_js = (WEB_ROOT / "features" / "sessions" / "sidebar.js").read_text(encoding="utf-8")
        route_mode_js = (WEB_ROOT / "features" / "sessions" / "route-mode.js").read_text(encoding="utf-8")
        chat_runner_js = (WEB_ROOT / "features" / "chat" / "job-runner.js").read_text(encoding="utf-8")
        roles_js = (WEB_ROOT / "features" / "roles.js").read_text(encoding="utf-8")
        runtime_edits_js = (WEB_ROOT / "features" / "runtime-edits.js").read_text(encoding="utf-8")
        asr_js = (WEB_ROOT / "features" / "asr.js").read_text(encoding="utf-8")
        base_css = (WEB_ROOT / "styles" / "base.css").read_text(encoding="utf-8")
        panels_css = read_css_bundle(WEB_ROOT / "styles", "panels.css")
        responsive_css = (WEB_ROOT / "styles" / "responsive.css").read_text(encoding="utf-8")
        i18n_js = _read_i18n_sources()
        live2d_render_js = (
            WEB_ROOT / "features" / "live2d" / "controls" / "render.js"
        ).read_text(encoding="utf-8")
        live2d_backgrounds_js = (
            WEB_ROOT / "features" / "live2d" / "backgrounds.js"
        ).read_text(encoding="utf-8")

        self.assertIn('id="session-settings-summary"', html)
        self.assertIn('id="session-settings-current"', html)
        self.assertIn('id="session-settings-source"', html)
        self.assertIn('id="session-settings-role"', html)
        self.assertIn('id="session-settings-model"', html)
        self.assertIn('id="session-settings-route"', html)
        self.assertIn('id="session-settings-updated"', html)
        self.assertNotIn('id="session-settings-stage-link"', html)
        self.assertNotIn('id="session-settings-messenger-link"', html)
        self.assertIn('id="console-nav-stage-link"', html)
        self.assertIn('id="console-nav-messenger-link"', html)
        self.assertIn('<h1 class="sr-only" data-i18n-key="console.pageTitle">', html)
        self.assertIn('id="console-nav-stage-link" class="console-nav-button" href="/stage?session_name=default" data-session-link', html)
        self.assertIn('href="/admin/sessions"', html)
        self.assertIn('data-admin-only hidden data-i18n-key="admin.sessions"', html)
        self.assertIn('href="/admin"', html)
        self.assertIn('data-i18n-key="console.openAdmin"', html)
        self.assertNotIn('data-i18n-key="console.openSessions"', html)
        self.assertIn('data-i18n-key="console.shellSafetyFullAccess"', html)
        self.assertIn('data-i18n-key="console.shellSafetyWorkspaceWrite"', html)
        self.assertIn('data-i18n-key="console.shellSafetyReadOnly"', html)
        self.assertIn('data-i18n-key="console.runtimeScopeHelp"', html)
        self.assertIn('class="console-admin-handoff"', html)
        self.assertIn('href="/admin/voice-models"', html)
        self.assertIn('href="/admin/live2d"', html)
        self.assertIn('id="role-model-profile-card"', html)
        self.assertIn('id="role-model-profile-link"', html)
        self.assertIn('id="role-model-profile-detail"', html)
        self.assertIn('href="/admin/sessions"', html)
        self.assertIn('href="/admin/characters"', html)
        self.assertNotIn('id="session-create-button"', html)
        self.assertNotIn('id="role-editor"', html)
        self.assertNotIn('id="role-new-button"', html)
        self.assertNotIn('id="role-edit-button"', html)
        self.assertNotIn('id="role-delete-button"', html)
        self.assertNotIn('id="role-save-button"', html)
        self.assertNotIn('id="role-cancel-button"', html)
        self.assertIn('id="model-profile-select"', html)
        self.assertIn('id="session-privacy-mode-checkbox"', html)
        self.assertIn('id="model-profile-link"', html)
        self.assertIn('id="session-settings-save-button"', html)
        self.assertIn('id="session-runtime-change-status"', html)
        self.assertIn('id="stage-background-apply-button"', html)
        self.assertIn(
            'context.character && typeof context.character === "object"',
            app_js,
        )
        self.assertIn(
            'context.llm_model && typeof context.llm_model === "object"',
            app_js,
        )
        self.assertIn(
            'context.live2d_model && typeof context.live2d_model === "object"',
            app_js,
        )
        self.assertIn('privacy_mode: Boolean(DOM.sessionPrivacyModeCheckbox?.checked)', app_js)
        self.assertIn('data-i18n-key="console.applyToStage"', html)
        self.assertIn('data-i18n-key="console.applyBackgroundToStage"', html)
        self.assertIn('data-i18n-key="console.backgroundApplyHelp"', html)
        self.assertIn('data-language-switcher', html)
        self.assertIn('app.js?v=session-runtime-p1-4', html)
        self.assertIn(
            'features/live2d/index.js?v=session-runtime-p1-2',
            app_js,
        )
        self.assertIn(
            'backgrounds.js?v=background-i18n-1',
            (WEB_ROOT / "features" / "live2d" / "index.js").read_text(
                encoding="utf-8",
            ),
        )
        self.assertIn('shell-i18n.js?v=session-runtime-p1-3', app_js)

        self.assertIn('shell-display-mode.js?v=display-menu-1', app_js)
        self.assertIn('id="console-advanced-overrides-panel"', html)
        self.assertIn('data-i18n-key="console.advancedOverrides"', html)
        self.assertIn('data-i18n-key="console.advancedOverridesHelp"', html)
        self.assertIn('data-i18n-key="console.groupModelRouting"', html)
        self.assertIn('data-i18n-key="console.groupVoice"', html)
        self.assertIn('data-i18n-key="console.groupLive2dStage"', html)
        self.assertIn('data-i18n-key="console.groupRuntimeJobs"', html)
        for summary_class in (
            "settings-summary",
            "stage-background-header",
            "stage-effects-header",
        ):
            for summary_match in re.finditer(
                rf'<summary class="{summary_class}">(.*?)</summary>',
                html,
                re.DOTALL,
            ):
                self.assertNotRegex(
                    summary_match.group(1),
                    r"<(?:button|input|select|textarea|a)\b",
                )
        self.assertIn("noteInput.name = noteFieldName", live2d_render_js)
        self.assertIn("input.name = inputFieldName", live2d_render_js)
        self.assertIn("shortcutInput.name = shortcutFieldName", live2d_render_js)
        self.assertIn("await syncModelProfileFromServer()", app_js)
        self.assertIn("selectConsoleModelProfile", app_js)
        self.assertIn("updateSessionRuntimeOverrides", app_js)
        self.assertIn("buildConsoleRuntimeOverride", app_js)
        self.assertIn("role_name: roleState.currentRoleName", app_js)
        self.assertIn("appState.config?.access?.can_use_agent", app_js)
        self.assertIn("? sessionState.currentRouteMode", app_js)
        self.assertIn(': "chat_only"', app_js)
        self.assertNotIn("voice_profile_id: profileId", app_js)
        self.assertNotIn("live2d_model_id: profileId", app_js)
        self.assertIn("currentStageBackgroundOverride", app_js)
        self.assertIn("tts.applyRuntimeVoiceProfile", app_js)
        self.assertIn("asr.applyRuntimeVoiceProfile", app_js)
        self.assertIn("applyStageBackgroundRuntimeOverride", app_js)
        self.assertIn("context && context.stage && typeof context.stage", app_js)
        self.assertIn("DOM.stageBackgroundApplyButton", app_js)
        self.assertIn('source: "console"', app_js)
        self.assertIn('"/api/stage/events"', app_js)
        self.assertNotIn("/api/model-profiles/${encodeURIComponent(nextProfileId)}/activate", app_js)
        self.assertNotIn("notifyModelProfileChanged", app_js)
        self.assertNotIn(
            '`/api/sessions/${encodeURIComponent(sessionName)}/role`',
            roles_js,
        )
        self.assertNotIn("api.updateSessionRouteMode(", sessions_js)
        self.assertIn("runtime-overrides", (WEB_ROOT / "features" / "sessions" / "api.js").read_text(encoding="utf-8"))
        self.assertIn("createRuntimeEditsController", app_js)
        self.assertIn("markRuntimeDirty", roles_js)
        self.assertIn("markRuntimeDirty", sessions_js)
        self.assertIn("confirmDiscardChanges", sessions_js)
        self.assertIn("beforeunload", runtime_edits_js)
        self.assertIn("window.confirm", runtime_edits_js)
        self.assertIn("markApplied", app_js)
        self.assertNotIn('requestJson("/api/web/asr/provider"', asr_js)
        self.assertIn('"console.applyToStage": "Apply to Stage"', i18n_js)
        self.assertIn('"console.applyToStage": "套用到前台"', i18n_js)
        self.assertIn('"console.applyToStage": "应用到前台"', i18n_js)
        self.assertIn('"console.applyBackgroundToStage"', i18n_js)
        self.assertIn('"console.backgroundApplyHelp"', i18n_js)
        self.assertIn('"console.runtimeChangesPending": "Not applied to Stage"', i18n_js)
        self.assertIn('"console.runtimeChangesPending": "尚未套用到前台"', i18n_js)
        self.assertIn('"console.runtimeChangesPending": "尚未应用到前台"', i18n_js)
        self.assertIn('"console.runtimeChangesDiscardConfirm"', i18n_js)
        self.assertIn("getUiLanguage: () => i18n.language", app_js)
        self.assertIn("function stageBackgroundOptionLabel(background)", live2d_backgrounds_js)
        self.assertIn(
            'return t("console.noStageBackground")',
            live2d_backgrounds_js,
        )
        self.assertIn(
            "option.textContent = stageBackgroundOptionLabel(background)",
            live2d_backgrounds_js,
        )
        self.assertIn(
            "label: stageBackgroundOptionLabel(selectedOption)",
            live2d_backgrounds_js,
        )
        self.assertIn('document.querySelectorAll("[data-language-switcher]")', i18n_js)
        self.assertNotIn('document.querySelector("[data-language-switcher]")', i18n_js)
        self.assertIn('document.createElement("button")', i18n_js)
        self.assertIn('button.setAttribute("aria-haspopup", "listbox")', i18n_js)
        self.assertIn('menu.setAttribute("role", "listbox")', i18n_js)
        self.assertIn('className = "shell-language-menu"', i18n_js)
        self.assertIn('className = "shell-language-option"', i18n_js)
        self.assertNotIn('document.createElement("select")', i18n_js)
        self.assertIn('"/api/channels/stage-targets"', sessions_js)
        self.assertIn("renderSessionSettings", sessions_js)
        self.assertIn("DOM.consoleNavStageLink", sessions_js)
        self.assertIn("DOM.consoleNavMessengerLink", sessions_js)
        self.assertIn("sessionModelProfileLabel", sessions_js)
        self.assertIn("sessionSourceLabel", sessions_js)
        self.assertIn('value === "agent"', route_mode_js)
        self.assertIn('return "force_agent"', route_mode_js)
        self.assertNotIn("handleCreateSession", sessions_js)
        self.assertNotIn('action === "rename"', sessions_js)
        self.assertNotIn('action === "delete"', sessions_js)
        self.assertNotIn('requestJson("/api/roles", {\n                    method: "POST"', roles_js)
        self.assertNotIn('`/api/roles/${encodeURIComponent(roleState.currentRoleName)}`', roles_js)
        self.assertNotIn('`/api/roles/${encodeURIComponent(roleCard.name)}`', roles_js)
        self.assertNotIn('t("console.rename")', session_sidebar_js)
        self.assertNotIn('t("console.delete")', session_sidebar_js)
        self.assertIn(".session-settings-summary-block", panels_css)
        self.assertIn("calc(100dvh - 480px)", panels_css)
        self.assertIn("min-height: 64px", panels_css)
        self.assertIn(".session-settings-header {\n    display: grid;", panels_css)
        self.assertIn(".console-admin-handoff", panels_css)
        self.assertIn("min-height: 40px", panels_css)
        self.assertIn(".console-quick-nav", base_css)
        self.assertIn("min-height: 40px", base_css)
        self.assertIn(".sr-only", base_css)
        self.assertIn("flex: 1 1 min(100%, 420px)", base_css)
        self.assertIn("flex-wrap: wrap", base_css)
        self.assertIn("grid-template-columns: auto minmax(0, 1fr)", responsive_css)
        self.assertIn(".model-profile-manage-link", responsive_css)
        self.assertNotIn("width: 100vw", responsive_css)
        self.assertIn(".session-settings-grid", panels_css)
        self.assertIn(".session-settings-grid", responsive_css)
        self.assertIn(".console-nav-button", responsive_css)
        self.assertIn("@media (max-width: 899px)", responsive_css)
        self.assertIn('html[data-layout-mode="tablet"][data-viewport-orientation="landscape"] .page-shell', responsive_css)
        self.assertIn("grid-template-columns: minmax(0, 1fr) minmax(320px, min(44vw, 420px));", responsive_css)
        self.assertIn("html[data-layout-mode=\"tablet\"] .page-resizer", responsive_css)
        self.assertIn(
            "max-height: min(48vh, clamp(220px, calc(100dvh - 480px), 480px))",
            panels_css,
        )
        self.assertIn("min-height: 250px", panels_css)
        self.assertIn("response_language: getUiLanguage()", chat_runner_js)
        self.assertIn("SHELL_SAFETY_MODE_LABEL_KEYS", (WEB_ROOT / "features" / "layout" / "runtime.js").read_text(encoding="utf-8"))
        self.assertNotIn('"danger-full-access": "full access"', (WEB_ROOT / "features" / "layout" / "runtime.js").read_text(encoding="utf-8"))
        self.assertIn("renderRoleModelProfileCard", roles_js)
        self.assertIn('window.location.pathname === "/console"', app_js)
        self.assertIn("document.body.dataset.shellMode = shellMode", app_js)

    def test_messenger_uses_localized_file_picker(self) -> None:
        html = (WEB_ROOT / "messenger.html").read_text(encoding="utf-8")
        app_js = (WEB_ROOT / "messenger-app.js").read_text(encoding="utf-8")
        i18n_js = _read_i18n_sources()

        self.assertIn('id="messenger-file-button"', html)
        self.assertIn('data-i18n-key="messenger.chooseFiles"', html)
        self.assertIn('id="messenger-file-summary"', html)
        self.assertIn("updateFileSelectionSummary", app_js)
        for key in (
            "messenger.chooseFiles",
            "messenger.noFilesSelected",
            "messenger.filesSelected",
        ):
            self.assertGreaterEqual(i18n_js.count(f'"{key}"'), 3)

    def test_shell_pages_keep_accessible_headings_and_responsive_text(self) -> None:
        stage_html = (WEB_ROOT / "stage.html").read_text(encoding="utf-8")
        admin_html = (WEB_ROOT / "admin.html").read_text(encoding="utf-8")
        models_html = (WEB_ROOT / "models.html").read_text(encoding="utf-8")
        voice_html = (WEB_ROOT / "voice-models.html").read_text(encoding="utf-8")
        live2d_html = (WEB_ROOT / "live2d.html").read_text(encoding="utf-8")
        characters_html = (WEB_ROOT / "characters.html").read_text(encoding="utf-8")
        shell_pages_css = read_css_bundle(WEB_ROOT / "styles", "shell-pages.css")
        i18n_js = _read_i18n_sources()

        self.assertIn('<h1 class="sr-only" data-i18n-key="stage.pageTitle">', stage_html)
        self.assertIn('class="admin-link-sections"', admin_html)
        self.assertIn('data-i18n-key="admin.workflowsHeading"', admin_html)
        self.assertIn('data-i18n-key="admin.configurationHeading"', admin_html)
        self.assertIn('data-i18n-key="admin.developerOpsHeading"', admin_html)
        self.assertIn('id="admin-health-output" data-i18n-key="admin.loading"', admin_html)
        self.assertIn('id="model-profile-status" data-i18n-key="models.loading"', models_html)
        self.assertIn('id="voice-profile-status" data-i18n-key="models.loading"', voice_html)
        self.assertIn('id="live2d-profile-status" data-i18n-key="models.loading"', live2d_html)
        self.assertIn('id="character-profile-status" data-i18n-key="characters.loading"', characters_html)
        self.assertIn('<details id="character-package-import"', characters_html)
        self.assertIn('class="character-package-summary"', characters_html)
        self.assertIn(".model-profile-card span", shell_pages_css)
        self.assertIn('.admin-page input:not([type="checkbox"]):not([type="radio"]):not([type="range"])', shell_pages_css)
        self.assertIn(".character-package-summary", shell_pages_css)
        self.assertIn(".channels-root .structure-card-grid", shell_pages_css)
        self.assertIn(".channels-field-row input:not([type=\"checkbox\"])", shell_pages_css)
        self.assertIn(".messenger-file-input", shell_pages_css)
        self.assertIn("@media (max-width: 767px)", shell_pages_css)
        self.assertIn(".channels-local-test input", shell_pages_css)
        self.assertIn("overflow-wrap: anywhere", shell_pages_css)

        for key in (
            "console.sessionSettings",
            "console.sessionSettingsHelp",
            "console.adminHandoff",
            "console.adminHandoffHelp",
            "console.advancedOverrides",
            "console.advancedOverridesHelp",
            "console.sessionSettingCurrent",
            "console.sessionSettingSource",
            "console.sessionSettingRole",
            "console.sessionSettingModel",
            "console.sessionSettingRoute",
            "console.sessionSettingUpdated",
            "console.sessionSourceManual",
            "console.quickNavAria",
            "console.openStage",
            "console.openMessenger",
            "console.openAdmin",
            "console.openSessions",
            "admin.sessions",
            "admin.workflowsHeading",
            "admin.workflowsHelp",
            "admin.configurationHeading",
            "admin.configurationHelp",
            "admin.developerOpsHeading",
            "admin.developerOpsHelp",
            "console.modelProfileManage",
            "console.modelProfileSwitching",
            "console.modelProfileSwitched",
            "console.modelProfileSwitchFailed",
            "console.roleModelProfile",
            "console.roleModelProfileBound",
            "console.roleModelProfileUnbound",
            "console.roleSwitchedWithProfile",
            "console.groupModelRouting",
            "console.groupVoice",
            "console.groupLive2dStage",
            "console.groupRuntimeJobs",
            "console.privacyMode",
            "console.runtimeScopeHelp",
            "console.shellSafetyFullAccess",
            "console.shellSafetyWorkspaceWrite",
            "console.shellSafetyReadOnly",
            "console.applyBackgroundToStage",
            "console.applyingBackgroundToStage",
            "console.backgroundAppliedToStage",
            "console.applyBackgroundToStageFailed",
            "console.backgroundApplyHelp",
        ):
            self.assertIn(f'"{key}"', i18n_js)

    def test_admin_sessions_page_owns_session_maintenance(self) -> None:
        app_routes = (WEB_ROOT.parents[0] / "web_pages.py").read_text(encoding="utf-8")
        admin_html = (WEB_ROOT / "admin.html").read_text(encoding="utf-8")
        sessions_html = (WEB_ROOT / "sessions.html").read_text(encoding="utf-8")
        sessions_js = (WEB_ROOT / "sessions-app.js").read_text(encoding="utf-8")
        structure_js = (WEB_ROOT / "structure-app.js").read_text(encoding="utf-8")
        i18n_js = _read_i18n_sources()

        self.assertIn('WebPageRoute("/admin/sessions"', app_routes)
        self.assertIn('href="/admin/sessions"', admin_html)
        self.assertIn('data-i18n-key="admin.sessions"', admin_html)
        self.assertNotIn("Read-only admin index", admin_html)
        self.assertIn('id="sessions-list"', sessions_html)
        self.assertIn('id="sessions-create-form"', sessions_html)
        self.assertIn('id="sessions-create"', sessions_html)
        self.assertIn('id="sessions-create-name"', sessions_html)
        self.assertIn('id="sessions-create-character"', sessions_html)
        self.assertIn('id="sessions-create-route-mode"', sessions_html)
        self.assertIn('value="force_agent"', sessions_html)
        self.assertNotIn('value="agent"', sessions_html)
        self.assertIn('value="chat_only" data-i18n-key="console.routeChatOnly"', sessions_html)
        self.assertIn('value="auto" data-i18n-key="console.routeAuto"', sessions_html)
        self.assertIn('value="force_agent" data-i18n-key="console.routeForceAgent"', sessions_html)
        self.assertNotIn(">chat_only</option>", sessions_html)
        self.assertNotIn(">force_agent</option>", sessions_html)
        self.assertIn('id="sessions-create-channel-type"', sessions_html)
        self.assertIn('id="sessions-create-channel-integration"', sessions_html)
        self.assertIn('id="sessions-edit-form"', sessions_html)
        self.assertIn('id="sessions-edit-character"', sessions_html)
        self.assertIn('id="sessions-edit-route-mode"', sessions_html)
        self.assertIn('id="sessions-edit-channel-type"', sessions_html)
        self.assertIn('id="sessions-edit-channel-integration"', sessions_html)
        self.assertIn('id="sessions-edit-save"', sessions_html)
        self.assertIn('id="sessions-refresh"', sessions_html)
        self.assertIn('"/api/sessions"', sessions_js)
        self.assertIn('"/api/character-profiles"', sessions_js)
        self.assertIn('"/api/channel-integrations"', sessions_js)
        self.assertIn('"/api/sessions/current"', sessions_js)
        self.assertIn('/configuration`', sessions_js)
        self.assertNotIn('/role`', sessions_js)
        self.assertNotIn('/route-mode`', sessions_js)
        self.assertNotIn('/channel-binding`', sessions_js)
        self.assertIn("editSession", sessions_js)
        self.assertIn("saveSessionBinding", sessions_js)
        self.assertIn("renameSession", sessions_js)
        self.assertIn("deleteSession", sessions_js)
        self.assertIn("routeModeLabel(normalizeRouteMode(session.route_mode), i18n.t)", sessions_js)
        self.assertIn("syncChannelTypeFromIntegration", sessions_js)
        self.assertIn("/admin/sessions", structure_js)

        for key in (
            "sessions.pageTitle",
            "sessions.heading",
            "sessions.description",
            "sessions.management",
            "sessions.name",
            "sessions.namePlaceholder",
            "sessions.nameRequired",
            "sessions.character",
            "sessions.useDefaultCharacter",
            "sessions.routeMode",
            "sessions.channelType",
            "sessions.channelIntegration",
            "sessions.noChannelBinding",
            "sessions.noChannelIntegration",
            "sessions.create",
            "sessions.refresh",
            "sessions.useInConsole",
            "sessions.edit",
            "sessions.saveBinding",
            "sessions.bindingSaved",
            "sessions.rename",
            "sessions.delete",
            "sessions.deleteConfirm",
            "sessions.roleMeta",
            "sessions.routeMeta",
            "sessions.channelMeta",
        ):
            self.assertGreaterEqual(i18n_js.count(f'"{key}"'), 3)

    def test_messenger_stage_stream_contract_is_explicit(self) -> None:
        messenger_html = (WEB_ROOT / "messenger.html").read_text(encoding="utf-8")
        stage_html = (WEB_ROOT / "stage.html").read_text(encoding="utf-8")
        messenger_js = (WEB_ROOT / "messenger-app.js").read_text(encoding="utf-8")
        messenger_session_js = (
            WEB_ROOT / "features" / "messenger" / "session-runtime.js"
        ).read_text(encoding="utf-8")
        messenger_stream_js = (
            WEB_ROOT / "features" / "messenger" / "message-stream.js"
        ).read_text(encoding="utf-8")
        stage_js = _read_stage_sources()
        stage_api_js = (WEB_ROOT / "features" / "stage" / "api.js").read_text(
            encoding="utf-8",
        )
        runtime_context_js = (WEB_ROOT / "session-runtime-context.js").read_text(encoding="utf-8")

        self.assertIn("contextRequestToken", stage_js)
        self.assertIn("source !== stageEventSource", stage_js)
        self.assertIn("live2dReloadToken", stage_js)
        self.assertIn("messengerRuntimeContextRequestToken", messenger_js)
        self.assertIn("messengerBusy", messenger_js)
        self.assertIn("messengerSendToken", messenger_js)
        self.assertIn("new AbortController()", messenger_js)
        i18n_js = _read_i18n_sources()

        self.assertIn('id="messenger-session-select"', messenger_html)
        self.assertIn('class="messenger-quick-nav"', messenger_html)
        self.assertIn('href="/stage?session_name=default" data-session-link', messenger_html)
        self.assertIn('id="messenger-runtime-context"', messenger_html)
        self.assertIn('id="messenger-record"', messenger_html)
        self.assertIn('id="messenger-url"', messenger_html)
        self.assertIn('id="messenger-file-input"', messenger_html)
        self.assertIn('id="messenger-attachments"', messenger_html)
        self.assertIn('id="stage-session-select"', stage_html)
        self.assertIn('id="stage-background-image"', stage_html)
        self.assertIn('id="stage-zoom-out"', stage_html)
        self.assertIn('id="stage-zoom-reset"', stage_html)
        self.assertIn('id="stage-zoom-in"', stage_html)
        self.assertIn('data-i18n-aria-label-key="stage.viewControlsAria"', stage_html)
        self.assertIn('data-i18n-key="stage.viewHelp"', stage_html)
        self.assertIn('id="stage-menu-toggle"', stage_html)
        self.assertIn('id="stage-menu-panel"', stage_html)
        self.assertIn('id="stage-subtitle-toggle"', stage_html)
        self.assertIn('id="stage-subtitle-panel"', stage_html)
        self.assertIn('class="stage-control-strip"', stage_html)
        self.assertIn('class="stage-quick-nav"', stage_html)
        self.assertIn('href="/messenger?session_name=default" data-session-link', stage_html)
        self.assertIn('data-i18n-key="stage.sessionTarget">Session</span>', stage_html)
        self.assertIn('id="stage-role-label"', stage_html)
        self.assertIn('id="stage-model-profile-label"', stage_html)
        self.assertIn('id="stage-voice-profile-label"', stage_html)
        self.assertIn('id="stage-live2d-profile-label"', stage_html)
        self.assertIn('id="stage-channel-label"', stage_html)
        self.assertIn('"/api/sessions"', messenger_js)
        self.assertIn('"/api/channels/stage-targets"', messenger_js)
        self.assertIn('"/api/channels/stage-targets"', stage_api_js)
        self.assertIn("/runtime-context", runtime_context_js)
        self.assertIn("fetchSessionRuntimeContext", messenger_js)
        self.assertIn("activeRouteMode(sessionName)", messenger_js)
        self.assertIn("const contextRouteMode = String(runtimeContext?.route_mode", messenger_session_js)
        self.assertNotIn("route_mode: DEFAULT_ROUTE_MODE", messenger_js)
        self.assertIn("fetchSessionRuntimeContext", stage_js)
        self.assertIn("runtimeContextSummaryItems", messenger_session_js)
        self.assertIn("runtimeContextValue", stage_js)
        self.assertIn("STAGE_CONTEXT_REFRESH_INTERVAL_MS", stage_js)
        self.assertIn("getContext: () => runtimeController?.getContext()", stage_js)
        self.assertIn("reloadFromContext", stage_js)
        self.assertIn("applyStageBackgroundFromContext", stage_js)
        self.assertIn("context.stage", stage_js)
        self.assertIn("handleStageWheelZoom", stage_js)
        self.assertIn("handleStagePointerDown", stage_js)
        self.assertIn("handleStagePointerMove", stage_js)
        self.assertIn("handleStagePointerUp", stage_js)
        self.assertIn("handleStageTouchMove", stage_js)
        self.assertIn("handleStageGestureChange", stage_js)
        self.assertIn("handleStageZoomKeyDown", stage_js)
        self.assertIn("stageLive2DZoom", stage_js)
        self.assertIn("stageLive2DOffsetX", stage_js)
        self.assertIn("stageLive2DOffsetY", stage_js)
        self.assertIn("dataset.live2dZoom", stage_js)
        self.assertIn("dataset.live2dOffsetX", stage_js)
        self.assertIn("dataset.live2dOffsetY", stage_js)
        self.assertIn("STAGE_LIVE2D_VIEW_STORAGE_PREFIX", stage_js)
        self.assertIn("currentPlaybackToken !== playbackToken", stage_js)
        self.assertIn("audioSourceNode !== sourceNode", stage_js)
        self.assertIn("canvasHost.dataset.live2dSelectionKey", stage_js)
        self.assertNotIn("normalizeLive2DConfig(config && config.live2d)", stage_js)
        self.assertIn("loadSessions", messenger_js)
        self.assertIn("uploadSelectedFiles", messenger_js)
        self.assertIn("uploadMessengerAttachment", messenger_js)
        self.assertIn("pendingAttachments", messenger_js)
        self.assertIn("selectedSessionName", messenger_js)
        self.assertIn("AbortController", messenger_js)
        self.assertIn("promptWithUrl", messenger_js)
        self.assertIn("createSpeechRecognition", messenger_js)
        self.assertIn("loadStageTargets", stage_js)
        self.assertIn("setStageMenuOpen", stage_js)
        self.assertIn("setSubtitlesHidden", stage_js)
        self.assertIn("STAGE_SUBTITLE_STORAGE_KEY", stage_js)
        self.assertNotIn("/api/stage/context?session_name=", stage_js)
        self.assertIn("loadStageContext", stage_js)
        self.assertIn("renderStageContext", stage_js)
        self.assertIn('const FALLBACK_ROUTE_MODE = "chat_only";', messenger_js)
        self.assertIn("...getResponseLanguagePayload()", messenger_stream_js)
        self.assertIn("return { response_language: i18n.language };", messenger_js)
        self.assertNotIn('const DEFAULT_ROUTE_MODE = "chat_only";', messenger_js)
        self.assertIn("extractStageDirectives", messenger_js)
        self.assertIn("stageDirectivePattern", messenger_js)
        self.assertIn('await publishStageEvent("subtitle", sessionName, ""', messenger_js)
        self.assertIn('await publishStageEvent("assistant_delta", sessionName, delta', messenger_js)
        self.assertIn('await publishStageEvent("assistant_final", sessionName, stageMessage.text', messenger_js)
        self.assertIn("expression: stageMessage.expression", messenger_js)
        self.assertIn("motion: stageMessage.motion", messenger_js)
        self.assertIn('source: "messenger"', messenger_js)
        self.assertIn('"/api/stage/events"', messenger_js)

        self.assertIn("new EventSource(url)", stage_js)
        self.assertIn("stageEventSource.close()", stage_js)
        self.assertIn('source.addEventListener("assistant_delta"', stage_js)
        self.assertIn('source.addEventListener("assistant_final"', stage_js)
        self.assertIn('source.addEventListener("character_state"', stage_js)
        self.assertIn("const pending = refreshStageContext({ reloadLive2D: true });", stage_js)
        self.assertIn("stageTtsRequestBody(spokenText)", stage_js)
        self.assertIn("body.provider = provider", stage_js)
        self.assertIn("body.voice = voice", stage_js)
        self.assertIn("applyVisualState(payload)", stage_js)
        self.assertIn("applyStageExpression", stage_js)
        self.assertIn("playStageMotion", stage_js)
        self.assertIn("subtitleElement.textContent", stage_js)
        self.assertNotIn("subtitleElement.innerHTML", stage_js)
        self.assertIn('"stage.sessionTarget": "Session"', i18n_js)
        self.assertIn('"stage.sessionTarget": "場次"', i18n_js)
        self.assertIn('"stage.sessionTarget": "场次"', i18n_js)
        self.assertIn('"messenger.sessionTarget": "Session"', i18n_js)
        self.assertIn('"messenger.sessionTarget": "場次"', i18n_js)
        self.assertIn('"messenger.sessionTarget": "场次"', i18n_js)
        self.assertNotIn('"stage.sessionTarget": "Target"', i18n_js)
        self.assertNotIn('"stage.sessionTarget": "通訊目標"', i18n_js)
        self.assertNotIn('"stage.sessionTarget": "通讯目标"', i18n_js)
        self.assertNotIn('"messenger.sessionTarget": "Target"', i18n_js)
        self.assertNotIn('"messenger.sessionTarget": "通訊目標"', i18n_js)
        self.assertNotIn('"messenger.sessionTarget": "通讯目标"', i18n_js)

        delta_handler = re.search(
            r'source\.addEventListener\("assistant_delta".*?\}\);',
            stage_js,
            flags=re.S,
        )
        final_handler = re.search(
            r'source\.addEventListener\("assistant_final".*?'
            r'await playTts\(payload\.text\);.*?\n\s*\}\);',
            stage_js,
            flags=re.S,
        )
        self.assertIsNotNone(delta_handler)
        self.assertIsNotNone(final_handler)
        self.assertNotIn("playTts", delta_handler.group(0))
        self.assertIn("playTts(payload.text)", final_handler.group(0))
        self.assertNotIn("refreshStageContext", final_handler.group(0))
        self.assertIn('source.addEventListener("runtime_context_changed"', stage_js)

        for key in (
            "stage.sessionTarget",
            "stage.quickNavAria",
            "stage.contextAria",
            "stage.controlsAria",
            "stage.menu.open",
            "stage.menu.close",
            "stage.menu.eyebrow",
            "stage.menu.title",
            "stage.viewControlsAria",
            "stage.viewControls",
            "stage.viewHelp",
            "stage.zoomOut",
            "stage.zoomReset",
            "stage.zoomIn",
            "stage.subtitle.hide",
            "stage.subtitle.show",
            "stage.sessionFallback",
            "stage.sessionTargetLoadFailed",
            "stage.roleLabel",
            "stage.modelProfileLabel",
            "stage.modelProfileNone",
            "stage.voiceProfileLabel",
            "stage.live2dProfileLabel",
            "stage.channelLabel",
            "runtimeContext.session",
            "runtimeContext.character",
            "runtimeContext.llm",
            "runtimeContext.voice",
            "runtimeContext.live2d",
            "runtimeContext.channel",
            "runtimeContext.notSet",
            "runtimeContext.internalWeb",
            "messenger.session",
            "messenger.quickNavAria",
            "messenger.sessionFallback",
            "messenger.channelTargetOption",
            "messenger.sessionLoadFailed",
            "messenger.runtimeContextUnavailable",
            "messenger.uploadFile",
            "messenger.urlInput",
            "messenger.urlPlaceholder",
            "messenger.startRecording",
            "messenger.stopRecording",
            "messenger.recording",
            "messenger.recordingUnsupported",
            "messenger.uploading",
            "messenger.uploadFailed",
            "messenger.attached",
            "messenger.removeAttachment",
            "channelTargets.disabled",
            "channelTargets.notRunning",
        ):
            self.assertGreaterEqual(i18n_js.count(f'"{key}"'), 3)

    def test_stage_live2d_falls_back_before_noisy_webgl_initialization(self) -> None:
        stage_js = _read_stage_sources()
        i18n_js = _read_i18n_sources()

        self.assertIn("canUsePixiLive2D()", stage_js)
        self.assertIn("canCreateWebGLShaderProgram()", stage_js)
        self.assertIn('"stage.fallback.webglUnavailable"', stage_js)
        self.assertIn("withPixiInitializationGuard", stage_js)
        self.assertIn("isKnownPixiInitializationNoise", stage_js)
        self.assertIn("destroyLive2DApp()", stage_js)
        self.assertIn('"stage.fallback.webglUnavailable"', i18n_js)

    def test_character_profiles_page_is_registered_and_translated(self) -> None:
        app_routes = (WEB_ROOT.parents[0] / "web_pages.py").read_text(encoding="utf-8")
        admin_html = (WEB_ROOT / "admin.html").read_text(encoding="utf-8")
        characters_html = (WEB_ROOT / "characters.html").read_text(encoding="utf-8")
        characters_js = (WEB_ROOT / "characters-app.js").read_text(encoding="utf-8")
        i18n_js = _read_i18n_sources()

        self.assertIn('WebPageRoute("/admin/characters"', app_routes)
        self.assertIn('href="/admin/characters"', admin_html)
        self.assertIn('data-i18n-key="admin.characters"', admin_html)
        self.assertIn('id="character-profile-form"', characters_html)
        self.assertIn('id="character-model-profile"', characters_html)
        self.assertIn('id="character-llm-model"', characters_html)
        self.assertIn('id="character-voice-profile"', characters_html)
        self.assertIn('id="character-live2d-profile"', characters_html)
        self.assertIn('id="character-default-channel-type"', characters_html)
        self.assertIn('id="character-default-channel-integration"', characters_html)
        self.assertIn('id="character-emotion-map"', characters_html)
        self.assertIn('id="character-emotion-map-add"', characters_html)
        self.assertIn('id="character-expression-options"', characters_html)
        self.assertIn('id="character-motion-options"', characters_html)
        self.assertIn('id="character-profile-export"', characters_html)
        self.assertIn('id="character-package-import"', characters_html)
        self.assertIn('id="character-package-json"', characters_html)
        self.assertIn('id="character-package-import-name"', characters_html)
        self.assertIn('id="character-package-overwrite"', characters_html)
        self.assertIn('"/api/character-profiles"', characters_js)
        self.assertIn('"/api/web/config"', characters_js)
        self.assertIn('"/api/channel-integrations"', characters_js)
        self.assertIn("exportSelectedCharacter", characters_js)
        self.assertIn("importCharacterPackage", characters_js)
        self.assertIn("collectEmotionMaps", characters_js)
        self.assertIn("live2dModelForCharacter", characters_js)
        self.assertIn("renderChannelTypeOptions", characters_js)
        self.assertIn("renderChannelIntegrationOptions", characters_js)
        self.assertIn("syncChannelTypeFromIntegration", characters_js)
        self.assertIn('"characters.heading"', i18n_js)
        self.assertIn('"characters.bindingHelp"', i18n_js)
        self.assertIn('"characters.modelProfile"', i18n_js)
        self.assertIn('"characters.llmModel"', i18n_js)
        self.assertIn('"characters.voiceProfile"', i18n_js)
        self.assertIn('"characters.live2dProfile"', i18n_js)
        self.assertIn('"characters.defaultChannelType"', i18n_js)
        self.assertIn('"characters.defaultChannelIntegration"', i18n_js)
        self.assertIn('"characters.noDefaultChannel"', i18n_js)
        self.assertIn('"characters.noDefaultIntegration"', i18n_js)
        self.assertIn('"characters.effectiveProfile"', i18n_js)
        self.assertIn('"characters.emotionMapTitle"', i18n_js)
        self.assertIn('"characters.emotionMapCount"', i18n_js)
        self.assertIn('"characters.exportPackage"', i18n_js)
        self.assertIn('"characters.importPackageTitle"', i18n_js)

    def test_session_centered_admin_model_pages_are_split(self) -> None:
        app_routes = (WEB_ROOT.parents[0] / "web_pages.py").read_text(encoding="utf-8")
        admin_html = (WEB_ROOT / "admin.html").read_text(encoding="utf-8")
        models_html = (WEB_ROOT / "models.html").read_text(encoding="utf-8")
        voice_html = (WEB_ROOT / "voice-models.html").read_text(encoding="utf-8")
        live2d_html = (WEB_ROOT / "live2d.html").read_text(encoding="utf-8")
        sessions_html = (WEB_ROOT / "sessions.html").read_text(encoding="utf-8")
        characters_html = (WEB_ROOT / "characters.html").read_text(encoding="utf-8")
        openwebui_html = (WEB_ROOT / "openwebui.html").read_text(encoding="utf-8")
        deployment_html = (WEB_ROOT / "deployment.html").read_text(encoding="utf-8")
        guide_html = (WEB_ROOT / "guide.html").read_text(encoding="utf-8")
        structure_html = (WEB_ROOT / "structure.html").read_text(encoding="utf-8")
        models_js = (WEB_ROOT / "models-app.js").read_text(encoding="utf-8")
        voice_js = (WEB_ROOT / "voice-models-app.js").read_text(encoding="utf-8")
        live2d_js = (WEB_ROOT / "live2d-app.js").read_text(encoding="utf-8")
        deployment_js = (WEB_ROOT / "deployment-app.js").read_text(encoding="utf-8")
        admin_js = (WEB_ROOT / "admin-app.js").read_text(encoding="utf-8")
        openwebui_js = (WEB_ROOT / "openwebui-app.js").read_text(encoding="utf-8")
        i18n_js = _read_i18n_sources()

        self.assertIn('WebPageRoute("/admin/voice-models"', app_routes)
        self.assertIn('WebPageRoute("/admin/live2d"', app_routes)
        self.assertIn('WebPageRoute("/admin/deployment"', app_routes)
        self.assertIn('href="/admin/voice-models"', admin_html)
        self.assertIn('href="/admin/live2d"', admin_html)
        self.assertIn('href="/admin/deployment"', admin_html)
        expected_links_by_page = {
            "sessions": (sessions_html, ("/admin/models", "/admin/voice-models", "/admin/live2d", "/admin/openwebui")),
            "characters": (characters_html, ("/admin/models", "/admin/voice-models", "/admin/live2d", "/admin/openwebui")),
            "models": (models_html, ("/admin/voice-models", "/admin/live2d", "/admin/openwebui")),
            "voice": (voice_html, ("/admin/models", "/admin/live2d", "/admin/openwebui")),
            "live2d": (live2d_html, ("/admin/models", "/admin/voice-models", "/admin/openwebui")),
            "openwebui": (openwebui_html, ("/admin/models", "/admin/voice-models", "/admin/live2d", "/admin/deployment")),
            "deployment": (deployment_html, ("/admin", "/admin/openwebui", "/admin/channels", "/api/health")),
            "guide": (guide_html, ("/admin/models", "/admin/voice-models", "/admin/live2d", "/admin/openwebui")),
            "structure": (structure_html, ("/admin/models", "/admin/voice-models", "/admin/live2d", "/admin/openwebui")),
        }
        for _page_name, (html, expected_links) in expected_links_by_page.items():
            for href in expected_links:
                self.assertIn(f'href="{href}"', html)
        self.assertIn('data-i18n-key="admin.llmModels"', admin_html)
        self.assertIn('id="model-chat-model"', models_html)
        self.assertNotIn('id="model-tts-provider"', models_html)
        self.assertNotIn('id="model-asr-provider"', models_html)
        self.assertNotIn('id="model-live2d-selection"', models_html)
        self.assertNotIn('model-tts-', models_js)
        self.assertNotIn('model-asr-', models_js)
        self.assertNotIn('model-live2d-', models_js)
        self.assertNotIn('tts: {', models_js)
        self.assertNotIn('asr: {', models_js)
        self.assertNotIn('live2d: {', models_js)
        self.assertIn('id="voice-profile-label"', voice_html)
        self.assertIn('id="voice-tts-provider"', voice_html)
        self.assertIn('id="voice-stt-provider"', voice_html)
        self.assertIn('id="live2d-profile-label"', live2d_html)
        self.assertIn('id="live2d-profile-create"', live2d_html)
        self.assertIn('id="live2d-profile-delete"', live2d_html)
        self.assertIn('id="live2d-selection"', live2d_html)
        self.assertIn('name: DOM.label.value', models_js)
        self.assertIn('name: DOM.label.value', voice_js)
        self.assertIn('name: DOM.label.value', live2d_js)
        self.assertIn("load({ selectedProfileId: updated.id })", models_js)
        self.assertIn("load({ selectedProfileId: updated.id })", voice_js)
        self.assertIn("load({ selectedProfileId: updated.id })", live2d_js)
        self.assertIn("DOM.create.disabled = disabled;", voice_js)
        self.assertIn("DOM.save.disabled = disabled;", voice_js)
        self.assertIn("function resolveExistingProfileId", voice_js)
        self.assertIn("function resolveExistingProfileId", live2d_js)
        self.assertIn('"/api/llm-models"', models_js)
        self.assertIn('"/api/voice-models"', voice_js)
        self.assertIn('"/api/live2d-models"', live2d_js)
        self.assertNotIn('"/api/model-profiles"', models_js)
        self.assertNotIn('"/api/model-profiles"', voice_js)
        self.assertNotIn('"/api/model-profiles"', live2d_js)
        self.assertIn('"/api/web/config"', models_js)
        self.assertIn('"/api/web/config"', voice_js)
        self.assertIn('"/api/web/config"', live2d_js)
        self.assertIn("modelProfilesPayloadFromConfig", models_js)
        self.assertIn("modelProfilesPayloadFromConfig", voice_js)
        self.assertIn("modelProfilesPayloadFromConfig", live2d_js)
        self.assertIn('<title data-i18n-key="console.pageTitle">EchoBot</title>', assemble_console(WEB_ROOT))
        self.assertIn('"console.sessionSettingSource": "Entry point"', i18n_js)
        self.assertIn('"sessions.channelType": "Entry point type"', i18n_js)
        self.assertIn("createProfileFromSelection", live2d_js)
        self.assertIn("deleteSelectedProfile", live2d_js)
        self.assertIn("statusPayload.security_warnings", openwebui_html + (WEB_ROOT / "openwebui-app.js").read_text(encoding="utf-8"))
        self.assertIn("scripts/echobot_entrypoint.py", (WEB_ROOT / "openwebui-app.js").read_text(encoding="utf-8"))
        self.assertIn('id="deployment-status-grid"', deployment_html)
        self.assertIn('id="deployment-guided-grid"', deployment_html)
        self.assertIn('shell-pages.css?v=deployment-2', deployment_html)
        self.assertIn('shell-pages.css?v=ux-public-2', openwebui_html)
        self.assertIn('shell-pages.css?v=ux-public-2', guide_html)
        self.assertIn('deployment-app.js?v=deployment-2', deployment_html)
        self.assertIn('"/api/deployment/status"', deployment_js)
        self.assertIn('shell-i18n.js?v=ux-public-1', deployment_js)
        self.assertIn('shell-i18n.js?v=ux-public-1', admin_js)
        self.assertIn('shell-i18n.js?v=ux-public-1', openwebui_js)
        self.assertIn('admin-app.js?v=ux-public-1', admin_html)
        self.assertIn('openwebui-app.js?v=ux-public-1', openwebui_html)
        self.assertIn("safeHealthSnapshot", admin_js)
        self.assertNotIn("JSON.stringify(payload, null, 2)", admin_js)
        self.assertIn("translatedPayloadText", deployment_js)
        self.assertIn("translatedNextSteps", deployment_js)
        self.assertIn("statusPayload.commands", deployment_js)
        self.assertIn("future_inputs", deployment_js)

        for key in (
            "admin.llmModels",
            "admin.voiceModels",
            "admin.live2d",
            "admin.deployment",
            "voiceModels.heading",
            "voiceModels.description",
            "live2dAdmin.heading",
            "live2dAdmin.description",
            "live2dAdmin.catalog",
            "openwebui.allowedTargets",
            "openwebui.requireTargetUser",
            "openwebui.security",
            "deployment.statusHeading",
            "deployment.guidedHeading",
            "deployment.commandsHeading",
            "deployment.readiness.localEchoBot",
            "deployment.readiness.cloudflareWarning",
            "deployment.nextStep.loginCloudflare",
        ):
            self.assertGreaterEqual(i18n_js.count(f'"{key}"'), 3)

    def test_channels_page_has_edit_and_smoke_controls(self) -> None:
        channels_js = (
            (WEB_ROOT / "channels-app.js").read_text(encoding="utf-8")
            + (WEB_ROOT / "features/channel-text.js").read_text(encoding="utf-8")
        )
        i18n_js = _read_i18n_sources()

        self.assertIn('buildEditableChannelCard', channels_js)
        self.assertIn('document.createElement("details")', channels_js)
        self.assertIn('summary.className = "channels-config-summary"', channels_js)
        self.assertIn('body.className = "channels-config-body"', channels_js)
        self.assertIn('/api/channels/definitions', channels_js)
        self.assertIn('/api/channels/config', channels_js)
        self.assertIn('/api/channels/${encodeURIComponent(channelName)}/smoke', channels_js)
        self.assertIn("buildChannelHints", channels_js)
        self.assertIn("buildLocalTestControls", channels_js)
        self.assertIn("buildVerificationSection", channels_js)
        self.assertIn("Telegram: adapter tests and historical maintainer smoke exist", channels_js)
        self.assertNotIn("real bot E2E verified", channels_js)
        self.assertIn("LINE / WhatsApp: planning entries only", channels_js)
        self.assertIn('requestJson("/api/sessions").catch(() => [])', channels_js)
        self.assertIn("buildSessionDatalist", channels_js)
        self.assertIn("sessionDatalistId", channels_js)
        self.assertIn("runLocalE2ETest", channels_js)
        self.assertIn("/local-test-message", channels_js)
        self.assertIn("POST /api/channels/discord/webhook", channels_js)
        self.assertIn("X-EchoBot-Discord-Secret", channels_js)
        self.assertIn("Native bot events require discord.py", channels_js)
        self.assertIn('i18n.t("channels.saveChanges")', channels_js)
        self.assertIn('i18n.t("channels.reload")', channels_js)
        self.assertIn('i18n.t("channels.smokeTest")', channels_js)
        self.assertIn("drop_pending_updates", channels_js)
        self.assertIn('{ name: "webhook_url", kind: "secret" }', channels_js)
        self.assertIn('name.startsWith("webhook_")', channels_js)

        self.assertIn('"channels.saveChanges"', i18n_js)
        self.assertIn('"channels.reload"', i18n_js)
        self.assertIn('"channels.smokeTest"', i18n_js)

    def test_channels_i18n_keys_cover_multiple_languages(self) -> None:
        i18n_js = _read_i18n_sources()
        required_keys = [
            "channels.fieldEnabled",
            "channels.fieldAllowFrom",
            "channels.fieldAllowFromPlaceholder",
            "channels.fieldMirrorToStage",
            "channels.fieldStageSessionName",
            "channels.fieldBotToken",
            "channels.fieldProxy",
            "channels.fieldReplyToMessage",
            "channels.fieldDropPendingUpdates",
            "channels.fieldWebhookSecret",
            "channels.fieldWebhookUrl",
            "channels.fieldChannelId",
            "channels.fieldApiId",
            "channels.fieldAppId",
            "channels.fieldApplicationId",
            "channels.fieldGuildId",
            "channels.localTestTitle",
            "channels.localTestHelp",
            "channels.localSender",
            "channels.localChat",
            "channels.localSession",
            "channels.localText",
            "channels.localTestRun",
            "channels.localTestRunning",
            "channels.localTestAccepted",
            "channels.localTestFailed",
            "channels.secretConfigured",
            "channels.secretNotConfigured",
            "channels.saveChanges",
            "channels.reload",
            "channels.smokeTest",
            "channels.saving",
            "channels.saved",
            "channels.saveFailed",
            "channels.smokeRunning",
            "channels.smokeStarted",
            "channels.smokeOk",
            "channels.smokeFailed",
            "channels.ok",
            "channels.fail",
            "channels.unknown",
            "channels.web",
            "channels.telegram",
            "channels.discord",
            "channels.line",
            "channels.whatsapp",
            "channels.qq",
        ]
        for key in required_keys:
            self.assertGreaterEqual(i18n_js.count(f'"{key}"'), 3)


if __name__ == "__main__":
    unittest.main()
