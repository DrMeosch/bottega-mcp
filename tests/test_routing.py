"""Model routing by configuration: default, quality, masks, and one fallback."""

from __future__ import annotations

import contextlib
import io
import re
import time

import anyio
import anyio.abc
import httpx2
import psycopg
import pytest
from PIL import Image

from bottega_mcp.gateway import Gateway, GatewayError
from tests.stubs import ALICE_FILE, ALICE_MASK_FILE, ALICE_TEXT_FILE, ALICE_TOKEN, BOB_TOKEN, Behaviour
from tests.test_jobs import eventually

FAILURES = [
    pytest.param(Behaviour(mode="http", status=402), "HTTP 402", id="402"),
    pytest.param(Behaviour(mode="http", status=500), "HTTP 500", id="500"),
    pytest.param(Behaviour(mode="http", status=429), "HTTP 429", id="429"),
    pytest.param(Behaviour(mode="empty"), "no image", id="empty"),
    pytest.param(Behaviour(mode="garbage"), "not a readable image", id="garbage"),
]


@pytest.fixture
def alice(started):
    return started.client(ALICE_TOKEN, chat_id="chat-1")


def models(stack) -> list[str]:
    return [str(call["model"]) for call in stack.gateway.requests]


@pytest.mark.parametrize(("behaviour", "reason"), FAILURES)
def test_failure_falls_back_once_and_says_so(started, alice, behaviour, reason):
    started.gateway.behaviours["model-default"] = behaviour
    result = alice.call("generate_image", prompt="a kite")
    assert not result.is_error, result.text
    assert models(started) == ["model-default", "model-fallback"]
    assert "with model-fallback" in result.text
    assert "fallback after model-default failed" in result.text
    assert reason in result.text
    assert "\n" not in result.text


def test_fallback_for_edits(started, alice):
    started.gateway.behaviours["model-default"] = Behaviour(mode="http", status=402)
    result = alice.call("edit_image", prompt="x", image=f"/api/v1/files/{ALICE_FILE}/content")
    assert not result.is_error
    assert models(started) == ["model-default", "model-fallback"]


def test_quality_model_falls_back_to_the_general_fallback(started, alice):
    started.gateway.behaviours["model-quality"] = Behaviour(mode="empty")
    result = alice.call("generate_image", prompt="x", quality="high")
    assert not result.is_error
    assert models(started) == ["model-quality", "model-fallback"]


def test_both_failing_is_an_error_naming_both(started, alice):
    started.gateway.behaviours["model-default"] = Behaviour(mode="http", status=402)
    started.gateway.behaviours["model-fallback"] = Behaviour(mode="empty")
    result = alice.call("generate_image", prompt="x")
    assert result.is_error
    assert models(started) == ["model-default", "model-fallback"]
    assert "model-default: HTTP 402" in result.text
    assert "model-fallback" in result.text
    assert "no image" in result.text


@pytest.mark.parametrize("fallback", [None, "model-default"])
def test_no_fallback_when_none_is_configured(stack, fallback):
    stack.start(fallback_model=fallback)
    stack.gateway.behaviours["model-default"] = Behaviour(mode="http", status=500)
    result = stack.client(ALICE_TOKEN).call("generate_image", prompt="x")
    assert result.is_error
    assert models(stack) == ["model-default"]
    assert "HTTP 500" in result.text


def test_gateway_key_is_sent(started, alice):
    alice.call("generate_image", prompt="x")
    assert started.gateway.requests[0]["headers"]["authorization"] == "Bearer test-gateway-key"


def test_gateway_auth_errors_are_not_echoed(stack):
    stack.start(gateway_api_key="wrong-key", fallback_model=None)
    result = stack.client(ALICE_TOKEN).call("generate_image", prompt="x")
    assert result.is_error
    assert "HTTP 401" in result.text
    assert "Invalid key" not in result.text


def test_unreachable_gateway_is_a_failure(stack):
    stack.start(gateway_url="http://127.0.0.1:9/v1", fallback_model=None)
    result = stack.client(ALICE_TOKEN).call("generate_image", prompt="x")
    assert result.is_error
    assert "could not be reached" in result.text


# --- masks -------------------------------------------------------------------------------------------


def masked_edit(client, **extra):
    return client.call(
        "edit_image",
        prompt="replace the sky",
        image=f"/api/v1/files/{ALICE_FILE}/content",
        mask=f"/api/v1/files/{ALICE_MASK_FILE}/content",
        **extra,
    )


def test_masked_edit_goes_to_the_mask_model_with_an_openai_mask(started, alice):
    result = masked_edit(alice)
    assert not result.is_error, result.text
    [call] = started.gateway.calls("/images/edits")
    assert call["model"] == "model-mask"
    assert "model-mask" in result.text
    assert call["image_field"] == "image"
    with Image.open(io.BytesIO(call["mask"])) as mask:
        assert mask.format == "PNG"
        assert mask.mode == "RGBA"
        assert mask.size == call["image_sizes"][0] == (320, 200)
        alpha = mask.getchannel("A")
        # the white half of the user's mask becomes transparent (the region to change)
        assert alpha.getpixel((10, 100)) == 0
        assert alpha.getpixel((310, 100)) == 255


def test_masked_edit_with_references_keeps_the_base_image_first(started, alice):
    first = alice.call("generate_image", prompt="a logo")
    result = masked_edit(alice, reference_images=[first.handle])
    assert not result.is_error
    call = started.gateway.calls("/images/edits")[0]
    assert call["image_field"] == "image[]"
    assert call["image_sizes"][0] == (320, 200)
    assert call["mask"] is not None


@pytest.mark.parametrize(("behaviour", "reason"), FAILURES[:2])
def test_masked_edit_falls_back_to_the_mask_fallback(started, alice, behaviour, reason):
    started.gateway.behaviours["model-mask"] = behaviour
    result = masked_edit(alice)
    assert not result.is_error
    assert models(started) == ["model-mask", "model-mask-fallback"]
    assert started.gateway.requests[1]["mask"] is not None
    assert reason in result.text


def test_masked_edit_never_uses_the_general_fallback(stack):
    stack.start(mask_fallback_model=None)
    stack.gateway.behaviours["model-mask"] = Behaviour(mode="http", status=402)
    result = masked_edit(stack.client(ALICE_TOKEN))
    assert result.is_error
    assert models(stack) == ["model-mask"]


def test_masked_edit_without_a_mask_model_is_refused(stack):
    stack.start(mask_model=None)
    result = masked_edit(stack.client(ALICE_TOKEN))
    assert result.is_error
    assert "not enabled" in result.text
    assert stack.gateway.requests == []


def test_invalid_mask_is_explained(started, alice):
    result = alice.call(
        "edit_image",
        prompt="x",
        image=f"/api/v1/files/{ALICE_FILE}/content",
        mask=f"/api/v1/files/{ALICE_TEXT_FILE}/content",
    )
    assert result.is_error
    assert "mask" in result.text
    assert started.gateway.requests == []


@pytest.mark.anyio
async def test_the_timeout_limits_the_whole_call_not_each_wait():
    async def trickle(stream: anyio.abc.SocketStream) -> None:
        async with stream:
            await stream.receive()
            with contextlib.suppress(anyio.BrokenResourceError):
                await stream.send(b"HTTP/1.1 200 OK\r\ncontent-length: 100\r\n\r\n")
                for _ in range(100):
                    await stream.send(b" ")
                    await anyio.sleep(0.1)

    listener = await anyio.create_tcp_listener(local_host="127.0.0.1")
    port = listener.extra(anyio.abc.SocketAttribute.local_port)  # noqa: S610 - not Django's
    async with listener, anyio.create_task_group() as tasks:
        tasks.start_soon(listener.serve, trickle)
        async with httpx2.AsyncClient(base_url=f"http://127.0.0.1:{port}/v1/", timeout=5) as client:
            gateway = Gateway(client, timeout_seconds=0.5, max_image_bytes=1, max_video_bytes=1)
            begun = time.monotonic()
            with pytest.raises(GatewayError, match="the gateway timed out") as error:
                await gateway.generate(model="m", prompt="x", size=None, user="u")
        assert time.monotonic() - begun < 2
        assert error.value.timed_out
        tasks.cancel_scope.cancel()


# --- a request refused for the content policy ---------------------------------------------------------------

JOB_ID = re.compile(r"job_[A-Za-z0-9_-]{22}")


@pytest.mark.parametrize("code", ["content_policy_violation", "moderation_blocked", "content_filter"])
def test_a_refused_image_goes_to_the_other_model_only_when_the_user_says_so(started, alice, code):
    started.gateway.behaviours["model-quality"] = Behaviour(mode="http", status=400, code=code)
    source = alice.call("generate_image", prompt="a fox").handle
    started.gateway.requests.clear()
    refused = alice.call(
        "generate_image", prompt="a kite", quality="high", aspect="16:9", reference_images=["last"]
    )
    assert refused.is_error
    assert models(started) == ["model-quality"]
    assert "model-quality refused it for its content policy" in refused.text
    assert "ask whether to send it to model-fallback instead" in refused.text
    [job_id] = JOB_ID.findall(refused.text)
    # the same when it is asked for later
    assert "retry_with_fallback" in alice.call("check_job", job_id=job_id).text

    answer = alice.call("retry_with_fallback", job_id=job_id)
    assert not answer.is_error, answer.text
    assert "with model-fallback" in answer.text
    first, second = started.gateway.requests
    assert second["model"] == "model-fallback"
    for field in ("path", "prompt", "size", "images", "user"):
        assert second[field] == first[field], field
    assert len(second["images"]) == 1
    assert source


def test_a_refused_edit_keeps_its_chat_file_and_its_mask(started, alice):
    started.gateway.behaviours["model-mask"] = Behaviour(mode="http", status=400, code="moderation_blocked")
    files = {
        "image": f"/api/v1/files/{ALICE_FILE}/content",
        "mask": f"/api/v1/files/{ALICE_MASK_FILE}/content",
    }
    refused = alice.call("edit_image", prompt="x", **files)
    answer = alice.call("retry_with_fallback", job_id=JOB_ID.findall(refused.text)[0])
    assert not answer.is_error, answer.text
    first, second = started.gateway.requests
    assert [first["model"], second["model"]] == ["model-mask", "model-mask-fallback"]
    assert (second["images"], second["mask"]) == (first["images"], first["mask"])


@pytest.mark.parametrize("mode", ["http", "failed"])
def test_a_refused_video_goes_to_the_other_model_only_when_the_user_says_so(stack, mode):
    started = stack.start(public_url="https://media.example.org")
    alice = started.client(ALICE_TOKEN)
    refusal = Behaviour(mode=mode, status=400, code="content_policy_violation")
    started.gateway.behaviours["video-default"] = refusal
    refused = alice.call("generate_video", prompt="waves", seconds=4, aspect="9:16")
    assert refused.is_error
    assert [call["model"] for call in started.gateway.video_calls("create")] == ["video-default"]
    answer = alice.call("retry_with_fallback", job_id=JOB_ID.findall(refused.text)[0])
    assert "with video-fallback" in answer.text
    first, second = started.gateway.video_calls("create")
    assert [second[field] for field in ("prompt", "seconds", "size")] == ["waves", "4", "720x1280"]
    assert first["prompt"] == second["prompt"]


def test_when_the_other_model_refuses_too_there_is_nothing_left_to_ask(started, alice):
    refusal = Behaviour(mode="http", status=400, code="content_policy_violation")
    started.gateway.behaviours.update({"model-default": refusal, "model-fallback": refusal})
    refused = alice.call("generate_image", prompt="x")
    again = alice.call("retry_with_fallback", job_id=JOB_ID.findall(refused.text)[0])
    assert again.is_error
    assert "model-fallback refused it" in again.text
    assert "retry_with_fallback" not in again.text.partition(": ")[2]
    [(second_id,)] = _query(started, "SELECT id FROM job WHERE arguments ? 'retry_of'")
    assert (
        "The other model refused the request too" in alice.call("retry_with_fallback", job_id=second_id).text
    )
    assert models(started) == ["model-default", "model-fallback"]


def test_only_the_users_own_refused_request_is_sent_on(started, alice):
    # An error without such a code falls back as ever, whatever its words are.
    started.gateway.behaviours["model-default"] = Behaviour(mode="http", status=400, code="invalid_size")
    assert "fallback after model-default failed" in alice.call("generate_image", prompt="x").text
    [(done,)] = _query(started, "SELECT id FROM job")
    assert "was not refused for a content policy" in alice.call("retry_with_fallback", job_id=done).text
    refusal = Behaviour(mode="http", status=400, code="content_policy_violation")
    started.gateway.behaviours["model-default"] = refusal
    [job_id] = JOB_ID.findall(alice.call("generate_image", prompt="x").text)
    bob = started.client(BOB_TOKEN)
    assert "You have no job" in bob.call("retry_with_fallback", job_id=job_id).text


def test_without_a_fallback_a_refusal_offers_nothing(stack):
    stack.start(fallback_model=None, mask_fallback_model=None, video_fallback_model=None)
    refusal = Behaviour(mode="http", status=400, code="content_policy_violation")
    stack.gateway.behaviours["model-default"] = refusal
    alice = stack.client(ALICE_TOKEN)
    refused = alice.call("generate_image", prompt="x")
    assert "do not send the same request again" in refused.text
    assert "retry_with_fallback" not in refused.text
    assert "retry_with_fallback" not in {tool["name"] for tool in alice.list_tools()}


LITELLM = "litellm.BadRequestError: litellm.ContentPolicyViolationError: the request was blocked"


@pytest.mark.parametrize(
    ("tool", "model", "mode"),
    [
        ("generate_image", "model-default", "http"),
        ("generate_video", "video-default", "http"),
        ("generate_video", "video-default", "failed"),
    ],
)
@pytest.mark.parametrize(
    ("message", "refused"),
    [
        (LITELLM, True),
        (f"upstream said {LITELLM}", False),
        ("litellm.BadRequestError: bad request", False),
        ("bad request", False),
    ],
    ids=["litellm-name", "name-later", "litellm-bad-request", "plain-400"],
)
def test_a_refusal_through_litellm_is_known_by_the_name_of_its_exception(
    stack, tool, model, mode, message, refused
):
    started = stack.start(public_url="https://media.example.org")
    started.gateway.behaviours[model] = Behaviour(mode=mode, status=400, code="400", message=message)
    answer = started.client(ALICE_TOKEN).call(tool, prompt="x")
    assert answer.is_error is refused, answer.text
    assert ("refused it for its content policy" in answer.text) is refused
    calls = models(started) if tool == "generate_image" else started.gateway.video_calls("create")
    assert len(calls) == (1 if refused else 2)


def test_a_job_whose_second_attempt_was_refused_is_not_sent_again(started, alice):
    refusal = Behaviour(mode="http", status=400, code="content_policy_violation")
    started.gateway.behaviours["model-default"] = refusal
    [job_id] = JOB_ID.findall(alice.call("generate_image", prompt="x").text)
    eventually(lambda: _query(started, "SELECT state FROM job") == [("failed",)])
    _query(started, "UPDATE job SET gateway_attempt = 2 RETURNING id")
    answer = alice.call("retry_with_fallback", job_id=job_id)
    assert "The other model refused the request too" in answer.text
    assert models(started) == ["model-default"]


def test_deleting_a_retried_result_deletes_the_prompt_of_the_refused_job(started, alice):
    refusal = Behaviour(
        mode="http", status=400, code="content_policy_violation", message="no: a private thing"
    )
    started.gateway.behaviours["model-default"] = refusal
    [job_id] = JOB_ID.findall(alice.call("generate_image", prompt="a private thing").text)
    result = alice.call("retry_with_fallback", job_id=job_id)
    assert not alice.call("delete_result", handle=result.handle).is_error
    assert _query(started, "SELECT id FROM job WHERE arguments ? 'prompt'") == []
    assert "private thing" not in str(_query(started, "SELECT error, result_note, primary_error FROM job"))


def _query(stack, sql: str) -> list[tuple]:
    with psycopg.connect(stack.database_url) as connection:
        return connection.execute(sql).fetchall()
