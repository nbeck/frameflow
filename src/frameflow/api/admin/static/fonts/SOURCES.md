# Admin page fonts

Fallback fonts for the admin page (ADR-0015), served from `/admin/static/fonts/` so the page
makes no third-party request. Each file is the upstream file byte for byte, renamed only. Each
family's SIL Open Font License 1.1 text is beside it.

| File | Bytes | SHA-256 | Source |
|---|---|---|---|
| `figtree-semibold.woff2` | 23300 | `b97670d91f3d3410d2894700040460b13a2d18ce6fc921f972ece09ff451ea89` | github.com/erikdkennedy/figtree, tag v2.0.3 (commit be6cb018f2f93a9b1195f3dfd077123f718c65f8), `fonts/webfonts/Figtree-SemiBold.woff2` |
| `figtree-OFL.txt` | 4388 | `140d37233e7f3ce7313798befa9600893bcceaf41a55fa0fa5ad52f7f657a268` | same tag, `OFL.txt` |
| `charis-regular.woff2` | 312490 | `3c8db45ec0290a8b05250d221c2d42d85f34bcc5a149fcc646ca907edfc1048f` | software.sil.org/downloads/r/charis/Charis-7.000.zip (zip SHA-256 `e3237b1303c5d31af8f59b1d1914886c5e873b77c71390e4742fb3bc1c187666`), `Charis-7.000/web/Charis-Regular.woff2` |
| `charis-OFL.txt` | 4500 | `07b1a63504f43e26b07a8017cd5803da86badb1bc1432470869ec48ad76958ee` | same zip, `Charis-7.000/OFL.txt` |
| `nunito-wght.ttf` | 276932 | `bb55a5ca5c2042335b3991af27c4d0705d0ef41cac6164ac737fd8f2a1e85207` | github.com/googlefonts/nunito, commit 8c6a9bb9732545b9ed53f29ec5e1ab0ff53c4e6f, `fonts/variable/Nunito[wght].ttf` (upstream ships no woff2, so the TTF is served unchanged) |
| `nunito-OFL.txt` | 4385 | `580df76c95a1ec5ab878ceb25bb3d85c6a076804e9c970c8c6972aea775fdf65` | same commit, `OFL.txt` |

Charis's Reserved Font Names are "Charis" and "SIL". The file is unmodified, so the names may
stay. Any subsetting or conversion would make a Modified Version and must drop them.
