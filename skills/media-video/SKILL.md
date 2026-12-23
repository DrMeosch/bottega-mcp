---
name: media-video
description: Use when the user asks for a video, clip or animation, including animating an image that is in the chat, or to continue or change a video this server made, and the generate_video, extend_video or remix_video tools of the media MCP server are available.
---

# Video with the media tools

`generate_video` is a tool of the media MCP server. It sends the request to a video model behind the operator's gateway, waits until the video is ready, and returns a link to it with a handle (`vid_...`). The server offers the tool only when the operator configured a video model and a public URL for the links. Without the tool, tell the user that video generation is not available here; do not stand in for it with the image tools unless the user wants a still picture instead.

Some servers offer more, each only when the operator configured a model for it: `last_frame` and `reference_images` on `generate_video`, and the tools `extend_video` and `remix_video`. Use only the arguments and tools the server lists. When the user asks for one it does not offer, tell them this server cannot do it; do not stand in for it with another tool or argument.

## When to call it

- Only when the user asks for a video, clip or animation. For a still picture use `generate_image` (the `media-images` skill).
- A video takes minutes and costs much more than an image. Tell the user it will take a few minutes, and make one call per request: no variations, no second call while the first is running, and no retry of a failed video unless the user asks for one.

## Arguments

- `prompt` (required): the whole clip, in detail: subject, action, setting, camera movement, style, and any sound or speech (put spoken lines in quotes). The model sees only this prompt, not the chat.
- `image`: an optional starting frame. To animate an image in the chat, pass `last` (the most recent image this server returned in this chat), its handle (`img_...`), or the Open WebUI file URL of an image the user attached (`/api/v1/files/<id>/content`), and describe the motion in the prompt. A video handle (`vid_...`) is refused: a video cannot be the starting frame.
- `aspect`: `16:9` (landscape) or `9:16` (portrait, for a phone, story or reel). Leave it out when nothing hints at a shape; the model's default (usually `16:9`) is then used.
- `seconds`: the length, from 1 to the server's maximum (8 by default). Models accept only some lengths (Veo: 4, 6 or 8), so leave it out unless the user asks for a length, and then pick the nearest length the model accepts.
- `last_frame` (when listed): the frame the clip ends on, as the same kinds of reference as `image`. It needs `image` too: the clip goes from the first frame to the last. Describe the change between them in the prompt.
- `reference_images` (when listed): up to the listed number of images (usually 3) of a character, object or product that the clip must show unchanged, as the same kinds of reference as `image`. They cannot be combined with `image` or `last_frame`. Describe in the prompt what the referenced subject does.
- With `last_frame` or `reference_images`, Veo models make only 8-second clips: leave `seconds` out or pass 8.
- `background`: true answers at once with a job id while the video is made; get it later with `check_job`. Use it when the user wants to go on chatting meanwhile; leave it out to wait for the video.

## Continuing or changing a video

Both take a video this server made and still keeps, and make a new video with its own handle and link; the original stays as it was. Pass it as `video`: "last_video" (the most recent video this server returned in this chat) or its handle (`vid_...`). Images, `last` and attached files are refused. Each call takes minutes and costs like a new video: one call per request.

- `extend_video(video, prompt)`: continues the clip. Describe what happens next; the model decides how long the added part is (Veo: about 7 seconds).
- `remix_video(video, prompt)`: changes the clip as the prompt says ("make it night").

Only videos of some models can be extended or remixed, and only while the gateway still has them. An error that names the video's model or says its gateway id is not known means this video cannot be used: offer to make a new one with `generate_video` instead.

## Jobs and earlier videos

A video is a job on the server that goes on even when the chat stops waiting, and also across a restart of the server. When the call answers with a job id instead of a link (called with `background`, or when it took very long), call `check_job` with that id: once the video is ready it answers with the same line and link as the tool. A video from earlier, also from another chat or day, is found with `list_results` (with `kind` set to `video`). Details are in the `media-jobs` skill.

## Reading the result

A result is one line of text and no image:

```
Created video vid_5c2e9a71f0 with model-v. Video link for the user: https://media.example.org/images/vid_5c2e9a71f0?exp=...&sig=...
```

- The video is not shown in the chat by itself: give the link to the user as a markdown link, copied exactly. It is signed, so any change breaks it. It plays the video in the browser and expires with the result (after 7 days by default), so the user should download or pin a video they want to keep.
- A video the user wants to keep past its expiry can be pinned with `pin_result`; when the user asks for all their videos, use `gallery_link` (both in the `media-jobs` skill).
- The handle (`vid_...`) names the video. It cannot be passed to the image tools or as `image`, and `last` keeps meaning the last image, even after a video.
- A note in parentheses ("fallback after ... failed: ...") means the first model failed and the fallback model made the video; the result is still good to use.

## Errors

Errors are tool errors with a message.

- "... request refused: ... for its content policy" means that nothing was made and that the request went to no other model. Tell the user which model refused it. When the error names another model, ask whether to send the request there, and call `retry_with_fallback` with the job id from the error only after the user said yes. Never decide that for the user, and do not send the same request again.
- "Video request failed: ..." names the model that failed and why (a failed job, no video before the server's time limit, a result that is not a video), and the fallback's reason when there is one. Tell the user; do not call again on your own.
- An input error (`seconds` out of range, an `aspect` not in the list, an unknown handle, a file that is not an image) says what is wrong: fix that argument and call again once.
- "This server does not offer ...": the operator did not configure a model for that argument or tool. Tell the user; do not try another way.
