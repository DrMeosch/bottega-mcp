// The bottega-mcp studio's script: checks the files of a form before they are sent, and the mask editor of
// the edit form. The forms work without it; it only adds to them. No other script, no request of its own.
"use strict";

(() => {
  // The largest mask the editor draws (some browsers refuse a larger canvas); the server scales a mask
  // to the image's size.
  const MAX_MASK_PIXELS = 16777216;
  const MASK_FIELD = "mask_file";
  // The color the painted region shows in (its red, green and blue).
  const PAINT = [0xff, 0x2d, 0x6f];
  const WHITE = [0xff, 0xff, 0xff];
  // The name of the buttons that show other results to pick: they send the form only to show it again.
  const SHOW = "show";

  for (const form of document.querySelectorAll("form[data-studio]")) {
    setUp(form);
  }

  function setUp(form) {
    const maxBytes = Number(form.dataset.maxBytes);
    const maxFiles = Number(form.dataset.maxFiles);
    const problem = form.querySelector("[data-problem]");
    const submit = form.querySelector("[data-submit]");
    const mask = form.querySelector("[data-mask]");
    const editor = mask ? maskEditor(form, mask) : null;
    let sending = false;

    const show = (message) => {
      problem.textContent = message;
      problem.hidden = !message;
    };
    const release = () => {
      sending = false;
      submit.disabled = false;
    };

    for (const input of form.querySelectorAll("input[type=file]")) {
      input.addEventListener("change", () => show(filesProblem(form, maxBytes, maxFiles)));
    }
    form.addEventListener("submit", (event) => {
      if (sending) {
        event.preventDefault();
        return;
      }
      const message = filesProblem(form, maxBytes, maxFiles);
      show(message);
      if (message) {
        event.preventDefault();
        return;
      }
      if (event.submitter && event.submitter.name === SHOW) {
        // Other results to pick: the form comes back as it is, without a job (and without the painting).
        return;
      }
      sending = true;
      submit.disabled = true;
      if (editor && editor.painted()) {
        // The painted region is sent as the mask file: drawn first, then the form is sent.
        event.preventDefault();
        editor
          .attach()
          .then(() => form.submit())
          .catch(() => {
            release();
            show("The painted region could not be prepared. Upload a mask image instead.");
          });
      }
    });
    // A page restored from the browser's history is sent again as new.
    window.addEventListener("pageshow", release);
  }

  // Why the files chosen in `form` are refused, or "" when they are not: the same limits as the server's.
  function filesProblem(form, maxBytes, maxFiles) {
    let count = 0;
    for (const input of form.querySelectorAll("input[type=file]")) {
      for (const file of input.files) {
        if (file.size > maxBytes) {
          return `${file.name} is larger than ${megabytes(maxBytes)}.`;
        }
      }
      if (input.name !== MASK_FIELD) {
        count += input.files.length;
      }
    }
    return count > maxFiles ? `Send at most ${maxFiles} images with one request.` : "";
  }

  function megabytes(bytes) {
    return `${Math.round((bytes / 1024 / 1024) * 10) / 10} MB`;
  }

  // The mask editor: paint the region to change over the image to edit.
  function maskEditor(form, fieldset) {
    const editor = fieldset.querySelector("[data-editor]");
    const wait = fieldset.querySelector("[data-editor-wait]");
    const image = fieldset.querySelector("[data-editor-image]");
    const canvas = fieldset.querySelector("[data-editor-canvas]");
    const size = fieldset.querySelector("[data-editor-size]");
    const undoButton = fieldset.querySelector("[data-editor-undo]");
    const clearButton = fieldset.querySelector("[data-editor-clear]");
    const toolButtons = fieldset.querySelectorAll("[data-tool]");
    const maskInput = form.querySelector(`input[name=${MASK_FIELD}]`);
    const sourceFile = form.querySelector("input[name=image_file]");
    const sourcePicks = form.querySelectorAll("input[name=image][data-source]");
    const context = canvas.getContext("2d");

    // Each stroke: whether it erases, its width as a share of the image's width, and its points as shares
    // of the image's width and height. So it is drawn the same at any size.
    let strokes = [];
    const past = [];
    let erasing = false;
    let current = null;
    let pointer = null;
    let blobUrl = null;

    const changed = () => {
      undoButton.disabled = past.length === 0;
      clearButton.disabled = strokes.length === 0;
    };
    const remember = () => {
      past.push(strokes.slice());
      changed();
    };

    // --- the image painted on ------------------------------------------------------------------------

    const source = () => {
      if (sourceFile && sourceFile.files.length) {
        if (blobUrl) URL.revokeObjectURL(blobUrl);
        blobUrl = URL.createObjectURL(sourceFile.files[0]);
        return blobUrl;
      }
      const picked = Array.from(sourcePicks).find((pick) => pick.checked);
      return picked ? picked.dataset.source : "";
    };
    const load = () => {
      const url = source();
      strokes = [];
      past.length = 0;
      changed();
      if (!url) {
        image.removeAttribute("src");
        editor.hidden = true;
        wait.hidden = false;
        return;
      }
      image.src = url;
    };
    image.addEventListener("load", () => {
      editor.hidden = false;
      wait.hidden = true;
      resize();
    });
    image.addEventListener("error", () => {
      editor.hidden = true;
      wait.hidden = false;
    });
    if (sourceFile) sourceFile.addEventListener("change", load);
    for (const pick of form.querySelectorAll("input[name=image]")) pick.addEventListener("change", load);

    // --- drawing ---------------------------------------------------------------------------------------

    const resize = () => {
      const ratio = window.devicePixelRatio || 1;
      const width = Math.max(1, Math.round(canvas.clientWidth * ratio));
      const height = Math.max(1, Math.round(canvas.clientHeight * ratio));
      if (canvas.width !== width || canvas.height !== height) {
        canvas.width = width;
        canvas.height = height;
      }
      // At once: a canvas of a new size is blank until drawn again.
      showMask();
    };
    new ResizeObserver(resize).observe(canvas);

    // The strokes in black and white, as the mask is sent: white where the brush painted and the eraser did
    // not take it away again.
    const render = (target, width, height) => {
      target.fillStyle = "#000";
      target.fillRect(0, 0, width, height);
      for (const stroke of strokes) trace(target, stroke, width, height, "#fff", "#000");
    };
    const trace = (target, stroke, width, height, paint, erase) => {
      target.lineCap = "round";
      target.lineJoin = "round";
      target.lineWidth = stroke.width * width;
      target.strokeStyle = target.fillStyle = stroke.erase ? erase : paint;
      const [first, ...rest] = stroke.points;
      target.beginPath();
      if (rest.length === 0) {
        target.arc(first[0] * width, first[1] * height, target.lineWidth / 2, 0, 2 * Math.PI);
        target.fill();
        return;
      }
      target.moveTo(first[0] * width, first[1] * height);
      for (const [x, y] of rest) target.lineTo(x * width, y * height);
      target.stroke();
    };
    // The screen shows the mask itself, drawn as it is sent and colored where it is white: what is seen is
    // what is sent. Its soft edge turns clear below the middle grey, where the server's mask ends too, so the
    // grey left where the eraser's edge met the brush's (no region in the mask) shows nothing either.
    const drawn = document.createElement("canvas");
    const drawnContext = drawn.getContext("2d", { willReadFrequently: true });
    let frame = 0;
    const redraw = () => {
      if (!frame) frame = requestAnimationFrame(showMask);
    };
    const showMask = () => {
      frame = 0;
      const { width, height } = canvas;
      if (drawn.width !== width || drawn.height !== height) {
        drawn.width = width;
        drawn.height = height;
      }
      render(drawnContext, width, height);
      const shown = drawnContext.getImageData(0, 0, width, height);
      const pixels = shown.data;
      const light = new Uint8Array(width * height);
      for (let at = 0; at < light.length; at += 1) light[at] = pixels[at * 4];
      // The region's border is drawn white, about a CSS pixel wide, so that the region shows on an image of
      // any color (the paint's own color may be the image's).
      const step = Math.max(1, Math.round(window.devicePixelRatio || 1));
      const outside = (at) => light[at] < 128;
      for (let y = 0; y < height; y += 1) {
        for (let x = 0; x < width; x += 1) {
          const at = y * width + x;
          const index = at * 4;
          const border =
            !outside(at) &&
            ((x >= step && outside(at - step)) ||
              (x + step < width && outside(at + step)) ||
              (y >= step && outside(at - step * width)) ||
              (y + step < height && outside(at + step * width)));
          const color = border ? WHITE : PAINT;
          pixels[index] = color[0];
          pixels[index + 1] = color[1];
          pixels[index + 2] = color[2];
          pixels[index + 3] = border ? 255 : Math.min(255, Math.max(0, (light[at] - 96) * 4));
        }
      }
      context.putImageData(shown, 0, 0);
    };

    const point = (event) => {
      const box = canvas.getBoundingClientRect();
      const x = (event.clientX - box.left) / box.width;
      const y = (event.clientY - box.top) / box.height;
      return [Math.min(1, Math.max(0, x)), Math.min(1, Math.max(0, y))];
    };

    canvas.addEventListener("pointerdown", (event) => {
      if (pointer !== null || (event.pointerType === "mouse" && event.button !== 0)) return;
      event.preventDefault();
      pointer = event.pointerId;
      canvas.setPointerCapture(pointer);
      remember();
      current = {
        erase: erasing,
        width: Number(size.value) / canvas.getBoundingClientRect().width,
        points: [point(event)],
      };
      strokes = [...strokes, current];
      redraw();
      changed();
    });
    canvas.addEventListener("pointermove", (event) => {
      if (event.pointerId !== pointer || current === null) return;
      event.preventDefault();
      const events = event.getCoalescedEvents ? event.getCoalescedEvents() : [];
      for (const each of events.length ? events : [event]) current.points.push(point(each));
      redraw();
    });
    const end = (event) => {
      if (event.pointerId !== pointer) return;
      pointer = null;
      current = null;
    };
    canvas.addEventListener("pointerup", end);
    canvas.addEventListener("pointercancel", end);
    canvas.addEventListener("lostpointercapture", end);

    // --- the toolbar -----------------------------------------------------------------------------------

    for (const button of toolButtons) {
      button.addEventListener("click", () => {
        erasing = button.dataset.tool === "eraser";
        for (const other of toolButtons) other.setAttribute("aria-pressed", String(other === button));
      });
    }
    undoButton.addEventListener("click", () => {
      if (!past.length) return;
      strokes = past.pop();
      redraw();
      changed();
    });
    clearButton.addEventListener("click", () => {
      if (!strokes.length) return;
      remember();
      strokes = [];
      redraw();
      changed();
    });

    // --- the mask sent -----------------------------------------------------------------------------------

    // Whether a region is painted (a stroke of the brush that the eraser may not have undone wholly; the
    // server finds a mask without any region and says so).
    const painted = () => !editor.hidden && strokes.some((stroke) => !stroke.erase);

    // Draw the mask at the image's own size (white: the region to change) and put it in the mask field. The
    // size is the image's as shown, upright: the server turns a photo stored turned (EXIF) the same way.
    const attach = () => {
      let width = image.naturalWidth;
      let height = image.naturalHeight;
      const scale = Math.min(1, Math.sqrt(MAX_MASK_PIXELS / (width * height)));
      width = Math.max(1, Math.round(width * scale));
      height = Math.max(1, Math.round(height * scale));
      const mask = document.createElement("canvas");
      mask.width = width;
      mask.height = height;
      render(mask.getContext("2d"), width, height);
      return new Promise((resolve, reject) => {
        mask.toBlob((blob) => {
          if (!blob) {
            reject(new Error("no mask"));
            return;
          }
          const files = new DataTransfer();
          files.items.add(new File([blob], "mask.png", { type: "image/png" }));
          maskInput.files = files.files;
          resolve();
        }, "image/png");
      });
    };

    load();
    return { painted, attach };
  }
})();
