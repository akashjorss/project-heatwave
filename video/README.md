# Draft pitch video

`out/heatwave-accurate-silent.mp4` (1920×1080, 30 fps, 3:06), captions in `out/heatwave-accurate.srt`. The earlier cut,
`out/heatwave-draft-silent.mp4` (captions `out/heatwave-draft.srt`), differs only in the data scene, which shows placeholders.
The scene list, the voice-over and the sources are in `docs/video-script-open-track.md`.

It tells the story from the problem to the solution: the June 2026 heatwave, Golfech's limit and its stops, why the
cut always comes late, then what we built. Every scene is its own animated page, timed to the words of its line.
The deck is kept for the live pitch.

**No voice yet.** Piper TTS didn't install here (PyPI downloads ran at about 58 KB/s), so this cut is silent: the
voice-over lines are burned in as captions, and each scene lasts as long as its line would take to say.
Build with a voice (below) to time every scene to the recording.

The replay, backtest and summer scenes draw real data from `docs/video_data/` and RTE éCO2mix (`scenes/*_data.js`).
The title and pipeline curves are illustrative. Cost, tokens and the critic's score need a live run.

## Present it live

`scenes/present.html` turns the video into slides you talk over at your own pace: one slide per scene, one beat per
sentence of its line. A beat plays its animation in real time, then holds on a still frame until you advance.

```sh
cd video/scenes && python3 -m http.server 8765   # then open http://localhost:8765/present.html
```

`→`, `Space` or a click plays the next beat (press again to skip to its end); `←` steps back; `N` shows the line as
speaker notes; `F` is full screen; `?` lists the keys. It needs the local server, because browsers block a `file://`
page from driving its scene frames. `build.py` writes the beats it uses to `scenes/deck.js`.

## Files

| Path | What it is |
|---|---|
| `script.json` | The voice-over, one line per scene, which page each scene shows, and optional `min` / `tail` / `caption` |
| `scenes/*.html` | One page per scene. Each is a pure function of time (`window.seek(t)`), keyed to words with `K.W('word')` |
| `scenes/kit.js`, `scenes/motion.css` | Shared helpers (easing, self-drawing strokes, ranges, dimensions) and the visual language |
| `scenes/drawing.html` | The physics drawing, animated (`?mode=film` for the opener, `?mode=zoomB` for the Detail B close-up) |
| `scenes/fonts/` | Newsreader, Public Sans, JetBrains Mono and Arimo, served locally so renders never fall back |
| `build.py` | Synthesizes the voice (only lines that changed), times the scenes, writes `scenes/timing.js`, the captions and `scenes/index.html` |
| `scenes/present.html` | The presenter: the scenes as slides, advanced beat by beat |
| `render.mjs` | Steps headless Chrome through `scenes/index.html` frame by frame and pipes the frames to ffmpeg |

## Rebuild

Needs Google Chrome, Node 22+ and an ffmpeg with libx264 (`imageio-ffmpeg` ships one). The voice also needs `piper-tts`.

Silent, captioned cut (what is in `out/` now):

```sh
FF=/path/to/ffmpeg   # any ffmpeg with libx264
python3 -I video/build.py --silent
node video/render.mjs "file://$PWD/video/scenes/index.html" "$FF" video/out/heatwave-accurate-silent.mp4
```

With the Piper voice:

```sh
uv venv --python 3.12 .tts && uv pip install --python .tts/bin/python piper-tts imageio-ffmpeg
.tts/bin/python -m piper.download_voices en_US-lessac-high
python3 -I video/build.py .tts/bin/python en_US-lessac-high.onnx
FF=$(.tts/bin/python -c "import imageio_ffmpeg; print(imageio_ffmpeg.get_ffmpeg_exe())")
node video/render.mjs "file://$PWD/video/scenes/index.html" "$FF" video/out/heatwave-draft.mp4 --voice video/out/voice.wav
```

To check frames without encoding: add `--stills 3,20,60 --stills-dir /tmp/stills`.
