---
name: generate-image
description: Make or edit a raster image (illustration, photo, icon, sprite, banner, mockup) from a text description, optionally starting from pictures, using the site's shared ChatGPT image generation. Use when the user asks for an image to be drawn, generated, or edited; not for charts or diagrams, which code draws exactly.
---

# Generate an image

This site's mu-dsh draws images with its shared ChatGPT subscription. Run the
script in this skill's base directory with this Node.js:

```sh
{{node}} "<base directory>/generate-image.mjs" "PROMPT" -o images/fox.png
```

It prints the file it wrote and the prompt the image model actually used,
then exits. Show the result to the user with the `present` tool, which
previews it in the side panel.

Options:

- `-o FILE`: where to write it (default `./generated-image-<time>.png`).
- `--transparent`: a transparent background (PNG or WebP), for icons and sprites.
- `--format png | jpeg | webp`.
- `--image FILE`: a picture to edit or to match in style or content; repeat
  for several. Describe in the prompt what to keep and what to change.

Guidance:

- Write one detailed prompt: subject, composition, style, colors, lighting,
  and any text that must appear (quoted exactly). The image model rewrites
  vague prompts on its own.
- The prompt also decides the shape and detail: say "a wide banner", "a tall
  portrait poster" or "a square icon". `--size` and `--quality` exist, but
  this backend mostly goes by the prompt.
- One image per run, which takes from half a minute to two minutes. Every
  user shares the subscription's limits, so make the variants the user asks
  for, not speculative ones.
- For charts, diagrams, plots, or anything that must be exact, write code
  (matplotlib, Graphviz, SVG) instead.
- If it fails with "not signed in" or "expired", tell the user an
  administrator must run `sudo mu-dsh codex login`. A refusal about content
  policy means the prompt must change.
