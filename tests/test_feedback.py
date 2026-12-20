"""No live GitHub calls: verify the shared API, privacy and lost-response boundary."""
import asyncio
import json
import sys
import time
from threading import Event
from unittest.mock import AsyncMock, Mock
from urllib.parse import parse_qs, urlsplit

import pytest

from amplifier_web import feedback
from amplifier_web.service import AppError, AppService
from amplifier_web.updates import UpdateManager

REAL_GITHUB_READINESS = feedback.github_readiness


def payload(**values):
    return {"requestId": "fixture-feedback-1", "title": "A useful idea", "body": "Please add this.",
            "category": "idea", "includeDiagnostics": False, **values}


async def settle(app):
    if app.tasks:
        await asyncio.gather(*list(app.tasks))


@pytest.fixture
def github(monkeypatch):
    create = AsyncMock(return_value=feedback.ISSUES_URL + "/42")
    monkeypatch.setattr(feedback, "create_issue", create)
    monkeypatch.setattr(feedback, "github_readiness", AsyncMock(return_value={"available": True, "reason": "ready"}))
    monkeypatch.setattr(feedback.shutil, "which", lambda _: "/fixture/gh")
    return create


async def test_ui_and_agent_share_durable_receipts_without_private_state(tmp_path, github, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "private-env-fixture")
    app = AppService(tmp_path, workspace=tmp_path)
    try:
        app.state["settings"]["secret"] = "private-settings-fixture"
        await app.dispatch("session.create", {"title": "private-chat-title"})
        app._session()["messages"].append({"id": "x", "role": "user", "text": "private-transcript-fixture"})
        await app.app_bridge("dispatch", {"action": "feedback.submit", "args": payload(), "id": "agent-command"}, app._session()["id"])
        await settle(app)
        assert app.state["feedback"]["requests"][0]["status"] == "submitted"
        title, body = github.call_args.args
        assert title == "A useful idea"
        assert "Please add this." in body and "Category: Feature idea" in body
        assert "amplifier-feedback:fixture-feedback-1" in body
        assert "App version:" not in body
        assert all(value not in body for value in (str(tmp_path), "private-env-fixture", "private-settings-fixture", "private-chat-title", "private-transcript-fixture"))
        await app.dispatch("feedback.submit", payload(), command_id="ui-retry")
        await settle(app)
        github.assert_awaited_once()
        assert "feedback.submit" in {item["name"] for item in app.get_actions()}
    finally:
        await app.close()
    reopened = AppService(tmp_path, workspace=tmp_path)
    try:
        await reopened.dispatch("feedback.submit", payload(), command_id="after-restart")
        await settle(reopened)
        github.assert_awaited_once()
        assert reopened.state["feedback"]["requests"][0]["url"].endswith("/42")
    finally:
        await reopened.close()


async def test_diagnostics_include_build_and_bounded_state(tmp_path, github):
    app = AppService(tmp_path, workspace=tmp_path)
    try:
        await app.dispatch("feedback.submit", payload(includeDiagnostics=True))
        await settle(app)
        facts = app.state["feedback"]["diagnostics"]
        assert set(facts) == {"appVersion", "osFamily", "pythonVersion", "packagedFrontendVersion", "packagedFrontendBuild"}
        body = github.call_args.args[1]
        assert "Reproduction diagnostics" in body
        assert json.loads(body.split("```json\n")[1].split("\n```")[0])["appVersion"] == facts["appVersion"]
    finally:
        await app.close()


@pytest.mark.parametrize('include', [False, True])
async def test_local_report_requires_no_gh_or_network_and_never_reads_drafts(tmp_path, monkeypatch, include):
    monkeypatch.setattr(feedback.shutil,'which',lambda _: None)
    monkeypatch.setattr(feedback,'github_api',AsyncMock(side_effect=AssertionError('network')))
    monkeypatch.setenv('OPENAI_API_KEY','private-env-local-report')
    app=AppService(tmp_path/'app',workspace=tmp_path)
    try:
        await app.dispatch('session.create',{'title':'private-conversation'})
        app._session()['messages'].append({'id':'private','role':'user','text':'private-chat-content'})
        app.state['view']['feedbackDraft']={'title':'private-draft','body':'never-read-this-draft'}
        request={'title':'A local report','body':'Exact user-supplied context.','category':'bug',
                 'includeDiagnostics':include,'destination':'none'}
        response=await app.dispatch('feedback.report',request)
        report=response['result']
        assert report['submitted'] is False and report['diagnosticsIncluded'] is include
        assert response['effects']==[] and not app.tasks
        assert report['content'].startswith('# A local report\n\nExact user-supplied context.')
        assert ('Reproduction diagnostics' in report['content']) is include
        assert all(value not in report['content'] for value in (
            str(tmp_path),'private-env-local-report','private-conversation','private-chat-content','private-draft','never-read-this-draft'))
        assert app.db.execute('SELECT count(*) FROM feedback_requests').fetchone()[0]==0
        assert app.state['view']['feedbackDraft']['body']=='never-read-this-draft'
        downloaded=await app.dispatch('feedback.report',{**request,'destination':'download'})
        assert downloaded['effects']==[{'type':'download','filename':'amplifier-feedback.md',
            'mime':'text/markdown','content':downloaded['result']['content']}]
        feedback.github_api.assert_not_awaited()
    finally:
        await app.close()


async def test_accepted_but_lost_github_response_never_reposts(tmp_path, github):
    github.side_effect = TimeoutError("credential-bearing private failure")
    app = AppService(tmp_path, workspace=tmp_path)
    try:
        await app.dispatch("feedback.submit", payload(), command_id="first")
        await settle(app)
        assert app.state["feedback"]["requests"][0]["status"] == "unknown"
        assert "credential-bearing" not in json.dumps(app.state)
        await app.dispatch("feedback.submit", payload(), command_id="second")
        await settle(app)
        github.assert_awaited_once()
        with pytest.raises(AppError, match="different text"):
            await app.dispatch("feedback.submit", payload(body="Changed draft"))
        github.assert_awaited_once()
    finally:
        await app.close()


async def test_interrupted_submission_and_exact_retry_remain_unknown(tmp_path, github):
    app = AppService(tmp_path, workspace=tmp_path)
    app.feedback.accept(payload())
    app._save()
    await app.close()
    app = AppService(tmp_path, workspace=tmp_path)
    try:
        assert app.state["feedback"]["requests"][0]["status"] == "unknown"
        await app.dispatch("feedback.submit", payload())
        await settle(app)
        github.assert_not_awaited()
    finally:
        await app.close()


async def test_missing_cli_reports_no_send_and_update_gate_prevents_start(tmp_path, monkeypatch):
    monkeypatch.setattr(feedback.shutil, "which", lambda _: None)
    app = AppService(tmp_path, workspace=tmp_path)
    try:
        app.state["updates"] = {"phase": "activating"}
        with pytest.raises(AppError, match="activating"):
            await app.dispatch("feedback.submit", payload())
        assert not app.state["feedback"]["requests"]
        app.state["updates"]["phase"] = "idle"
        await app.dispatch("feedback.submit", payload())
        assert UpdateManager(app).busy()
        await settle(app)
        result = app.state["feedback"]["requests"][0]
        assert result["status"] == "failed" and "Nothing was sent" in result["message"]
    finally:
        await app.close()


@pytest.mark.parametrize("change", [{"title": " "}, {"body": ""}, {"category": "arbitrary"}, {"requestId": "../invalid"}, {"includeDiagnostics": "yes"}, {"unexpected": "value"}])
async def test_typed_validation_rejects_invalid_requests(tmp_path, github, change):
    app = AppService(tmp_path, workspace=tmp_path)
    try:
        with pytest.raises(AppError):
            await app.dispatch("feedback.submit", payload(**change))
        github.assert_not_awaited()
    finally:
        await app.close()


async def test_github_boundary_uses_fixed_repo_structured_stdin_and_validates_url(monkeypatch):
    monkeypatch.setattr(feedback.subprocess, "CREATE_NO_WINDOW", 0x08000000, raising=False)
    class Child:
        returncode = 0
        async def communicate(self, raw):
            self.payload = json.loads(raw)
            return json.dumps({"html_url": feedback.ISSUES_URL + "/12"}).encode(), b""
    child = Child()
    spawn = AsyncMock(return_value=child)
    monkeypatch.setattr(feedback.shutil, "which", lambda _: "/fixture/gh")
    monkeypatch.setattr(feedback.asyncio, "create_subprocess_exec", spawn)
    title = "Literal `whoami` $(echo anything)"
    assert await feedback.create_issue(title, "Body\nline two") == feedback.ISSUES_URL + "/12"
    assert spawn.call_args.args == ("/fixture/gh", "api", "--hostname", "github.com", "--method", "POST", "repos/microsoft/amplifier-unified/issues", "--input", "-")
    assert spawn.call_args.kwargs["creationflags"] == 0x08000000
    assert child.payload == {"title": title, "body": "Body\nline two"}
    child.communicate = AsyncMock(return_value=(b'{"html_url":"https://other.example/issue"}', b""))
    with pytest.raises(ValueError, match="invalid issue receipt"):
        await feedback.create_issue("title", "body")


async def test_active_submission_survives_completed_history_limit_and_old_receipt_can_be_read(tmp_path):
    app = AppService(tmp_path, workspace=tmp_path)
    try:
        app.feedback.accept(payload(requestId="old-active-request"))
        for index in range(25):
            identity = f"completed-request-{index}"
            app.feedback.accept(payload(requestId=identity))
            await app.feedback.update(identity, status="submitted", url=feedback.ISSUES_URL + "/42")
        assert len(app.state["feedback"]["requests"]) == 21
        assert any(item["requestId"] == "old-active-request" for item in app.state["feedback"]["requests"])
        assert UpdateManager(app).busy()
        assert app.feedback.accept(payload(requestId="completed-request-0")) is False
        assert any(item["requestId"] == "completed-request-0" for item in app.state["feedback"]["requests"])
    finally:
        await app.close()


@pytest.mark.parametrize(("exit_code", "reason"), [(0, "ready"), (1, "gh-unauthenticated"), (2, "gh-error")])
async def test_readiness_is_bounded_quiet_and_closed_vocabulary(monkeypatch, exit_code, reason):
    child = type("Child", (), {})()
    child.returncode = exit_code
    child.wait = AsyncMock(return_value=exit_code)
    spawn = AsyncMock(return_value=child)
    monkeypatch.setattr(feedback.shutil, "which", lambda _: "/fixture/gh")
    monkeypatch.setattr(feedback.asyncio, "create_subprocess_exec", spawn)
    result = await feedback.github_readiness()
    assert result["reason"] == reason and result["available"] is (exit_code == 0)
    assert result["repository"] == feedback.REPOSITORY and result["checkedAt"] > 0
    assert result["newIssueBaseUrl"] == feedback.ISSUES_URL + "/new"
    assert spawn.call_args.args == ("/fixture/gh", "auth", "token", "--hostname", "github.com")
    options = spawn.call_args.kwargs
    assert all(options[name] == asyncio.subprocess.DEVNULL for name in ("stdin", "stdout", "stderr"))
    assert options["env"]["GH_PROMPT_DISABLED"] == "1"
    assert options["creationflags"] == getattr(feedback.subprocess, "CREATE_NO_WINDOW", 0)


@pytest.mark.parametrize("supported", [False, True], ids=["unsupported-token-command", "supported-token-command"])
async def test_readiness_local_token_probe_is_advisory_and_never_captures_output(tmp_path, monkeypatch, capfd, supported):
    script = tmp_path / "gh.py"
    script.write_text(
        "import sys\n"
        "if sys.argv[1:] != ['auth', 'token', '--hostname', 'github.com']:\n"
        "    sys.stderr.write('unknown flag or command')\n"
        "    sys.exit(1)\n"
        "print('PRIVATE-FAKE-TOKEN-MUST-NOT-BE-CAPTURED')\n"
        f"sys.exit({0 if supported else 1})\n", encoding="utf-8")
    original_spawn = asyncio.create_subprocess_exec

    async def spawn(*args, **kwargs):
        return await original_spawn(sys.executable, *args, **kwargs)

    monkeypatch.setattr(feedback.shutil, "which", lambda _: str(script))
    monkeypatch.setattr(feedback.asyncio, "create_subprocess_exec", spawn)
    result = await feedback.github_readiness()
    assert result["reason"] == ("ready" if supported else "gh-unauthenticated")
    if not supported:
        assert "You can still try sending" in result["message"]
    assert "PRIVATE-FAKE-TOKEN" not in json.dumps(result)
    output = capfd.readouterr()
    assert "PRIVATE-FAKE-TOKEN" not in output.out + output.err


async def test_readiness_deadline_includes_lookup_without_blocking_event_loop(monkeypatch):
    entered, release = Event(), Event()
    spawn = AsyncMock(side_effect=AssertionError("Never spawn after lookup deadline"))

    def lookup(_):
        entered.set()
        release.wait(2)
        return "/fixture/gh"

    monkeypatch.setattr(feedback.shutil, "which", lookup)
    monkeypatch.setattr(feedback.asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(feedback, "READINESS_TIMEOUT", .05)
    started = time.monotonic()
    task = asyncio.create_task(feedback.github_readiness())
    try:
        async with asyncio.timeout(1):
            while not entered.is_set():
                await asyncio.sleep(.001)
        result = await asyncio.wait_for(task, .5)
        assert result["reason"] == "gh-error"
        assert time.monotonic() - started < .5
        assert not release.is_set()
    finally:
        release.set()
        await task
    spawn.assert_not_awaited()


async def test_readiness_deadline_includes_process_creation(monkeypatch):
    async def spawn(*args, **kwargs):
        await asyncio.Event().wait()

    monkeypatch.setattr(feedback.shutil, "which", lambda _: "/fixture/gh")
    monkeypatch.setattr(feedback.asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(feedback, "READINESS_TIMEOUT", .05)
    result = await asyncio.wait_for(feedback.github_readiness(), .5)
    assert result["reason"] == "gh-error"


async def test_readiness_reaping_stays_within_overall_deadline(monkeypatch):
    child = type("Child", (), {})()
    child.returncode = None
    async def wait():
        await asyncio.Event().wait()

    child.wait = AsyncMock(side_effect=wait)
    child.kill = Mock()
    monkeypatch.setattr(feedback.shutil, "which", lambda _: "/fixture/gh")
    monkeypatch.setattr(feedback.asyncio, "create_subprocess_exec", AsyncMock(return_value=child))
    monkeypatch.setattr(feedback, "READINESS_TIMEOUT", .05)
    result = await asyncio.wait_for(feedback.github_readiness(), .5)
    assert result["reason"] == "gh-error"
    child.kill.assert_called_once()
    assert child.wait.await_count == 2


@pytest.mark.parametrize("failure", [FileNotFoundError, PermissionError])
async def test_readiness_spawn_failures_never_expose_exception_text(monkeypatch, failure):
    monkeypatch.setattr(feedback.shutil, "which", lambda _: "/fixture/gh")
    monkeypatch.setattr(feedback.asyncio, "create_subprocess_exec", AsyncMock(
        side_effect=failure("PRIVATE credential and host path")))
    result = await feedback.github_readiness()
    assert result["reason"] == ("gh-missing" if failure is FileNotFoundError else "gh-error")
    assert not result["available"] and "PRIVATE" not in json.dumps(result)


async def test_readiness_missing_cli_never_spawns(monkeypatch):
    spawn = AsyncMock(side_effect=AssertionError("No process"))
    monkeypatch.setattr(feedback.shutil, "which", lambda _: None)
    monkeypatch.setattr(feedback.asyncio, "create_subprocess_exec", spawn)
    assert (await feedback.github_readiness())["reason"] == "gh-missing"
    spawn.assert_not_awaited()


@pytest.mark.parametrize("cancel", [False, True])
async def test_readiness_timeout_or_cancel_kills_and_reaps_only_its_child(monkeypatch, cancel):
    entered = asyncio.Event()
    child = type("Child", (), {})()
    child.returncode = None
    async def wait():
        if child.returncode is not None:
            return child.returncode
        entered.set()
        await asyncio.Event().wait()
    def kill():
        child.returncode = -9
    child.wait = AsyncMock(side_effect=wait)
    child.kill = kill
    monkeypatch.setattr(feedback.shutil, "which", lambda _: "/fixture/gh")
    monkeypatch.setattr(feedback.asyncio, "create_subprocess_exec", AsyncMock(return_value=child))
    monkeypatch.setattr(feedback, "READINESS_TIMEOUT", .02)
    task = asyncio.create_task(feedback.github_readiness())
    await asyncio.wait_for(entered.wait(), 1)
    if cancel:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        result = await asyncio.wait_for(task, 1)
        assert result["reason"] == "gh-error" and not result["available"]
    assert child.returncode == -9 and child.wait.await_count == 2


def test_browser_handoff_encodes_all_text_and_valid_labels():
    title, body = "Unicode café 日本語 & # ?", "Reproduce:\n1. a+b = c & d #fragment? ☃"
    result = feedback.build_browser_issue_url(title, body, labels=["bug", "needs triage"])
    query = parse_qs(urlsplit(result["url"]).query)
    assert query == {"title": [title], "body": [body], "labels": ["bug,needs triage"]}
    assert urlsplit(result["url"]).fragment == ""
    assert result["fullBodyIncluded"] and not result["requiresClipboardPaste"]
    assert not result["bodyTruncated"] and not result["redacted"]
    assert "browser history" in result["disclosure"]
    assert "sign-in" in result["disclosure"] and result["repository"] == feedback.REPOSITORY


@pytest.mark.parametrize("body", ["x" * 9000, "界" * 1000, "&" * 3000], ids=["long-ascii", "unicode", "encoded"])
def test_browser_handoff_never_silently_truncates_oversized_or_encoded_body(body):
    original = body
    result = feedback.build_browser_issue_url("Preserved title", body)
    assert len(result["url"]) <= 7500
    query = parse_qs(urlsplit(result["url"]).query)
    assert query["title"] == ["Preserved title"]
    assert query["body"] == [feedback.PASTE_NOTE]
    assert result["bodyTruncated"] and result["requiresClipboardPaste"] and not result["fullBodyIncluded"]
    assert body == original


@pytest.mark.parametrize("options", [{"repo": "evil/repo?next=1"}, {"repo": "../repo"}, {"labels": ["bad,query"]}])
def test_browser_handoff_rejects_invalid_destination_or_labels(options):
    with pytest.raises(ValueError):
        feedback.build_browser_issue_url("title", "body", **options)


def test_browser_handoff_redacts_known_secrets_credentials_paths_and_private_urls(monkeypatch):
    monkeypatch.setenv("TEST_API_KEY", "known-private-fixture")
    body = ("known-private-fixture Bearer private-bearer-value api_key=private-value "
            "ghp_abcdefghijklmnop12345 /home/private/report.txt "
            "C:\\Users\\private\\report.txt https://private.example/path?token=hidden user@example.com")
    result = feedback.build_browser_issue_url("known-private-fixture", body)
    query = parse_qs(urlsplit(result["url"]).query)
    assert query["body"] == [feedback.PASTE_NOTE]
    assert result["redacted"] and not result["fullBodyIncluded"] and result["requiresClipboardPaste"]
    text = json.dumps(result)
    assert all(value not in text for value in (
        "known-private-fixture", "private-bearer-value", "private-value", "ghp_", "private.example",
        "/home/private", "user@example.com"))


@pytest.mark.parametrize("field", ["title", "body"])
@pytest.mark.parametrize("sensitive", ["Account 123456789012", "\ud800"], ids=["identifying-number", "lone-surrogate"])
async def test_sensitive_or_invalid_unicode_reports_keep_original_locally_but_omit_both_url_fields(tmp_path, field, sensitive):
    app = AppService(tmp_path, workspace=tmp_path)
    try:
        args = {"title": "Ordinary title", "body": "Ordinary body", "category": "bug", field: sensitive}
        result = (await app.dispatch("feedback.report", args))["result"]
        handoff = result["browserHandoff"]
        assert sensitive in result["content"]
        assert not handoff["fullBodyIncluded"] and handoff["requiresClipboardPaste"]
        query = parse_qs(urlsplit(handoff["url"]).query, keep_blank_values=True)
        assert query["title"] == [""]
        assert query["body"] == [feedback.PASTE_NOTE]
        assert "123456789012" not in handoff["url"]
        assert handoff["url"].encode("utf-8")
    finally:
        await app.close()


async def test_readiness_is_lazy_and_waits_without_holding_service_lock(tmp_path, monkeypatch):
    entered, release = asyncio.Event(), asyncio.Event()
    async def observe():
        entered.set()
        await release.wait()
        return {"available": True, "reason": "ready"}
    readiness = AsyncMock(side_effect=observe)
    monkeypatch.setattr(feedback, "github_readiness", readiness)
    app = AppService(tmp_path, workspace=tmp_path)
    try:
        app.browser_state()
        app.get_state()
        readiness.assert_not_awaited()
        before = app.state["revision"]
        task = asyncio.create_task(app.dispatch("feedback.readiness"))
        await asyncio.wait_for(entered.wait(), 1)
        async with asyncio.timeout(1):
            async with app.lock:
                assert not app.state["feedback"]["requests"]
        assert app.state["revision"] == before
        release.set()
        assert (await task)["result"] == {"available": True, "reason": "ready"}
        assert app.state["revision"] == before
    finally:
        release.set()
        await app.close()


async def test_preview_agent_and_ui_share_browser_contract_without_publishing_drafts(tmp_path, monkeypatch):
    app = AppService(tmp_path, workspace=tmp_path)
    try:
        await app.dispatch("session.create", {})
        preview_args = {key: value for key, value in payload(body="雪 & reproduction").items() if key != "requestId"}
        preview = (await app.dispatch("feedback.report", preview_args))["result"]
        agent = await app.app_bridge("dispatch", {"action": "feedback.report", "args": preview_args}, app._session()["id"])
        assert agent["result"] == preview
        assert preview["browserHandoff"]["fullBodyIncluded"]
        assert "雪 & reproduction" in parse_qs(urlsplit(preview["browserHandoff"]["url"]).query)["body"][0]
        assert "雪" not in json.dumps(app.state["feedback"], ensure_ascii=False)
        with_diagnostics = (await app.dispatch("feedback.report", {**preview_args, "includeDiagnostics": True}))["result"]
        assert "Reproduction diagnostics" in with_diagnostics["content"]
        assert not with_diagnostics["browserHandoff"]["fullBodyIncluded"]
        assert parse_qs(urlsplit(with_diagnostics["browserHandoff"]["url"]).query)["body"] == [feedback.PASTE_NOTE]
        assert not app.state["feedback"]["requests"]
    finally:
        await app.close()


async def test_missing_cli_preflight_preserves_private_report_and_draft_with_browser_fallback(tmp_path, monkeypatch):
    create = AsyncMock(side_effect=AssertionError("No write after failed preflight"))
    monkeypatch.setattr(feedback, "create_issue", create)
    monkeypatch.setattr(feedback, "github_readiness", AsyncMock(return_value={
        "available": False, "reason": "gh-missing", "message": "Direct submission unavailable."}))
    app = AppService(tmp_path, workspace=tmp_path)
    request = payload(body="Full private reproduction\n" + "雪" * 9000)
    try:
        app.clients.attach("author")
        app.clients.attach("other")
        with app.clients.bind("author"):
            draft = {"title": request["title"], "body": request["body"], "pending": request}
            await app.dispatch("view.update", {"patch": {"panel": "feedback", "feedbackDraft": draft}})
            await app.dispatch("feedback.submit", request)
            await settle(app)
            assert app.state["view"]["feedbackDraft"] == draft
            response = (await app.dispatch("feedback.submission", {"requestId": request["requestId"]}))["result"]
            assert response["status"] == "failed" and "Nothing was sent" in response["message"]
            assert request["body"] in response["report"]["content"]
            assert len(response["browserHandoff"]["url"]) <= 7500
            assert response["browserHandoff"]["requiresClipboardPaste"]
            assert response["browserHandoff"]["canSubmit"]
            assert "report" not in app.state["feedback"]["requests"][0]
            assert "Full private reproduction" not in json.dumps(app.state["feedback"])
        with app.clients.bind("other"), pytest.raises(AppError, match="unavailable"):
            await app.dispatch("feedback.submission", {"requestId": request["requestId"]})
        await app.dispatch("feedback.submit", request)  # Retained request is never replayed.
        await settle(app)
        create.assert_not_awaited()
    finally:
        await app.close()
    reopened = AppService(tmp_path, workspace=tmp_path)
    try:
        with reopened.clients.bind("author"):
            result = (await reopened.dispatch("feedback.submission", {"requestId": request["requestId"]}))["result"]
            assert request["body"] in result["report"]["content"]
            assert reopened.state["view"]["feedbackDraft"]["body"] == request["body"]
    finally:
        await reopened.close()


async def test_failed_short_report_handoff_and_success_delivery_receipt(tmp_path, github):
    app = AppService(tmp_path, workspace=tmp_path)
    try:
        app.clients.attach("author")
        app.clients.current.set("author")
        app.feedback.accept(payload())
        await asyncio.gather(app.feedback.send(payload()["requestId"]), app.feedback.send(payload()["requestId"]))
        github.assert_awaited_once()
        receipt = (await app.dispatch("feedback.submission", {"requestId": payload()["requestId"]}))["result"]
        assert receipt["status"] == "submitted"
        assert receipt["url"] == feedback.ISSUES_URL + "/42" and receipt["number"] == 42
        assert receipt["repository"] == feedback.REPOSITORY and receipt["submittedAt"] > 0
        assert "report" not in receipt
        failed = payload(requestId="short-failed-report", body="An exact short report.")
        app.feedback.accept(failed)
        await app.feedback.update(failed["requestId"], status="failed", message="Nothing was sent.")
        result = (await app.dispatch("feedback.submission", {"requestId": failed["requestId"]}))["result"]
        assert result["browserHandoff"]["fullBodyIncluded"]
        assert "An exact short report." in parse_qs(urlsplit(result["browserHandoff"]["url"]).query)["body"][0]
    finally:
        await app.close()


async def test_unknown_delivery_keeps_report_but_does_not_authorize_browser_resend(tmp_path, github):
    github.side_effect = TimeoutError("PRIVATE failure detail")
    app = AppService(tmp_path, workspace=tmp_path)
    try:
        await app.dispatch("session.create", {})
        caller = app._session()["id"]
        await app.app_bridge("dispatch", {"action": "feedback.submit", "args": payload()}, caller)
        await settle(app)
        result = (await app.app_bridge("dispatch", {"action": "feedback.submission",
            "args": {"requestId": payload()["requestId"]}}, caller))["result"]
        assert result["status"] == "unknown"
        assert not result["browserHandoff"]["canSubmit"]
        assert feedback.UNKNOWN in result["browserHandoff"]["disclosure"]
        assert payload()["body"] in result["report"]["content"]
        assert "PRIVATE failure" not in json.dumps(result)
        assert not result["browserHandoff"]["fullBodyIncluded"]
        assert result["browserHandoff"]["requiresClipboardPaste"]
        assert result["browserHandoff"]["url"] == feedback.ISSUES_URL
        assert result["report"]["browserHandoff"] == result["browserHandoff"]
        shared = app.state["feedback"]["requests"][0]
        assert shared["browserHandoff"]["url"] == feedback.ISSUES_URL
        assert shared["browserHandoff"]["canSubmit"] is False
        assert shared["browserHandoff"]["fullBodyIncluded"] is False
        assert feedback.UNKNOWN in shared["browserHandoff"]["disclosure"]
        assert "report" not in shared
        await app.dispatch("session.create", {})
        with pytest.raises(AppError, match="unavailable"):
            await app.app_bridge("dispatch", {"action": "feedback.submission",
                "args": {"requestId": payload()["requestId"]}}, app._session()["id"])
        with pytest.raises(AppError, match="unavailable"):
            await app.dispatch("feedback.submission", {"requestId": payload()["requestId"]})
    finally:
        await app.close()


async def test_older_gh_unauthenticated_advisory_still_attempts_and_completes_issue_creation(tmp_path, monkeypatch):
    probe = Mock(returncode=1, wait=AsyncMock(return_value=1))
    issue = Mock(returncode=0, communicate=AsyncMock(return_value=(
        json.dumps({"html_url": feedback.ISSUES_URL + "/42"}).encode(), b"")))
    spawn = AsyncMock(side_effect=[probe, issue])
    monkeypatch.setattr(feedback.shutil, "which", lambda _: "/fixture/gh")
    monkeypatch.setattr(feedback.asyncio, "create_subprocess_exec", spawn)
    readiness = AsyncMock(wraps=REAL_GITHUB_READINESS)
    monkeypatch.setattr(feedback, "github_readiness", readiness)
    app = AppService(tmp_path, workspace=tmp_path)
    try:
        await app.dispatch("feedback.submit", payload())
        await settle(app)
        readiness.assert_awaited_once()
        assert spawn.await_count == 2
        assert spawn.await_args_list[0].args[1:3] == ("auth", "token")
        assert spawn.await_args_list[1].args[1] == "api"
        issue.communicate.assert_awaited_once()
        assert json.loads(issue.communicate.await_args.args[0])["title"] == payload()["title"]
        receipt = app.state["feedback"]["requests"][0]
        assert receipt["status"] == "submitted" and receipt["url"] == feedback.ISSUES_URL + "/42"
    finally:
        await app.close()


@pytest.mark.parametrize("exit_code", [1, 2, 4, 5])
async def test_cli_exit_four_is_definitively_unsent_but_other_errors_remain_unknown(tmp_path, monkeypatch, exit_code):
    child = Mock(returncode=exit_code, communicate=AsyncMock(return_value=(
        b"PRIVATE auth output", b"PRIVATE credential-bearing stderr")))
    spawn = AsyncMock(return_value=child)
    monkeypatch.setattr(feedback.shutil, "which", lambda _: "/fixture/gh")
    monkeypatch.setattr(feedback.asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(feedback, "github_readiness", AsyncMock(return_value={
        "available": False, "reason": "gh-unauthenticated", "message": "Advisory sign-in observation."}))
    app = AppService(tmp_path, workspace=tmp_path)
    try:
        app.clients.attach("author")
        with app.clients.bind("author"):
            request = payload(body="An exact preserved report.\nSecond line.")
            draft = {"title": request["title"], "body": request["body"], "pending": request}
            await app.dispatch("view.update", {"patch": {"panel": "feedback", "feedbackDraft": draft}})
            await app.dispatch("feedback.submit", request)
            await settle(app)
            response = (await app.dispatch("feedback.submission", {"requestId": request["requestId"]}))["result"]
            failed = exit_code == 4
            assert response["status"] == ("failed" if failed else "unknown")
            assert response["browserHandoff"]["canSubmit"] is failed
            assert request["body"] in response["report"]["content"]
            assert app.state["view"]["feedbackDraft"] == draft
            if failed:
                assert response["message"] == "Direct submission needs GitHub sign-in on this computer. Nothing was sent."
                assert response["browserHandoff"]["fullBodyIncluded"]
                assert request["body"] in parse_qs(urlsplit(response["browserHandoff"]["url"]).query)["body"][0]
            else:
                assert response["browserHandoff"]["url"] == feedback.ISSUES_URL
            assert "PRIVATE" not in json.dumps(response)
            shared = app.state["feedback"]["requests"][0]
            assert shared["status"] == response["status"]
            assert shared["browserHandoff"]["canSubmit"] is failed
            assert "report" not in shared
            assert not UpdateManager(app).busy()
            await app.dispatch("feedback.submit", request)
            await settle(app)
            spawn.assert_awaited_once()
    finally:
        await app.close()


@pytest.mark.parametrize("timeout", [False, True], ids=["probe-error", "probe-timeout"])
async def test_indeterminate_preflight_does_not_block_actual_submission(tmp_path, monkeypatch, github, timeout):
    if timeout:
        # Run the actual bounded readiness implementation through a timed-out
        # executable lookup, rather than returning a fabricated timeout receipt.
        release = Event()

        def lookup(_):
            release.wait(1)
            return "/fixture/gh"

        monkeypatch.setattr(feedback.shutil, "which", lookup)
        monkeypatch.setattr(feedback, "github_readiness", REAL_GITHUB_READINESS)
        monkeypatch.setattr(feedback, "READINESS_TIMEOUT", .02)
    else:
        monkeypatch.setattr(feedback, "github_readiness", AsyncMock(return_value={
            "available": False, "reason": "gh-error", "message": "Check unavailable."}))
    app = AppService(tmp_path, workspace=tmp_path)
    try:
        await app.dispatch("feedback.submit", payload())
        await settle(app)
        github.assert_awaited_once()
        assert app.state["feedback"]["requests"][0]["status"] == "submitted"
    finally:
        if timeout:
            release.set()
        await app.close()


async def test_unexpected_preflight_exception_settles_failed_and_preserves_report(tmp_path, github, monkeypatch):
    monkeypatch.setattr(feedback, "github_readiness", AsyncMock(side_effect=ValueError("PRIVATE preflight failure")))
    app = AppService(tmp_path, workspace=tmp_path)
    try:
        app.clients.attach("author")
        with app.clients.bind("author"):
            await app.dispatch("feedback.submit", payload())
            await settle(app)
            result = (await app.dispatch("feedback.submission", {"requestId": payload()["requestId"]}))["result"]
            assert result["status"] == "failed" and "Nothing was sent" in result["message"]
            assert payload()["body"] in result["report"]["content"]
            assert result["browserHandoff"]["canSubmit"]
            assert not UpdateManager(app).busy()
            assert "PRIVATE preflight failure" not in json.dumps(result)
        github.assert_not_awaited()
    finally:
        await app.close()


@pytest.mark.parametrize("owner", [None, {}, {"clientId": None}, {"clientId": ""}, {"sessionId": None}, {"sessionId": ""}])
async def test_headerless_callers_have_no_shared_private_submission_owner(tmp_path, owner):
    app = AppService(tmp_path, workspace=tmp_path)
    try:
        app.feedback.accept(payload())
        await app.feedback.update(payload()["requestId"], status="failed")
        args = json.loads(app.db.execute("SELECT payload FROM feedback_requests").fetchone()[0])
        args["_feedbackOwner"] = owner
        app.db.execute("UPDATE feedback_requests SET payload=?", (json.dumps(args),))
        for _ in range(2):
            with pytest.raises(AppError) as error:
                await app.dispatch("feedback.submission", {"requestId": payload()["requestId"]})
            assert error.value.status == 404
    finally:
        await app.close()


@pytest.mark.parametrize("status", ["queued", "sending", "failed", "unknown"])
async def test_resumed_client_transfers_private_submission_custody_durably(tmp_path, status):
    request = payload(body="Preserved private report")
    app = AppService(tmp_path, workspace=tmp_path)
    try:
        app.clients.attach("author")
        with app.clients.bind("author"):
            app.state["view"]["feedbackDraft"] = {"body": request["body"], "pending": request}
            app.feedback.accept(request)
            await app.feedback.update(request["requestId"], status=status)
        app.clients.attach("unrelated")
        app.clients.attach("resumed", resume="author")
        with app.clients.bind("resumed"):
            assert app.state["view"]["feedbackDraft"]["body"] == request["body"]
            result = (await app.dispatch("feedback.submission", {"requestId": request["requestId"]}))["result"]
            assert result["status"] == status
            if status in {"failed", "unknown"}:
                assert request["body"] in result["report"]["content"]
        for client in ("author", "unrelated"):
            with app.clients.bind(client), pytest.raises(AppError) as error:
                await app.dispatch("feedback.submission", {"requestId": request["requestId"]})
            assert error.value.status == 404
        app._save()
    finally:
        await app.close()
    reopened = AppService(tmp_path, workspace=tmp_path)
    try:
        with reopened.clients.bind("resumed"):
            result = (await reopened.dispatch("feedback.submission", {"requestId": request["requestId"]}))["result"]
            assert request["body"] in result["report"]["content"]
        with reopened.clients.bind("unrelated"), pytest.raises(AppError) as error:
            await reopened.dispatch("feedback.submission", {"requestId": request["requestId"]})
        assert error.value.status == 404
    finally:
        await reopened.close()


async def test_readiness_and_preview_use_same_http_and_agent_actions(authenticated_client, tmp_path, monkeypatch):
    from test_service import Runtime

    from amplifier_web.server import create_app
    monkeypatch.setattr(feedback.shutil, "which", lambda _: None)
    server = await create_app(tmp_path, preload_providers=False, workspace=tmp_path,
                              runtime=Runtime(), voice=False, background_updates=False)
    app = server["service"]
    await app.history.close()
    await app.event_log_view.close()
    client = await authenticated_client(server)
    app.clients.attach("browser-owner")
    headers = {"X-Amplifier-Client": "browser-owner"}
    response = await client.post("/api/actions", headers=headers, json={"action": "feedback.readiness", "args": {}})
    assert response.status == 200
    assert (await response.json())["result"]["reason"] == "gh-missing"
    args = {"title": "Browser report", "body": "Exact & short", "category": "bug"}
    response = await client.post("/api/actions", headers=headers, json={"action": "feedback.report", "args": args})
    assert response.status == 200
    report = (await response.json())["result"]
    assert report["browserHandoff"]["fullBodyIncluded"] and not report["submitted"]
    response = await client.post("/api/actions", headers=headers, json={"action": "feedback.submit", "args": payload()})
    assert response.status == 200
    await settle(app)
    response = await client.post("/api/actions", headers=headers, json={"action": "feedback.submission",
        "args": {"requestId": payload()["requestId"]}})
    assert response.status == 200
    failed = (await response.json())["result"]
    assert failed["status"] == "failed" and failed["browserHandoff"]["fullBodyIncluded"]
    assert payload()["body"] in failed["report"]["content"]
    response = await client.post("/api/clients/attach", json={
        "clientId": "browser-resumed", "resumeClientId": "browser-owner", "includeState": False})
    assert response.status == 200
    assert (await response.json())["resumedClientId"] == "browser-owner"
    response = await client.post("/api/actions", headers={"X-Amplifier-Client": "browser-resumed"}, json={
        "action": "feedback.submission", "args": {"requestId": payload()["requestId"]}})
    assert response.status == 200
    assert payload()["body"] in (await response.json())["result"]["report"]["content"]
    for headers in ({}, {"X-Amplifier-Client": "browser-owner"}):
        response = await client.post("/api/actions", headers=headers, json={
            "action": "feedback.submission", "args": {"requestId": payload()["requestId"]}})
        assert response.status == 404
    # Headerless submit remains compatible, but cannot mint a shared owner.
    anonymous = payload(requestId="headerless-feedback")
    response = await client.post("/api/actions", json={"action": "feedback.submit", "args": anonymous})
    assert response.status == 200
    await settle(app)
    for _ in range(2):
        response = await client.post("/api/actions", json={
            "action": "feedback.submission", "args": {"requestId": anonymous["requestId"]}})
        assert response.status == 404
    await app.dispatch("session.create", {})
    agent = await app.app_bridge("dispatch", {"action": "feedback.readiness", "args": {}}, app._session()["id"])
    assert agent["result"]["reason"] == "gh-missing"
    assert {"feedback.readiness", "feedback.report", "feedback.submission"} <= {item["name"] for item in app.get_actions()}
