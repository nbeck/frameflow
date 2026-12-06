# Asset Derivatives

Generated derivatives are display-ready versions of immutable originals.

## Why derivatives exist

Original photos may be too large, incorrectly oriented, inefficient to serve, or poorly matched to a display. Derivatives let FrameFlow optimize display delivery without modifying originals.

## Derivative types

Initial derivative types:

- thumbnail
- preview
- display image

Future derivative types:

- blurred low-resolution preview
- cropped display image
- letterboxed display image
- video poster frame

## Recipe model

A derivative should be tied to a recipe. A recipe describes the transformation inputs, such as:

- target width
- target height
- output format
- fit mode
- quality
- background strategy
- orientation behavior

When a recipe changes, existing derivatives created from the old recipe should be invalidated and regenerated.

## Rebuildability

Generated derivatives should be disposable. If the `generated/` directory is deleted, FrameFlow should be able to rebuild needed derivatives from originals and database records.

## Display JPEG (implemented)

The display endpoint (`GET /displays/{display_id}/photo`) serves a display JPEG, generated on first request and cached (`frameflow.derivatives.DisplayImageCache`).

| Recipe input | Value |
|---|---|
| Output format | JPEG, quality 85, RGB (alpha is dropped) |
| Fit | Longest edge at most `FRAMEFLOW_DISPLAY_MAX_EDGE` (default 1920); never upscaled |
| Orientation | EXIF orientation applied (`ImageOps.exif_transpose`). pillow-heif already rotates HEIC on open and resets the tag, so HEIC is rotated exactly once |
| JPEG sources | Decoded at a reduced scale with `Image.draft` when that still covers the target size |

Layout, under `FRAMEFLOW_GENERATED_PATH` (default `data/generated`, which must be outside the photo library):

```
display/max<edge>-q85-v<recipe version>/<library_id>/<shard>/<id>.jpg
```

`<id>` is `Photo.id`. For a local photo that is the content hash, so an edited file gets a new JPEG. The shard is the first two characters of the ID's hash part: `<id[:2]>` for a local photo, and `3f` for a reference photo `ck-3f9a…` (ADR-0013). Before RM2b there was no `<library_id>/` level; at startup, files in that old layout (`<xx>/<64 hex>.jpg` directly under the recipe folder) are moved into `default/<xx>/`. A file that cannot be moved is left in place and re-rendered on its next display. The recipe is part of the path: changing the maximum edge or bumping the recipe version writes to a new folder, and old folders can be deleted. Files are written to a temporary file and renamed, so a file that exists is complete. A cache hit only checks that the file exists.

Undecodable originals are skipped by the endpoint and listed in `GET /status` under `display_failures` (in memory, cleared on restart). Not implemented yet: pruning JPEGs of removed photos, and pre-rendering after sync.

## Validation

A generated derivative is valid only if:

- the source original exists
- the recipe version matches
- the generated file exists
- the generated file can be decoded
- dimensions match the recipe expectation or documented fit behavior
