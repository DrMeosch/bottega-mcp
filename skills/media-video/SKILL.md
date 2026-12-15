---
name: media-video
description: Use when the user asks for a video, clip or animation, including animating an image that is in the chat, and the generate_video tool of the media MCP server is available.
---

# Video with the media tools

`generate_video` is a tool of the media MCP server. It sends the request to a video model behind the operator's gateway, waits until the video is ready, and returns a link to it with a handle (`vid_...`). The server offers the tool only when the operator configured a video model and a public URL for the links. Without the tool, tell the user that video generation is not available here; do not stand in for it with the image tools unless the user wants a still picture instead.

## When to call it

- Only when the user asks for a video, clip or animation. For a still picture use `generate_image` (the `media-images` skill).
- A video takes minutes and costs much more than an image. Tell the user it will take a few minutes, and make one call per request: no variations, no second call while the first is running, and no retry of a failed video unless the user asks for one.

## Arguments

- `prompt` (required): the whole clip, in detail: subject, action, setting, camera movement, style, and any sound or speech (put spoken lines in quotes). The model sees only this prompt, not the chat.
- `image`: an optional starting frame. To animate an image in the chat, pass `last` (the most recent image this server returned in this chat), its handle (`img_...`), or the Open WebUI file URL of an image the user attached (`/api/v1/files/<id>/content`), and describe the motion in the prompt. A video handle (`vid_...`) is refused: a video cannot be the starting frame.
- `aspect`: `16:9` (landscape) or `9:16` (portrait, for a phone, story or reel). Leave it out when nothing hints at a shape; the model's default (usually `16:9`) is then used.
- `seconds`: the length, from 1 to the server's maximum (8 by default). Models accept only some lengths (Veo: 4, 6 or 8), so leave it out unless the user asks for a length, and then pick the nearest length the model accepts.
- `background`: true answers at once with a job id while the video is made; get it later with `check_job`. Use it when the user wants to go on chatting meanwhile; leave it out to wait for the video.

## Jobs and earlier videos

A video is a job on the server that goes on even when the chat stops waiting, and also across a restart of the server. When the call answers with a job id instead of a link (called with `background`, or when it took very long), call `check_job` with that id: once the video is ready it answers with the same line and link as the tool. A video from earlier, also from another chat or day, is found with `list_results` (with `kind` set to `video`). Details are in the `media-jobs` skill.

## Reading the result

A result is one line of text and no image:

```
Created video vid_5c2e9a71f0 with model-v. Video link for the user: https://media.example.org/images/vid_5c2e9a71f0?exp=...&sig=...
```

- The video is not shown in the chat by itself: give the link to the user as a markdown link, copied exactly. It is signed, so any change breaks it. It plays the video in the browser and expires with the result (after 7 days by default), so the user should download or pin a video they want to keep.
- When the line ends with "Gallery of all your results:" and a link, that is the user's personal gallery, where the user can also watch and download the video. A video the user wants to keep past its expiry can be pinned with `pin_result` (the `media-jobs` skill).
- The handle (`vid_...`) names the video. It cannot be passed to the image tools or as `image`, and `last` keeps meaning the last image, even after a video.
- A note in parentheses ("fallback after ... failed: ...") means the first model failed and the fallback model made the video; the result is still good to use.

## Errors

Errors are tool errors with a message.

- "Video request failed: ..." names the model that failed and why (a failed job, no video before the server's time limit, a result that is not a video), and the fallback's reason when there is one. Tell the user; do not call again on your own.
- An input error (`seconds` out of range, an `aspect` not in the list, an unknown handle, a file that is not an image) says what is wrong: fix that argument and call again once.
