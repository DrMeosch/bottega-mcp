---
name: media-jobs
description: Use when a media tool answered with a job id instead of its result or ended without an answer, when the user asks about an earlier image or video (also from another chat or day), asks for the gallery of all their results, asks to keep (pin), unpin or delete a result, or asks to stop, list or clean up generations, or says yes to sending a refused request to another model, and the check_job, cancel_job, retry_with_fallback, list_jobs, delete_jobs, list_results, gallery_link, pin_result, unpin_result or delete_result tools of the media MCP server are available.
---

# Jobs and earlier results of the media tools

Every call of `generate_image`, `edit_image`, `generate_video`, `extend_video` and `remix_video` runs as a job on the media server. The server keeps each job, and each result with its prompt, in its database, so they can be found again later, also after the server restarted. Users only ever see their own jobs and results.

## A job id instead of a result

A call answers with its result as usual. It answers with a job id (`job_...`) instead when it was called with `background` set to true, or when it took longer than the server waits for one call:

```
Started job job_3vQk9xYb2LmNpR7tWcZd1A (generate_video) in the background. Call check_job with job_id job_3vQk9xYb2LmNpR7tWcZd1A to get its result.
```

- Call `check_job` with that `job_id`. It waits up to `wait_seconds` (20 by default) for the job to end. A finished job answers with the result exactly as the tool would have: the image is shown, a video comes with its link. Treat it as that tool's result.
- A job that is still running answers `running`. Tell the user it is still being made, and check again later (each check waits again); do not start the same request again.
- A job that failed answers with the tool's error; a cancelled job says so.
- A call that ended without any answer (a connection error or a timeout, for example while the server restarted) usually still runs as a job. Call `list_jobs` with `state` set to `running`, then `check_job` with its id, instead of starting the same request again.
- Use `background` set to true when the user wants to go on chatting while a video is made, or asks for several things at once. Otherwise leave it out.

- "You already have ... jobs running" means that this call was not started. Tell the user, and offer to wait for one of the running jobs (`list_jobs` with `state` set to `running`) or to cancel one. Do not send the call again until one has ended.

## A refused request

When a model refuses a request for its content policy, the job fails and the request is sent to no other model. The error names the model, and the other one that could be asked. Tell the user, and ask. Only when the user says yes, call `retry_with_fallback` with the `job_id` from the error: it sends that one request to the other model and answers like the tool that was refused. When the other model refuses too, there is nothing left to try: say so.

## Stopping a job

`cancel_job` stops a job that is still running, only when the user asks to stop it. A video the model had already started may still be billed; the answer says so, and then tell the user.

## Earlier results

`list_results` lists the user's images and videos, newest first, from every chat: the handle, kind, model, the start of the prompt, when it was made and when it expires, what the gateway reported it cost (`null` when it did not say), whether it is pinned, and a link while the file is kept. Use it when the user refers to an earlier result ("the video from yesterday"). `kind` limits it to images or videos; `limit` sets how many (20 by default); for the next page pass the last handle of the page as `before`. A result that expired or was deleted stays listed, marked expired (and deleted) and without a link: it cannot be shown or edited any more, so offer to make it again.

## Gallery and pins

The gallery is a personal web page with all of the user's images and videos, where they can watch, download, pin and delete them, also when the chat is not available. `gallery_link` gives the link (offered only when the server has a public URL). Call it only when the user asks for the gallery or for all their results, or says that their link expired, and give the link copied exactly. Whoever has it sees and can delete all of the user's results: tell the user not to share it. When the user says that a link got into the wrong hands, call it with `end_earlier_links` set to true: all links they got before stop working at once.

`pin_result` with a `handle` keeps that result past its expiry, until it is unpinned or deleted; use it only when the user asks to keep a result. `unpin_result` gives it its original expiry back: when that time has passed, the result is deleted within a minute. `list_results` shows which results are pinned. The pins of all users share a size limit: when `pin_result` answers that pins are at their limit, tell the user, and offer to unpin or delete one of their pinned results first (`list_results` shows them); do not retry the pin as it is.

`delete_result` with a `handle` deletes that result for good, also a pinned one or one from another chat. Use it only when the user asks to delete a result, one call for each result the user named, and never to clean up on your own. When it is not clear which result is meant, show what `list_results` says about it and ask first: it cannot be undone.

A handle from another chat can be shown with its link, but `edit_image`, `generate_video`, `extend_video` and `remix_video` only take handles of the current chat: ask the user to attach that image in this chat to edit it. A video from another chat cannot be extended or remixed; offer to make a new one.

## The job list

`list_jobs` lists the user's jobs, newest first, with their state (`running`, `succeeded`, `failed`, `cancelled`), result handle or error. `state` limits it to one state, and `before` (the last job id of a page) gives the next page. `delete_jobs` removes finished jobs from the list, named by `job_ids` or all those that ended longer ago than `finished_older_than_hours`; it never deletes a running job or a result.

Leave the `user` argument of `list_results`, `list_jobs` and `delete_jobs` out: it is for the server's admin clients, and naming another user is refused.
