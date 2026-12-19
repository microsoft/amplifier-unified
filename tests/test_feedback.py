"""No live GitHub calls: verify the shared API, privacy and lost-response boundary."""
import asyncio
import json
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit

import pytest

from amplifier_web import feedback
from amplifier_web.service import AppError, AppService
from amplifier_web.updates import UpdateManager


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
    assert spawn.call_args.args == ("/fixture/gh", "auth", "status", "--hostname", "github.com", "--active")
    options = spawn.call_args.kwargs
    assert all(options[name] == asyncio.subprocess.DEVNULL for name in ("stdin", "stdout", "stderr"))
    assert options["env"]["GH_PROMPT_DISABLED"] == "1"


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


@pytest.mark.parametrize("reason", ["gh-missing", "gh-unauthenticated", "gh-error"])
async def test_preflight_failure_preserves_private_report_and_draft_with_browser_fallback(tmp_path, monkeypatch, reason):
    create = AsyncMock(side_effect=AssertionError("No write after failed preflight"))
    monkeypatch.setattr(feedback, "create_issue", create)
    monkeypatch.setattr(feedback, "github_readiness", AsyncMock(return_value={
        "available": False, "reason": reason, "message": "Direct submission unavailable."}))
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
        await app.dispatch("session.create", {})
        with pytest.raises(AppError, match="unavailable"):
            await app.app_bridge("dispatch", {"action": "feedback.submission",
                "args": {"requestId": payload()["requestId"]}}, app._session()["id"])
        with pytest.raises(AppError, match="unavailable"):
            await app.dispatch("feedback.submission", {"requestId": payload()["requestId"]})
    finally:
        await app.close()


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
    await app.dispatch("session.create", {})
    agent = await app.app_bridge("dispatch", {"action": "feedback.readiness", "args": {}}, app._session()["id"])
    assert agent["result"]["reason"] == "gh-missing"
    assert {"feedback.readiness", "feedback.report", "feedback.submission"} <= {item["name"] for item in app.get_actions()}
