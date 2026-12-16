# Reelify

Convert an X (Twitter) video link into a Facebook Reel-ready MP4.

Paste a link, pick a framing, download the file, then upload it to Facebook yourself.

## Output spec

| Property | Value |
| --- | --- |
| Resolution | 1080×1920 (9:16) |
| Frame rate | 30 fps |
| Video | H.264 High, yuv420p, CRF 20, max 8 Mbps |
| Audio | AAC 128 kbps, 48 kHz stereo (silent track added if source has none) |
| Container | MP4 with `faststart` |
| Max length | 90 s default, adjustable up to 180 s in the UI |

Framing modes: **blurred background** (default, keeps the full frame), **crop to fill**, **black bars**.

## Run locally

Requires Python 3.10+ and [ffmpeg](https://ffmpeg.org/) on your PATH.

```bash
pip install -r requirements.txt
python app.py
# open http://localhost:5000
```

## Deploy on Render (free tier)

Render's native Python runtime has no ffmpeg, so this deploys with the included `Dockerfile`.

1. Push this repo to GitHub.
2. On Render: **New → Web Service**, connect the repo, instance type **Free**.
3. Under **Environment**, add `APP_PASSWORD` with a password of your choice.
4. Deploy. Open the URL and log in with any username and your `APP_PASSWORD`.

`render.yaml` is included if you prefer Blueprint setup.

### Environment variables

| Variable | Purpose |
| --- | --- |
| `APP_PASSWORD` | HTTP basic-auth password. Set this on any public deployment. |
| `YTDLP_COOKIES` | Optional. Netscape-format cookies text, used if X blocks the server's IP. Use a throwaway account. |
| `PORT` | Set automatically by Render. |

### Free-tier limitations

- X may block datacenter IPs; downloads can fail without `YTDLP_COOKIES`.
- Free instances have very little CPU, so conversion is slow (minutes for a 60 s video).
- One conversion runs at a time (512 MB RAM limit).
- The service sleeps after 15 minutes idle; the first request after that is slow.
- Files are temporary: finished jobs are deleted after 30 minutes and disk resets on restart.

If downloads break, update yt-dlp: `pip install -U yt-dlp` (or redeploy to rebuild the image).

## Disclaimer

Only download and repost videos you own or have permission to use. Respect the terms of X, Facebook, and the content's copyright holder. The authors are not responsible for misuse.

## License

[MIT](LICENSE)

