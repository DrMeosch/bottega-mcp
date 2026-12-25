"""Jobs: every tool call is a job that outlives its request, can be checked, listed, cancelled and deleted,
and a video the model already makes is finished after a restart of the server."""

from __future__ import annotations

import base64
import contextlib
import json
import os
import re
import socket
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from pathlib import Path
from typing import Any
from urllib.parse import quote

import anyio
import httpx2
import psycopg
import pytest
from psycopg.conninfo import conninfo_to_dict
from starlette.responses import JSONResponse

from bottega_mcp import app as app_module
from bottega_mcp import db, images, jobs
from bottega_mcp.app import create_app
from bottega_mcp.db import UNAVAILABLE, Database, StartupError
from bottega_mcp.jobs import JobRunner
from bottega_mcp.openwebui import OpenWebUI
from bottega_mcp.store import StoreWriteError
from tests import stubs
from tests.mcp_client import McpClient, ToolResult
from tests.stubs import ALICE_FILE, ALICE_TOKEN, BOB_TOKEN, TEST_GATEWAY_KEY, Behaviour

PUBLIC_URL = "https://media.example.org"
JOB_ID = re.compile(r"\bjob_[A-Za-z0-9_-]{22}\b")
VIDEO_HANDLE = re.compile(r"\bvid_[0-9a-f]{10}\b")


@pytest.fixture
def started(stack):
    return stack.start(public_url=PUBLIC_URL)


@pytest.fixture
def alice(started):
    return connect(started, ALICE_TOKEN, chat_id="chat-1")


@pytest.fixture
def bob(started):
    return connect(started, BOB_TOKEN)


def connect(stack, token: str, chat_id: str | None = None) -> McpClient:
    client = stack.client(token, chat_id=chat_id)
    client.initialize()
    return client


def job_of(result: ToolResult) -> str:
    match = JOB_ID.search(result.text)
    assert match, result.text
    return match.group(0)


def error_of(result: ToolResult) -> str:
    """The message of a tool error, without the SDK's "Error executing tool" prefix."""
    assert result.is_error, result.text
    return re.sub(r"^Error executing tool \w+: ", "", result.text)


def listed(client: McpClient, tool: str, **arguments: Any) -> dict[str, Any]:
    result = client.call(tool, **arguments)
    assert not result.is_error, result.text
    return json.loads(result.text)


def query(stack, sql: str, *params: object) -> list[tuple[Any, ...]]:
    with psycopg.connect(stack.database_url, autocommit=True) as connection:
        cursor = connection.execute(sql, params)
        return cursor.fetchall() if cursor.description else []


def job_row(stack, job_id: str) -> dict[str, Any]:
    with psycopg.connect(stack.database_url) as connection:
        cursor = connection.execute("SELECT * FROM job WHERE id = %s", (job_id,))
        row = cursor.fetchone()
        assert row is not None, job_id
        return dict(zip([column.name for column in cursor.description or []], row, strict=True))


def eventually[T](check: Callable[[], T], seconds: float = 15) -> T:
    deadline = time.monotonic() + seconds
    while True:
        value = check()
        if value:
            return value
        if time.monotonic() > deadline:
            raise AssertionError(f"not within {seconds} seconds: {value!r}")
        time.sleep(0.05)


def ended_row(stack, job_id: str, seconds: float = 20.0) -> dict[str, Any]:
    """The job's row once it says that the job ended: the server answers with the end before it is written."""
    deadline = time.monotonic() + seconds
    while (row := job_row(stack, job_id))["state"] == "running":
        assert time.monotonic() < deadline, f"the end of job {job_id} was not written"
        time.sleep(0.02)
    return row


def video_started(stack, job_id: str) -> str:
    """Wait until the job recorded the gateway's video id, and return it."""
    return eventually(lambda: job_row(stack, job_id)["gateway_video_id"])


# --- waiting and answering ----------------------------------------------------------------------------------


def test_a_call_answers_with_its_result_and_is_recorded_as_a_job(started, alice):
    result = alice.call("generate_image", prompt="a lighthouse at dusk")
    assert not result.is_error, result.text
    assert len(result.images) == 1
    page = listed(alice, "list_jobs")
    assert page["next_before"] is None
    [item] = page["jobs"]
    assert JOB_ID.fullmatch(item["job_id"])
    assert item["tool"] == "generate_image"
    assert item["state"] == "succeeded"
    assert item["result"] == result.handle
    assert item["prompt"] == "a lighthouse at dusk"
    assert item["chat_id"] == "chat-1"
    assert item["finished_at"] >= item["created_at"]


def test_background_answers_with_a_job_id_and_check_job_with_the_same_result(started, alice):
    direct = alice.call("generate_image", prompt="a red kite", aspect="16:9")
    started_job = alice.call("generate_image", prompt="a red kite", aspect="16:9", background=True)
    assert not started_job.is_error, started_job.text
    assert not started_job.images
    job_id = job_of(started_job)
    assert "check_job" in started_job.text

    checked = alice.call("check_job", job_id=job_id, wait_seconds=30)
    assert not checked.is_error, checked.text
    assert checked.content[0]["text"] == f"Job {job_id} (generate_image) succeeded."
    # Then what the call itself answers: the picture, and the line with its handle.
    assert [item["type"] for item in checked.content[1:]] == [item["type"] for item in direct.content]
    assert checked.image_size() == direct.image_size()
    assert checked.handle != direct.handle
    assert checked.content[-1]["text"] == direct.content[-1]["text"].replace(direct.handle, checked.handle)
    # A result made in the background is `last` like any other.
    edited = alice.call("edit_image", prompt="add a moon", image="last")
    assert not edited.is_error, edited.text
    [(arguments,)] = query(started, "SELECT arguments FROM job WHERE tool = 'edit_image'")
    assert arguments["image"] == checked.handle


def test_a_call_longer_than_the_job_wait_answers_with_its_job_id(stack):
    started = stack.start(job_wait_seconds=0)
    started.gateway.behaviours["model-default"] = Behaviour(delay=1)
    alice = connect(started, ALICE_TOKEN)
    result = alice.call("generate_image", prompt="a slow lighthouse")
    assert not result.is_error, result.text
    assert not result.images
    job_id = job_of(result)
    assert "still running" in result.text
    assert "check_job" in result.text

    early = alice.call("check_job", job_id=job_id, wait_seconds=0)
    assert not early.is_error, early.text
    assert early.text == f"Job {job_id} (generate_image) running. Check again in a minute."
    done = alice.call("check_job", job_id=job_id, wait_seconds=30)
    assert not done.is_error, done.text
    assert len(done.images) == 1


def test_a_failed_job_reports_its_error_through_check_job(started, alice):
    for model in ("model-default", "model-fallback"):
        started.gateway.behaviours[model] = Behaviour(mode="http", status=500)
    direct = alice.call("generate_image", prompt="a lighthouse")
    assert direct.is_error

    job_id = job_of(alice.call("generate_image", prompt="a lighthouse", background=True))
    checked = alice.call("check_job", job_id=job_id, wait_seconds=30)
    assert error_of(checked) == f"Job {job_id} (generate_image) failed: {error_of(direct)}"
    ended_row(started, job_id)
    [failed, _] = listed(alice, "list_jobs", state="failed")["jobs"]
    assert failed["job_id"] == job_id
    assert failed["error"] == error_of(direct)
    assert "result" not in failed


def test_a_call_that_is_refused_before_it_starts_is_no_job(started, alice):
    result = alice.call("edit_image", prompt="add a moon", image="last")
    assert result.is_error
    assert listed(alice, "list_jobs")["jobs"] == []


def test_a_job_records_its_arguments_without_image_bytes_or_tokens(started, alice):
    first = alice.call("generate_image", prompt="a boat")
    result = alice.call(
        "edit_image",
        prompt="make it blue",
        image=f"/api/v1/files/{ALICE_FILE}/content",
        reference_images=["last"],
    )
    assert not result.is_error, result.text
    [(arguments,)] = query(started, "SELECT arguments FROM job WHERE tool = 'edit_image'")
    assert arguments == {
        "prompt": "make it blue",
        "image": f"file:{ALICE_FILE}",
        "reference_images": [first.handle],
    }
    assert ALICE_TOKEN not in json.dumps(arguments)


def test_the_cost_the_gateway_reports_is_recorded(started, alice):
    started.gateway.behaviours["model-default"] = Behaviour(cost="0.04")
    started.gateway.behaviours["video-default"] = Behaviour(cost="0.5")
    image = alice.call("generate_image", prompt="a lighthouse")
    plain = alice.call("generate_image", prompt="a lighthouse", quality="high")
    video = alice.call("generate_video", prompt="waves")
    assert not video.is_error, video.text
    costs = dict(query(started, "SELECT handle, cost FROM result"))
    video_handle = VIDEO_HANDLE.search(video.text)
    assert video_handle
    assert costs == {image.handle: Decimal("0.04"), plain.handle: None, video_handle.group(0): Decimal("0.5")}


# --- jobs are the user's own --------------------------------------------------------------------------------


def test_jobs_are_private_to_their_user(started, alice, bob):
    job_id = job_of(alice.call("generate_image", prompt="a lighthouse", background=True))
    assert not alice.call("check_job", job_id=job_id, wait_seconds=30).is_error

    for tool, arguments in (
        ("check_job", {"job_id": job_id}),
        ("cancel_job", {"job_id": job_id}),
    ):
        result = bob.call(tool, **arguments)
        assert error_of(result) == f"You have no job {job_id}: the id is wrong, or the job was deleted."
    assert bob.call("delete_jobs", job_ids=[job_id]).text == "Deleted 0 jobs."
    assert listed(bob, "list_jobs")["jobs"] == []
    assert listed(bob, "list_results")["results"] == []
    assert [item["job_id"] for item in listed(alice, "list_jobs")["jobs"]] == [job_id]


@pytest.mark.parametrize("tool", ["check_job", "cancel_job"])
def test_a_malformed_job_id_is_explained(started, alice, tool):
    result = alice.call(tool, job_id="img_0123456789")
    assert "is not a job id" in error_of(result)


# --- cancelling ---------------------------------------------------------------------------------------------


def test_cancelling_a_video_the_model_already_makes(started, alice):
    started.gateway.behaviours["video-default"] = Behaviour(seconds=60)
    job_id = job_of(alice.call("generate_video", prompt="waves", background=True))
    video_started(started, job_id)

    cancelled = alice.call("cancel_job", job_id=job_id)
    assert not cancelled.is_error, cancelled.text
    assert cancelled.text == (
        f"Cancelled job {job_id} (generate_video). "
        "The model had already started the video, so it may still be billed."
    )
    checked = alice.call("check_job", job_id=job_id)
    assert checked.text == f"Job {job_id} (generate_video) cancelled."
    polls = len(started.gateway.video_calls("status"))
    time.sleep(0.3)
    assert len(started.gateway.video_calls("status")) == polls
    assert len(started.gateway.video_calls("create")) == 1
    again = alice.call("cancel_job", job_id=job_id)
    assert again.text == f"Job {job_id} (generate_video) had already ended: cancelled. Nothing was cancelled."
    assert listed(alice, "list_results")["results"] == []


def test_cancelling_an_image_call(started, alice):
    started.gateway.behaviours["model-default"] = Behaviour(delay=30)
    job_id = job_of(alice.call("generate_image", prompt="a lighthouse", background=True))
    eventually(lambda: started.gateway.calls("/v1/images/generations"))
    cancelled = alice.call("cancel_job", job_id=job_id)
    assert cancelled.text == f"Cancelled job {job_id} (generate_image)."
    assert job_row(started, job_id)["state"] == "cancelled"


# --- listing and deleting -----------------------------------------------------------------------------------


def test_list_jobs_pages_newest_first_and_filters_by_state(started, alice):
    ids = [job_of(alice.call("generate_image", prompt=f"picture {n}", background=True)) for n in range(5)]
    for job_id in ids:
        assert not alice.call("check_job", job_id=job_id, wait_seconds=30).is_error

    seen: list[str] = []
    before = None
    while True:
        page = listed(alice, "list_jobs", limit=2, **({"before": before} if before else {}))
        seen += [item["job_id"] for item in page["jobs"]]
        before = page["next_before"]
        if before is None:
            break
    assert seen == ids[::-1]
    assert len(listed(alice, "list_jobs", state="succeeded", limit=100)["jobs"]) == 5
    assert listed(alice, "list_jobs", state="running")["jobs"] == []


def test_delete_jobs_by_id_and_by_age_keeps_running_jobs(started, alice):
    done = [job_of(alice.call("generate_image", prompt=f"picture {n}", background=True)) for n in range(3)]
    for job_id in done:
        alice.call("check_job", job_id=job_id, wait_seconds=30)
        ended_row(started, job_id)
    started.gateway.behaviours["model-default"] = Behaviour(delay=30)
    running = job_of(alice.call("generate_image", prompt="slow", background=True))

    result = alice.call("delete_jobs", job_ids=[done[0], running])
    assert result.text == f"Deleted 1 job. Still running, so kept (cancel them first): {running}."
    assert alice.call("check_job", job_id=done[0]).is_error

    # Finished an hour ago or earlier: none of them.
    assert alice.call("delete_jobs", finished_older_than_hours=1).text == "Deleted 0 jobs."
    assert alice.call("delete_jobs", finished_older_than_hours=0).text == "Deleted 2 jobs."
    assert [item["job_id"] for item in listed(alice, "list_jobs")["jobs"]] == [running]
    # The results stay: deleting a job deletes only its record.
    assert len(listed(alice, "list_results")["results"]) == 3
    assert alice.call("delete_jobs").is_error
    alice.call("cancel_job", job_id=running)


# --- list_results -------------------------------------------------------------------------------------------


def test_list_results_shows_earlier_images_and_videos(started, alice, bob):
    long_prompt = "a lighthouse " * 40
    image = alice.call("generate_image", prompt=long_prompt)
    video = alice.call("generate_video", prompt="waves")
    assert not video.is_error, video.text
    bob.call("generate_image", prompt="bob's picture")

    items = listed(alice, "list_results")["results"]
    assert [item["kind"] for item in items] == ["video", "image"]
    newest, oldest = items
    assert newest["handle"] == VIDEO_HANDLE.search(video.text).group(0)  # type: ignore[union-attr]
    assert newest["prompt"] == "waves"
    assert newest["model"] == "video-default"
    assert oldest["handle"] == image.handle
    assert oldest["model"] == "model-default"
    assert oldest["prompt"].endswith("...")
    assert long_prompt.startswith(oldest["prompt"].removesuffix("..."))
    assert len(oldest["prompt"]) < len(long_prompt)
    for item in items:
        assert item["expired"] is False
        assert item["created_at"] < item["expires_at"]
        path = item["link"].removeprefix(PUBLIC_URL)
        assert path.startswith(f"/images/{item['handle']}?")
        assert httpx2.get(started.url + path).status_code == 200

    assert [item["kind"] for item in listed(alice, "list_results", kind="image")["results"]] == ["image"]
    first = listed(alice, "list_results", limit=1)
    assert first["next_before"] == newest["handle"]
    rest = listed(alice, "list_results", limit=1, before=first["next_before"])
    assert [item["handle"] for item in rest["results"]] == [image.handle]
    assert listed(alice, "list_results", before=image.handle)["results"] == []


def test_list_results_keeps_expired_results_without_a_link(stack):
    started = stack.start(public_url=PUBLIC_URL, store_ttl_seconds=1)
    alice = connect(started, ALICE_TOKEN)
    image = alice.call("generate_image", prompt="a lighthouse")
    time.sleep(1.2)
    [item] = listed(alice, "list_results")["results"]
    assert item["handle"] == image.handle
    assert item["expired"] is True
    assert "link" not in item
    gone = alice.call("edit_image", prompt="add a moon", image=image.handle)
    assert gone.is_error


def test_list_results_without_a_public_url_has_no_links(stack):
    started = stack.start()
    alice = connect(started, ALICE_TOKEN)
    alice.call("generate_image", prompt="a lighthouse")
    [item] = listed(alice, "list_results")["results"]
    assert "link" not in item
    assert item["expired"] is False


# --- a client that goes away, a restart ---------------------------------------------------------------------


def test_a_client_that_goes_away_does_not_stop_its_call(started):
    started.gateway.behaviours["model-default"] = Behaviour(delay=2)
    impatient = McpClient(started.url, token=ALICE_TOKEN, timeout=0.5)
    try:
        with pytest.raises(httpx2.TimeoutException):
            impatient.call("generate_image", prompt="a lighthouse")
    finally:
        impatient.close()

    alice = connect(started, ALICE_TOKEN)
    [running] = listed(alice, "list_jobs", state="running")["jobs"]
    checked = alice.call("check_job", job_id=running["job_id"], wait_seconds=30)
    assert not checked.is_error, checked.text
    assert len(checked.images) == 1
    assert [item["handle"] for item in listed(alice, "list_results")["results"]] == [checked.handle]


def test_a_video_running_at_a_restart_is_finished_by_the_next_start(started, alice):
    started.gateway.behaviours["video-default"] = Behaviour(seconds=2)
    job_id = job_of(alice.call("generate_video", prompt="waves", background=True))
    video_id = video_started(started, job_id)

    begun = time.monotonic()
    started.stop()
    # It did not wait for the video: the next start finishes it.
    assert time.monotonic() - begun < started.settings.shutdown_grace_seconds  # type: ignore[union-attr]
    row = job_row(started, job_id)
    assert row["state"] == "running"
    assert row["gateway_video_id"] == video_id
    assert row["gateway_model"] == "video-default"
    assert row["gateway_attempt"] == 1

    started.start(public_url=PUBLIC_URL)
    alice = connect(started, ALICE_TOKEN, chat_id="chat-1")
    checked = alice.call("check_job", job_id=job_id, wait_seconds=30)
    assert not checked.is_error, checked.text
    assert checked.content[0]["text"] == f"Job {job_id} (generate_video) succeeded."
    handle = VIDEO_HANDLE.search(checked.text)
    assert handle
    assert f"{PUBLIC_URL}/images/{handle.group(0)}?" in checked.text
    # Never made twice.
    assert len(started.gateway.video_calls("create")) == 1
    assert {call["video_id"] for call in started.gateway.video_calls("content")} == {video_id}
    [result] = listed(alice, "list_results")["results"]
    assert result["handle"] == handle.group(0)
    assert result["prompt"] == "waves"
    assert query(started, "SELECT job_id, chat_id FROM result") == [(job_id, "chat-1")]


def test_a_call_ending_within_the_shutdown_grace_is_kept(stack):
    started = stack.start(shutdown_grace_seconds=10)
    started.gateway.behaviours["model-default"] = Behaviour(delay=1)
    alice = connect(started, ALICE_TOKEN)
    job_id = job_of(alice.call("generate_image", prompt="a lighthouse", background=True))
    eventually(lambda: started.gateway.calls("/v1/images/generations"))
    started.stop()
    assert job_row(started, job_id)["state"] == "succeeded"

    started.start()
    alice = connect(started, ALICE_TOKEN)
    checked = alice.call("check_job", job_id=job_id)
    assert len(checked.images) == 1


def test_a_call_that_cannot_be_resumed_fails_as_interrupted(stack):
    started = stack.start(shutdown_grace_seconds=0.2)
    started.gateway.behaviours["model-default"] = Behaviour(delay=5)
    alice = connect(started, ALICE_TOKEN)
    job_id = job_of(alice.call("generate_image", prompt="a lighthouse", background=True))
    eventually(lambda: started.gateway.calls("/v1/images/generations"))
    started.stop()
    assert job_row(started, job_id)["state"] == "running"

    started.start()
    alice = connect(started, ALICE_TOKEN)
    checked = alice.call("check_job", job_id=job_id)
    assert error_of(checked) == f"Job {job_id} (generate_image) failed: {jobs.INTERRUPTED}"
    assert "interrupted by a restart" in checked.text


def test_after_a_crash_the_next_start_resumes_what_it_can(started):
    """A server killed without a shutdown leaves its jobs running in the database."""
    started.stop()
    gateway = httpx2.post(
        f"{started.gateway_url}/v1/videos",
        json={"model": "video-fallback", "prompt": "waves"},
        headers={"Authorization": f"Bearer {TEST_GATEWAY_KEY}"},
    )
    video_id = gateway.json()["id"]
    users = "user-alice"
    jobs_inserted = {
        "image": ("generate_image", None, None, None),
        "unstarted": ("generate_video", None, None, None),
        "video": ("generate_video", video_id, "video-fallback", 2),
    }
    ids = {name: f"job_{name:_<22}"[:26] for name in jobs_inserted}
    for name, (tool, gateway_id, model, attempt) in jobs_inserted.items():
        query(
            started,
            "INSERT INTO job (id, user_id, chat_id, tool, arguments, state, created_at, started_at, "
            "heartbeat_at, gateway_video_id, gateway_model, gateway_attempt, gateway_started_at, "
            "primary_error, primary_model) "
            "VALUES (%s, %s, NULL, %s, %s, 'running', now(), now(), now(), %s, %s, %s, now(), %s, %s)",
            ids[name],
            users,
            tool,
            json.dumps({"prompt": "waves"}),
            gateway_id,
            model,
            attempt,
            "video-default answered HTTP 500" if attempt == 2 else None,
            "video-recorded" if attempt == 2 else None,
        )

    started.start(public_url=PUBLIC_URL)
    alice = connect(started, ALICE_TOKEN)
    for name in ("image", "unstarted"):
        checked = alice.call("check_job", job_id=ids[name])
        assert error_of(checked).endswith(jobs.INTERRUPTED)
    video = alice.call("check_job", job_id=ids["video"], wait_seconds=30)
    assert not video.is_error, video.text
    assert "fallback after video-recorded failed: video-default answered HTTP 500" in video.text
    assert [call["model"] for call in started.gateway.video_calls("create")] == ["video-fallback"]


def test_a_resumed_video_that_fails_falls_back_like_one_never_interrupted(started):
    started.stop()
    started.gateway.behaviours["video-default"] = Behaviour(mode="failed")
    gateway = httpx2.post(
        f"{started.gateway_url}/v1/videos",
        json={"model": "video-default", "prompt": "waves"},
        headers={"Authorization": f"Bearer {TEST_GATEWAY_KEY}"},
    )
    job_id = f"job_{'primary_resumed':_<22}"
    query(
        started,
        "INSERT INTO job (id, user_id, chat_id, tool, arguments, state, created_at, started_at, "
        "heartbeat_at, gateway_video_id, gateway_model, gateway_attempt, gateway_started_at) "
        "VALUES (%s, 'user-alice', NULL, 'generate_video', %s, 'running', now(), now(), now(), %s, "
        "'video-default', 1, now())",
        job_id,
        json.dumps({"prompt": "waves"}),
        gateway.json()["id"],
    )

    started.start(public_url=PUBLIC_URL)
    alice = connect(started, ALICE_TOKEN)
    video = alice.call("check_job", job_id=job_id, wait_seconds=30)
    assert not video.is_error, video.text
    assert "fallback after video-default failed" in video.text
    # the first create is this test's own seeding of the primary job; the server made the second
    assert [call["model"] for call in started.gateway.video_calls("create")] == [
        "video-default",
        "video-fallback",
    ]
    row = job_row(started, job_id)
    assert row["state"] == "succeeded"
    assert (row["gateway_model"], row["gateway_attempt"]) == ("video-fallback", 2)


def frame_files(stack):
    return [path for path in stack.store_dir.iterdir() if path.name.startswith("frame_")]


def test_a_chat_file_frame_survives_a_restart_and_is_removed_when_the_job_ends(started, alice):
    started.gateway.behaviours["video-default"] = Behaviour(mode="stuck")
    job_id = job_of(
        alice.call(
            "generate_video",
            prompt="waves",
            image=f"/api/v1/files/{ALICE_FILE}/content",
            background=True,
        )
    )
    video_id = video_started(started, job_id)
    [frame] = frame_files(started)
    assert job_row(started, job_id)["frame_file"] == frame.name
    assert query(started, "SELECT count(*) FROM result") == [(0,)]
    started.stop()
    started.gateway.jobs[video_id].behaviour = Behaviour(mode="failed")

    started.start(public_url=PUBLIC_URL)
    alice = connect(started, ALICE_TOKEN)
    checked = alice.call("check_job", job_id=job_id, wait_seconds=30)
    assert not checked.is_error, checked.text
    assert "fallback after video-default failed" in checked.text
    [fallback] = started.gateway.video_calls("create")[1:]
    assert fallback["model"] == "video-fallback"
    assert fallback["input_reference"][:8] == b"\x89PNG\r\n\x1a\n"
    assert job_row(started, job_id)["state"] == "succeeded"
    assert frame_files(started) == []


def test_a_frame_file_no_running_job_names_is_removed_at_the_start(started):
    started.stop()
    orphan = started.store_dir / "frame_job_orphan"
    orphan.write_bytes(b"x")
    started.start(public_url=PUBLIC_URL)
    assert not orphan.exists()


class Inputs:
    """Input files of jobs in `directory`, whose writing can fail or hang."""

    def __init__(self, directory, *, fail: bool = False, hang: anyio.Event | None = None) -> None:
        self.directory = directory
        self._fail = fail
        self._hang = hang

    async def write_input(self, name: str, data: bytes) -> None:
        (self.directory / name).write_bytes(data)
        if self._fail:
            raise StoreWriteError
        if self._hang is not None:
            self._hang.set()
            await anyio.sleep_forever()


async def stored_job(db: Database, job_id: str) -> tuple[str, str | None]:
    async with db.connection() as connection:
        cursor = await connection.execute("SELECT state, error FROM job WHERE id = %s", (job_id,))
        row = await cursor.fetchone()
    assert row is not None
    return row[0], row[1]


@pytest.mark.anyio
async def test_a_job_whose_inputs_cannot_be_written_ends_failed_at_once(database_url, tmp_path):
    db = Database(database_url)
    await db.open()
    try:
        runner = JobRunner(db, files=Inputs(tmp_path, fail=True))
        async with runner.running(grace_seconds=0):
            with pytest.raises(StoreWriteError):
                await runner.create(
                    user_id="u", chat_id=None, tool="generate_video", arguments={}, inputs={"image": b"x"}
                )
            async with db.connection() as connection:
                cursor = await connection.execute("SELECT id FROM job")
                [(job_id,)] = await cursor.fetchall()
            assert await stored_job(db, job_id) == ("failed", str(StoreWriteError()))
            # so that check_job answers it like the call did (REST: 507)
            assert (await runner.get("u", job_id)).error_kind == "storage"
        assert list(tmp_path.iterdir()) == []
    finally:
        await db.close()


@pytest.mark.anyio
async def test_a_call_cancelled_while_its_inputs_are_written_leaves_no_running_job(database_url, tmp_path):
    db = Database(database_url)
    await db.open()
    try:
        writing = anyio.Event()
        runner = JobRunner(db, files=Inputs(tmp_path, hang=writing))
        async with runner.running(grace_seconds=0):
            async with anyio.create_task_group() as group:

                async def call() -> None:
                    await runner.create(
                        user_id="u",
                        chat_id=None,
                        tool="generate_video",
                        arguments={},
                        inputs={"image": b"x", "last_frame": b"y"},
                    )

                group.start_soon(call)
                await writing.wait()
                group.cancel_scope.cancel()
            async with db.connection() as connection:
                cursor = await connection.execute("SELECT id FROM job")
                [(job_id,)] = await cursor.fetchall()
            assert await stored_job(db, job_id) == ("failed", jobs.NOT_STARTED)
        assert list(tmp_path.iterdir()) == []
    finally:
        await db.close()


# --- the database: a stale job, an outage, readiness --------------------------------------------------------


@pytest.mark.anyio
async def test_a_job_whose_server_stopped_beating_is_failed(database_url):
    db = Database(database_url)
    await db.open()
    try:
        runner = JobRunner(db)
        async with runner.running(grace_seconds=0):
            stale = await runner.create(user_id="u", chat_id=None, tool="generate_image", arguments={})
            fresh = await runner.create(user_id="u", chat_id=None, tool="generate_image", arguments={})
            async with db.connection() as connection:
                await connection.execute(
                    "UPDATE job SET heartbeat_at = now() - make_interval(secs => %s) WHERE id = %s",
                    (jobs.STALE_SECONDS + 1, stale),
                )
            await runner.maintain()
            lost = await runner.get("u", stale)
            kept = await runner.get("u", fresh)
        assert lost is not None
        assert kept is not None
        assert (lost.state, lost.error) == ("failed", jobs.LOST)
        assert kept.state == "running"
    finally:
        await db.close()


def ready(stack) -> int:
    return httpx2.get(stack.url + "/readyz", timeout=10).status_code


def test_readiness_follows_the_database_and_health_does_not(stack, proxy):
    started = stack.start(public_url=PUBLIC_URL)
    assert ready(started) == 200
    assert httpx2.get(started.url + "/healthz").json() == {"status": "ok"}

    proxy.cut()
    assert ready(started) == 503
    assert httpx2.get(started.url + "/healthz").json() == {"status": "ok"}
    proxy.restore()
    eventually(lambda: ready(started) == 200, seconds=30)


@pytest.fixture
def short_waits(monkeypatch):
    """A call waits a second, not ten, for a database that is away."""
    monkeypatch.setattr(db, "POOL_TIMEOUT_SECONDS", 1.0)


@pytest.mark.usefixtures("short_waits")
def test_calls_fail_clearly_while_the_database_is_away_and_work_again_after(stack, proxy):
    started = stack.start(public_url=PUBLIC_URL)
    alice = connect(started, ALICE_TOKEN)
    assert not alice.call("generate_image", prompt="before").is_error

    proxy.cut()
    for tool, arguments in (("generate_image", {"prompt": "during"}), ("list_results", {})):
        result = alice.call(tool, **arguments)
        assert error_of(result) == UNAVAILABLE, tool
    proxy.restore()

    eventually(lambda: ready(started) == 200, seconds=30)
    after = alice.call("generate_image", prompt="after")
    assert not after.is_error, after.text
    assert [item["prompt"] for item in listed(alice, "list_results")["results"]] == ["after", "before"]


@pytest.mark.usefixtures("short_waits")
def test_a_result_made_while_the_database_is_away_is_kept(stack, proxy):
    started = stack.start(public_url=PUBLIC_URL)
    started.gateway.behaviours["model-default"] = Behaviour(delay=1)
    alice = connect(started, ALICE_TOKEN)
    job_id = job_of(alice.call("generate_image", prompt="through the outage", background=True))
    proxy.cut()
    # The call ends while the database is away: its file is written, its row and its end wait.
    eventually(lambda: [p for p in started.store_dir.iterdir() if p.name.startswith("img_")])
    time.sleep(0.5)
    assert alice.call("check_job", job_id=job_id).is_error
    proxy.restore()

    checked = eventually(lambda: (r := alice.call("check_job", job_id=job_id)) and not r.is_error and r, 30)
    assert len(checked.images) == 1
    assert base64.b64decode(checked.images[0]["data"])
    # Its row is written by the server's next maintenance round.
    [item] = eventually(lambda: listed(alice, "list_results")["results"], 30)
    assert item["handle"] == checked.handle
    assert item["prompt"] == "through the outage"


def test_a_second_server_leaves_the_running_jobs_of_the_first_alone(stack, monkeypatch):
    monkeypatch.setattr(db, "INSTANCE_WAIT_SECONDS", 0.2)
    started = stack.start()
    started.gateway.behaviours["model-default"] = Behaviour(delay=5.0)
    alice = connect(started, ALICE_TOKEN)
    job_id = job_of(alice.call("generate_image", prompt="a lighthouse", background=True))
    eventually(lambda: started.gateway.calls("/v1/images/generations"))

    async def start() -> None:
        app = create_app(started.settings)
        async with app.router.lifespan_context(app):
            raise AssertionError("the second server started")

    with pytest.raises(StartupError):
        anyio.run(start)

    # a server reports it as one line, without a traceback
    sent: list[Any] = []

    async def serve() -> None:
        async def receive() -> Any:
            return {"type": "lifespan.startup"}

        async def send(message: Any) -> None:
            sent.append(message)

        await create_app(started.settings)({"type": "lifespan", "state": {}}, receive, send)

    with pytest.raises(StartupError):
        anyio.run(serve)
    assert [message["message"] for message in sent] == [
        "bottega-mcp: BOTTEGA_MCP_DATABASE_URL: "
        "another bottega-mcp server is running on this database; stop it first"
    ]
    assert job_row(started, job_id)["state"] == "running"
    checked = alice.call("check_job", job_id=job_id, wait_seconds=30)
    assert len(checked.images) == 1


# --- a record the database refuses ------------------------------------------------------------------------


async def running_job(runner: JobRunner, user_id: str = "alice") -> str:
    """A job of `runner` that runs until it is cancelled."""
    job_id = await runner.create(user_id=user_id, chat_id=None, tool="generate_image", arguments={})

    async def work(_: jobs.Progress) -> jobs.Done:
        await anyio.sleep_forever()
        raise AssertionError

    runner.launch(job_id, user_id, work)
    return job_id


@pytest.mark.anyio
async def test_a_refused_record_holds_up_neither_heartbeats_nor_other_records(database_url, caplog):
    database = Database(database_url)
    await database.open()
    runner = JobRunner(database)
    async with runner.running(grace_seconds=0):
        refused, ended, alive = [await running_job(runner) for _ in range(3)]
        # PostgreSQL takes no NUL in a text.
        runner._outcomes[refused] = jobs.Outcome("failed", time.time(), error="a\0b")
        runner._outcomes[ended] = jobs.Outcome("failed", time.time(), error="plain")
        async with database.connection() as connection:
            await connection.execute("UPDATE job SET heartbeat_at = now() - interval '50 seconds'")
        await runner.maintain()
        await runner.maintain()
        async with database.connection() as connection:
            cursor = await connection.execute(
                "SELECT id, state, heartbeat_at > now() - interval '5 seconds' FROM job"
            )
            rows = {job_id: (state, fresh) for job_id, state, fresh in await cursor.fetchall()}
        assert rows[ended][0] == "failed"
        assert rows[alive] == ("running", True)
        assert rows[refused][0] == "running"
    # The traceback once, then one line each time; and the stop above was clean.
    records = [record for record in caplog.records if "refuses the end" in record.getMessage()]
    assert [bool(record.exc_info) for record in records][:2] == [True, False]
    await database.close()


def test_a_fallback_note_with_a_nul_does_not_keep_the_job_running(started, alice, monkeypatch):
    def failure(model: str, status: int, code: str | None = None) -> JSONResponse:
        return JSONResponse({"error": {"message": "bad \0 thing"}}, status_code=status)

    monkeypatch.setattr(stubs, "_failure", failure)
    started.gateway.behaviours["model-default"] = Behaviour(mode="http", status=500)
    assert not alice.call("generate_image", prompt="a lighthouse").is_error
    assert query(started, "SELECT state FROM job") == [("succeeded",)]


def test_a_job_records_the_image_that_last_stood_for_when_the_call_came(started, alice, monkeypatch):
    first = alice.call("generate_image", prompt="one")
    fetch = OpenWebUI.fetch_file

    async def slow(self: OpenWebUI, token: str, file_id: str) -> bytes:
        await anyio.sleep(1)
        return await fetch(self, token, file_id)

    monkeypatch.setattr(OpenWebUI, "fetch_file", slow)
    other = connect(started, ALICE_TOKEN, chat_id="chat-1")
    with ThreadPoolExecutor(1) as pool:
        file_url = f"/api/v1/files/{ALICE_FILE}/content"
        editing = pool.submit(alice.call, "edit_image", prompt="x", image="last", reference_images=[file_url])
        time.sleep(0.3)
        assert other.call("generate_image", prompt="two").handle != first.handle
        assert not editing.result().is_error
    recorded = query(started, "SELECT arguments->>'image' FROM job WHERE tool = 'edit_image'")
    assert recorded == [(first.handle,)]


def test_the_cost_of_a_video_is_kept_across_a_restart(started, alice):
    started.gateway.behaviours["video-default"] = Behaviour(seconds=1.5, cost="1.25")
    job_id = job_of(alice.call("generate_video", prompt="waves", background=True))
    video_started(started, job_id)
    started.stop()
    assert job_row(started, job_id)["gateway_cost"] == Decimal("1.25")
    started.start(public_url=PUBLIC_URL)
    checked = connect(started, ALICE_TOKEN, chat_id="chat-1").call(
        "check_job", job_id=job_id, wait_seconds=30
    )
    assert "Cost reported by the gateway: 1.25." in checked.text
    assert query(started, "SELECT cost FROM result") == [(Decimal("1.25"),)]


@pytest.mark.parametrize(
    ("tool", "model", "behaviour"),
    [
        ("generate_image", "model-default", Behaviour(mode="http", cost="0.25")),
        ("generate_video", "video-default", Behaviour(mode="http", cost="0.25")),
        ("generate_video", "video-default", Behaviour(mode="failed", poll_cost="0.25")),
        ("generate_video", "video-default", Behaviour(content_errors=10**6, poll_cost="0.25")),
    ],
    ids=["image-error", "start-error", "failed-video", "lost-download"],
)
def test_a_cost_reported_for_a_call_without_a_result_is_counted_once(stack, tool, model, behaviour):
    started = stack.start(
        public_url=PUBLIC_URL, fallback_model=None, video_fallback_model=None, video_timeout=2
    )
    started.gateway.behaviours[model] = behaviour
    assert connect(started, ALICE_TOKEN).call(tool, prompt="x").is_error
    eventually(lambda: query(started, "SELECT state FROM job") == [("failed",)])
    assert query(started, "SELECT model, cost FROM unkept_spend") == [(model, Decimal("0.25"))]


def test_a_cancel_while_an_image_is_read_keeps_its_cost(stack, monkeypatch):
    inspect = images.inspect

    def slow(data: bytes) -> images.ImageInfo:
        time.sleep(1)
        return inspect(data)

    started = stack.start()
    started.gateway.behaviours["model-default"] = Behaviour(cost="0.25")
    monkeypatch.setattr(images, "inspect", slow)
    alice = connect(started, ALICE_TOKEN)
    job_id = job_of(alice.call("generate_image", prompt="x", background=True))
    eventually(lambda: started.gateway.requests)
    time.sleep(0.3)
    alice.call("cancel_job", job_id=job_id)
    assert ended_row(started, job_id)["state"] == "cancelled"
    assert query(started, "SELECT cost FROM unkept_spend") == [(Decimal("0.25"),)]
    assert query(started, "SELECT cost FROM result") == []


# --- a server that loses the database to another one -------------------------------------------------------


@contextlib.contextmanager
def server_process(stack, log: Path) -> Iterator[tuple[subprocess.Popen[bytes], str]]:
    """`python -m bottega_mcp` against the stubs and the test's database, logging to `log`: the process and
    its address."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    # A URL, as the server wants it; the proxy fixture gives a key=value string.
    database = conninfo_to_dict(stack.database_url)
    database_url = (
        f"postgresql://{database['user']}:{quote(str(database['password']))}@{database['host']}:"
        f"{database['port']}/{database['dbname']}?options={quote(str(database['options']))}"
    )
    env = {key: value for key, value in os.environ.items() if not key.startswith("BOTTEGA_MCP_")}
    env.update(
        BOTTEGA_MCP_GATEWAY_URL=stack.gateway_url + "/v1",
        BOTTEGA_MCP_GATEWAY_API_KEY=TEST_GATEWAY_KEY,
        BOTTEGA_MCP_DEFAULT_MODEL="model-default",
        BOTTEGA_MCP_VIDEO_MODEL="video-default",
        BOTTEGA_MCP_VIDEO_POLL_SECONDS="1",
        BOTTEGA_MCP_OPENWEBUI_URL=stack.openwebui_url,
        BOTTEGA_MCP_DATABASE_URL=database_url,
        BOTTEGA_MCP_STORE_DIR=str(stack.store_dir),
        BOTTEGA_MCP_STORE_MIN_FREE_MB="0",
        BOTTEGA_MCP_PUBLIC_URL=PUBLIC_URL,
        BOTTEGA_MCP_PORT=str(port),
        PYTHONPATH=os.pathsep.join([str(Path(jobs.__file__).parents[1]), env.get("PYTHONPATH", "")]),
    )
    with log.open("wb") as output:
        process = subprocess.Popen([sys.executable, "-m", "bottega_mcp"], env=env, stderr=output)
        try:
            yield process, f"http://127.0.0.1:{port}"
        finally:
            process.kill()
            process.wait()


def is_ready(url: str) -> bool:
    try:
        return httpx2.get(url + "/readyz").status_code == 200
    except httpx2.TransportError:
        return False


def test_a_server_that_another_one_took_over_from_stops_and_leaves_it_the_jobs(stack, tmp_path):
    stack.gateway.behaviours["video-default"] = Behaviour(video_bytes=32 * 1024 * 1024)
    video = Behaviour(mode="stuck")
    first_log, second_log = tmp_path / "first.log", tmp_path / "second.log"
    with server_process(stack, first_log) as (first, first_url):
        eventually(lambda: is_ready(first_url), 30)
        with contextlib.closing(McpClient(first_url, token=ALICE_TOKEN)) as alice:
            made = alice.call("generate_video", prompt="a large one")
            link = re.search(re.escape(PUBLIC_URL) + r"(/images/\S+)", made.text)
            assert link, made.text
            stack.gateway.behaviours["video-default"] = video
            job_id = job_of(alice.call("generate_video", prompt="waves", background=True))
        video_id = video_started(stack, job_id)
        # A download whose client stops reading stays open for as long as the client does.
        with (
            httpx2.stream("GET", first_url + link.group(1)) as download,
            server_process(stack, second_log) as (_, second_url),
        ):
            assert download.status_code == 200
            eventually(lambda: "waiting for another bottega-mcp server" in second_log.read_text(), 30)
            query(
                stack,
                "SELECT pg_terminate_backend(pid) FROM pg_locks WHERE locktype = 'advisory' AND granted "
                "AND objid = (hashtext(current_schema())::bigint & 4294967295)::oid",
            )
            assert first.wait(timeout=30) == 1
            assert "another bottega-mcp server has taken over" in first_log.read_text()
            row = job_row(stack, job_id)
            assert (row["state"], row["error"], row["gateway_video_id"]) == ("running", None, video_id)
            eventually(lambda: is_ready(second_url), 30)
            video.mode = "ok"
            assert ended_row(stack, job_id)["state"] == "succeeded"
    assert len(stack.gateway.video_calls("create")) == 2


def test_a_server_keeps_running_while_the_database_is_away(stack, proxy, tmp_path):
    log = tmp_path / "server.log"
    with server_process(stack, log) as (server, url):
        eventually(lambda: is_ready(url), 30)
        proxy.cut()
        eventually(lambda: not is_ready(url))
        time.sleep(app_module.MAINTENANCE_SECONDS * 2)
        assert server.poll() is None
        proxy.restore()
        eventually(lambda: is_ready(url), 30)
        assert server.poll() is None


# --- how many jobs a user may run ---------------------------------------------------------------------------


def test_a_user_runs_only_so_many_jobs_at_once(stack):
    started = stack.start(public_url=PUBLIC_URL, max_running_jobs_per_user=2)
    started.gateway.behaviours["video-default"] = Behaviour(mode="stuck")
    alice, bob = connect(started, ALICE_TOKEN), connect(started, BOB_TOKEN)
    clients = [connect(started, ALICE_TOKEN) for _ in range(5)]
    with ThreadPoolExecutor(5) as pool:
        calls = [
            pool.submit(client.call, "generate_video", prompt="x", background=True) for client in clients
        ]
        answers = [call.result() for call in calls]
    running = [job_of(answer) for answer in answers if not answer.is_error]
    assert len(running) == 2
    refused = [error_of(answer) for answer in answers if answer.is_error]
    assert len(refused) == 3
    assert all(text.startswith("You already have 2 jobs running") for text in refused)
    eventually(lambda: len(started.gateway.video_calls("create")) == 2)
    # an image counts too, and another user is not affected
    assert alice.call("generate_image", prompt="x").is_error
    assert not bob.call("generate_image", prompt="x").is_error
    # a place is free again after a cancel
    alice.call("cancel_job", job_id=running[0])
    assert not alice.call("generate_image", prompt="x").is_error


@pytest.mark.parametrize(
    ("arguments", "behaviour"),
    [
        ({"prompt": ""}, Behaviour()),
        ({"prompt": "x", "reference_images": ["img_0000000000"]}, Behaviour()),
        ({"prompt": "x"}, Behaviour(mode="empty")),
        ({"prompt": "x"}, Behaviour()),
    ],
    ids=["refused", "missing-input", "failed", "succeeded"],
)
def test_a_call_that_ends_in_any_way_gives_its_place_back(stack, arguments, behaviour):
    started = stack.start(max_running_jobs_per_user=1, fallback_model=None)
    alice = connect(started, ALICE_TOKEN)
    started.gateway.behaviours["model-default"] = behaviour
    for _ in range(3):
        alice.call("generate_image", **arguments)
    started.gateway.behaviours.clear()
    assert not alice.call("generate_image", prompt="x").is_error


def test_no_limit_when_it_is_zero(stack):
    started = stack.start(public_url=PUBLIC_URL, max_running_jobs_per_user=0)
    started.gateway.behaviours["video-default"] = Behaviour(mode="stuck")
    alice = connect(started, ALICE_TOKEN)
    for _ in range(12):
        job_of(alice.call("generate_video", prompt="x", background=True))


# --- what is kept -------------------------------------------------------------------------------------------


def test_deleting_a_result_deletes_its_prompt_everywhere(started, alice):
    result = alice.call("generate_image", prompt="a private thing", aspect="1:1")
    assert not alice.call("delete_result", handle=result.handle).is_error
    assert query(started, "SELECT prompt FROM result") == [(None,)]
    assert query(started, "SELECT arguments FROM job") == [({"aspect": "1:1"},)]
    [item] = listed(alice, "list_results")["results"]
    assert item["prompt"] is None


def test_deleting_a_result_deletes_what_quotes_its_prompt(started, alice):
    quoting = Behaviour(mode="http", message="cannot draw a private thing")
    started.gateway.behaviours["model-default"] = quoting
    result = alice.call("generate_image", prompt="a private thing")
    [(job_id,)] = query(started, "SELECT id FROM job")
    assert "private thing" in ended_row(started, job_id)["result_note"]
    assert not alice.call("delete_result", handle=result.handle).is_error
    assert "private thing" not in str(job_row(started, job_id))


def test_old_arguments_are_cleared_hourly_but_not_those_of_running_jobs(stack, monkeypatch):
    monkeypatch.setattr(app_module, "MAINTENANCE_SECONDS", 0.1)
    monkeypatch.setattr(app_module, "SWEEP_SECONDS", 0.3)
    started = stack.start(public_url=PUBLIC_URL, history_days=1)
    alice = connect(started, ALICE_TOKEN)
    for model in ("model-default", "model-fallback"):
        started.gateway.behaviours[model] = Behaviour(mode="empty")
    alice.call("generate_image", prompt="old")
    started.gateway.behaviours["video-default"] = Behaviour(mode="stuck")
    running = job_of(alice.call("generate_video", prompt="running", background=True))
    query(started, "UPDATE job SET created_at = created_at - interval '2 days'")
    query(started, "UPDATE job SET finished_at = finished_at - interval '2 days' WHERE state = 'failed'")
    # The first round after a start clears; the next comes an hour later.
    started.stop()
    started.start(public_url=PUBLIC_URL, history_days=1)
    sql = "SELECT arguments, error FROM job WHERE state = 'failed'"
    eventually(lambda: query(started, sql) == [({}, jobs.FORGOTTEN)])
    assert job_row(started, running)["arguments"] == {"prompt": "running"}
