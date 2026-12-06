# Media Manifest & Download

Media commands list downloadable attachments in a chat (`media manifest`) and download single files, albums, bulk selections, or story links (`media download`) with resumable transfers and clean sidecar removal.

## Sub-features

- `media-manifest` inventories media items by `--type`, `--since`, `--limit` with accurate byte size estimates.
- `media-download-single` downloads a single photo/video/voice/document by chat+ID or `t.me` link and picks the highest-resolution `PhotoSize`.
- `media-download-album` downloads all siblings of a `grouped_id` album via `--album` without redundant entity resolves.
- `media-sidecar-hygiene` leaves no stray `.part`, `.state`, or `.lock` files after a successful download.

## How to get to it (user POV)

- Run `tg --json media manifest CHAT [--type photo|video|voice|audio|document|round] [--limit N]`.
- Run `tg --json media download CHAT ID [--album] [--output DIR]` or `tg --json media download LINK [--album] [--output DIR]`.

## Driving it with verify-tgcli

Preconditions:

- `verify_tgcli.py doctor --accounts main` returned `ok: true`.
- A disposable scratch dir `/tmp/tgcli-verify-scratch-media` exists and is empty.

- **Manifest inventory.** Run `verify_tgcli.py probe --account main --profile-rpc --evidence "$TGCLI_VERIFY_EVIDENCE/media-manifest.json" -- --json media manifest me --limit 20`. Exit `0`; confirm every photo entry reports a non-null `size` matching its largest `PhotoSize`.
- **Single photo differential download.** Run `verify_tgcli.py diff-oracle --account main --chat me --limit 30 --download-photo --scratch-dir /tmp/tgcli-verify-scratch-media --evidence "$TGCLI_VERIFY_EVIDENCE/media-photo-diff.json"`. Exit `0`, `size_match: true`, `sha256_match: true`.
- **Album download & RPC efficiency.** Pick a message ID with `grouped_id` and run `verify_tgcli.py probe --account main --profile-rpc --evidence "$TGCLI_VERIFY_EVIDENCE/media-album.json" -- --json media download <chat> <id> --album --output /tmp/tgcli-verify-scratch-media/album`. Exit `0`, all album items present on disk, no duplicate entity resolution RPCs.
- **Sidecar hygiene check.** List `/tmp/tgcli-verify-scratch-media` recursively and verify zero `*.part`, `*.state`, or `*.lock` files remain.
- **Cleanup.** Run `verify_tgcli.py cleanup /tmp/tgcli-verify-scratch-media` and verify `$TGCLI_VERIFY_EVIDENCE/media-*.json` remain intact.

## Gotchas

- `media download` skips or refuses overwriting an existing file depending on flags; always point each run at a clean scratch directory.
- Measuring `bytes_downloaded` from `upload.GetFileRequest` reveals byte amplification (e.g., downloading thumbnail + full size, or re-downloading chunks). Always compare `bytes_downloaded` against final on-disk file size.
- Large video downloads can hit DC migration (`FileMigrateError`) or multi-megabyte transfers; bound test targets to small/medium real files (<5 MB) during routine verification.
