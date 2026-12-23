---
name: media-images
description: Use when the user asks to create, draw or design a picture, or to change, combine or retouch an image in the chat (an earlier result or an image the user attached), and the generate_image or edit_image tools of the media MCP server are available.
---

# Images with the media tools

`generate_image` and `edit_image` are tools of the media MCP server. They send the request to an image model behind the operator's gateway, show the resulting image in the chat, and name it with a handle (`img_...`) that later calls can use. The server keeps results for a limited time (7 days by default), only for the chat that made them.

## Which tool

- `generate_image` for a new picture: the user asks to create, draw, design or imagine something.
- `edit_image` for any change to an image that is already in the chat, an earlier result or an image the user attached. This includes implicit follow-ups such as "make it night time", "now in blue" or "remove the dog": edit the image, do not generate a new one, so that everything the user did not ask to change is kept.
- To combine images ("put the logo from the second image on the mug"), call `edit_image` with the image to change as `image` and the others in `reference_images`.
- For a video, clip or animation, use `generate_video` (the `media-video` skill), not these tools.

Make one call per request. Do not call again to offer variations the user did not ask for.

Both tools also take `background`: true answers at once with a job id, and `check_job` gives the result later. Leave it out to get the image directly. When a call answers with a job id instead of an image, or the user asks about an image from another chat or day (`list_results`), follow the `media-jobs` skill.

## Image references

`image`, each entry of `reference_images`, and `mask` take one of:

- `last`: the most recent image this server returned in this chat (for the current user when Open WebUI does not forward the chat id). It never means a video, and never an image the user attached.
- A handle such as `img_3f9a2c1b0d`, copied exactly from the text of an earlier result.
- The Open WebUI file URL of an image the user attached, `/api/v1/files/<id>/content`, as Open WebUI shows attached images to you (a full URL with scheme and host works too).

Nothing else is accepted: not a web URL, not base64 data, and not a video handle (`vid_...`). A handle that has expired or belongs to another chat is refused: ask the user to attach the image again, or use its file URL. Never make up a handle.

## Arguments

`generate_image`:

- `prompt` (required): the whole image, in detail: subject, setting, style, lighting, composition, and any text it must show, in quotes. The model sees only this prompt, not the chat, so repeat what matters from earlier turns.
- `aspect`: `1:1`, `16:9`, `9:16`, `4:3`, `3:4`, `3:2`, `2:3`, `4:5`, `5:4` or `21:9` (width:height). Pick it from the request: `16:9` or `21:9` for a banner or desktop wallpaper, `9:16` for a phone wallpaper or story, `3:4` or `4:5` for a portrait or poster. Leave it out when nothing hints at a shape; the model's default is then used. The gateway may map it to the nearest ratio the model supports.
- `quality`: `standard` (the default) or `high`, a slower and better model. Use `high` for fine detail or text in the image, or when the user asks for the best quality; leave it out otherwise.
- `reference_images`: images to take a style, character or object from. The new image is still generated from the prompt, so say in the prompt what to take from each reference ("the character from the first reference image").

`edit_image`:

- `prompt` (required): only the change to make; everything else is kept. The image to change is always the first image the model sees, then `reference_images` in order, so refer to them that way.
- `image` (required): the image to change.
- `reference_images`: other images to combine with it.
- `mask`: only when the user supplied a mask image. Transparent pixels mark the region to change; a mask without transparency is read as black and white, where white marks the region to change. It is resized to the image's size. Masked edits go to a mask-capable model; a server without one refuses them ("Masked edits are not enabled on this server"): then edit without the mask and describe the region in the prompt.

`edit_image` takes no `aspect` or `quality`. One call takes at most 14 input images by default (`image`, `reference_images` and `mask` together).

## Reading the result

A result is the image, shown to the user, and one line of text:

```
Created image img_3f9a2c1b0d with model-a.
Edited image img_8d01e47a2c with model-b (fallback after model-a failed: HTTP 402).
```

- The handle names the new image: use it (or `last`) for later edits. The user already sees the image; do not repeat it as a markdown image.
- The model that answered is named. A note in parentheses means the first model failed and the fallback model made the image; the result is still good to use, so do not call again because of it.
- To keep an image past its expiry, use `pin_result`; when the user asks for all their images, use `gallery_link` (both in the `media-jobs` skill).
- A large result is shown as a smaller preview, and the line says so: "Showing a 1024x576 preview of the 2048x1152 image; edits use the full image." Handles and edits always use the full image. When the line goes on with "Full image:" and a link, that link is a signed download of the full image that expires with the result: give it to the user, copied exactly, when they want the full resolution or a download.

## Errors

Errors are tool errors with a message.

- "... request refused: ... for its content policy" means that nothing was made and that the request went to no other model. Tell the user which model refused it. When the error names another model, ask whether to send the request there, and call `retry_with_fallback` with the job id from the error only after the user said yes. Never decide that for the user, and do not send the same request again.
- "Image request failed: ..." names the model that failed and why, and the fallback's reason when there is one. Tell the user in a sentence; call again at most once, and only when the reason looks temporary (a timeout, HTTP 5xx). Do not loop.
- An input error (an unknown or expired handle, no earlier image for `last`, a file that is not an image, an `aspect` not in the list, too many input images) says what is wrong: fix that argument and call again once, or ask the user for the image.
