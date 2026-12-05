"""Build the video's timeline, word timings, voice track and captions.

Usage: python3 -I video/build.py <python-with-piper> <voice.onnx>
       python3 -I video/build.py --silent

Writes video/scenes/timing.js (when each word of each line is spoken, which the
scenes key their animation to), video/scenes/index.html (the master page that
render.mjs steps through), video/out/heatwave-draft.srt, and with a voice
video/out/vo/*.wav and video/out/voice.wav. Only changed lines are re-synthesized.
--silent skips the voice: each line takes as long as it would to say at
WORDS_PER_S, and the lines are burned in as captions.
"""
import array, json, pathlib, re, subprocess, sys, wave

ROOT = pathlib.Path(__file__).resolve().parent
SCENES, OUT = ROOT / "scenes", ROOT / "out"
FADE, VO_AT, TAIL = 0.6, 0.9, 0.8  # crossfade, voice start inside a scene, default hold after a line
RATE = 22050
WORDS_PER_S = 2.7   # narration pace used when there is no voice
SENTENCE_GAP = 0.3  # pause between sentences, matches piper's --sentence-silence
FONTS = '<link rel="stylesheet" href="fonts/fonts.css">'


def synth(py, voice, text, path):
    stamp = path.with_suffix(".txt")
    if path.exists() and stamp.exists() and stamp.read_text() == text:
        return
    subprocess.run([py, "-m", "piper", "-m", voice, "-f", str(path), "--length-scale", "1.04",
                    "--sentence-silence", str(SENTENCE_GAP)], input=text, text=True, check=True, capture_output=True)
    stamp.write_text(text)


def read_wav(path):
    with wave.open(str(path)) as w:
        assert w.getnchannels() == 1 and w.getsampwidth() == 2, path
        rate, data = w.getframerate(), array.array("h", w.readframes(w.getnframes()))
    if rate != RATE:  # nearest-sample resample; piper voices are 22.05 kHz, so this rarely runs
        data = array.array("h", (data[int(i * rate / RATE)] for i in range(int(len(data) * RATE / rate))))
    return data


def srt_time(t):
    ms = int(round(t * 1000))
    return f"{ms // 3600000:02}:{ms // 60000 % 60:02}:{ms // 1000 % 60:02},{ms % 1000:03}"


def word_times(text, length):
    """Sentences, and (word, start) pairs, spread over `length` seconds by character share.
    Exact for the silent cut; an estimate within each sentence when there is a voice."""
    sentences = [s.strip() for s in re.findall(r"[^.?!]+[.?!]", text)] or [text]
    speak = length - SENTENCE_GAP * (len(sentences) - 1)
    chars = sum(len(s) for s in sentences)
    t, out, spans = 0.0, [], []
    for s in sentences:
        d = speak * len(s) / chars
        pos = 0
        for m in re.finditer(r"\S+", s):
            out.append((m.group(), round(t + d * m.start() / len(s), 3)))
        spans.append((t, t + d, s))
        t += d + SENTENCE_GAP
    return spans, out


def main(py=None, voice=None):
    silent = py is None
    script = json.loads((ROOT / "script.json").read_text())["scenes"]
    OUT.mkdir(exist_ok=True)
    t, timeline, track, cues, timing, deck = 0.0, [], array.array("h"), [], {}, []
    for sc in script:
        n_sent = len(re.findall(r"[^.?!]+[.?!]", sc["text"])) or 1
        if silent:
            vo_len = len(sc["text"].split()) / WORDS_PER_S + SENTENCE_GAP * (n_sent - 1)
        else:
            (OUT / "vo").mkdir(exist_ok=True)
            wav = OUT / "vo" / f"{sc['id']}.wav"
            synth(py, voice, sc["text"], wav)
            vo = read_wav(wav)
            vo_len = len(vo) / RATE
            at = int((t + VO_AT) * RATE)
            if len(track) < at + len(vo):
                track.extend(array.array("h", [0]) * (at + len(vo) - len(track)))
            track[at:at + len(vo)] = vo
        length = max(sc.get("min", 0), VO_AT + vo_len + sc.get("tail", TAIL) + FADE)
        timeline.append({"id": sc["id"], "page": sc["page"], "start": round(t, 3), "length": round(length, 3)})
        spans, words = word_times(sc["text"], vo_len)
        timing[sc["id"]] = [[w, round(VO_AT + s, 3)] for w, s in words]
        deck.append({**timeline[-1], "lines": [[round(VO_AT + a, 3), round(VO_AT + b, 3), s] for a, b, s in spans]})
        if sc.get("caption", True):
            cues += [(t + VO_AT + a, t + VO_AT + b, s) for a, b, s in spans]
        t += length - FADE
    total = timeline[-1]["start"] + timeline[-1]["length"]
    if not silent:
        track.extend(array.array("h", [0]) * (int(total * RATE) - len(track)))
        with wave.open(str(OUT / "voice.wav"), "wb") as w:
            w.setnchannels(1); w.setsampwidth(2); w.setframerate(RATE); w.writeframes(track.tobytes())
    (OUT / "heatwave-draft.srt").write_text("".join(
        f"{i}\n{srt_time(a)} --> {srt_time(b)}\n{s}\n\n" for i, (a, b, s) in enumerate(cues, 1)))
    (SCENES / "timing.js").write_text(f"window.TIMING={json.dumps(timing, ensure_ascii=False)};\n")
    (SCENES / "deck.js").write_text(f"window.DECK={json.dumps(deck, ensure_ascii=False)};\n")  # for present.html
    caps = json.dumps([[round(a, 3), round(b, 3), s] for a, b, s in cues], ensure_ascii=False) if silent else "[]"
    frames = "".join(f'<iframe id="s{i}" src="{s["page"]}" style="z-index:{i}"></iframe>' for i, s in enumerate(timeline))
    (SCENES / "index.html").write_text(f"""<!DOCTYPE html><html><head><meta charset="utf-8">{FONTS}<style>
* {{ margin: 0 }} body {{ width: 1920px; height: 1080px; overflow: hidden; background: #17202B }}
iframe {{ position: absolute; inset: 0; width: 1920px; height: 1080px; border: 0; opacity: 0 }}
#cap {{ position: absolute; z-index: 99; left: 50%; bottom: 40px; transform: translateX(-50%); max-width: 1500px; padding: 10px 26px;
  border-radius: 12px; background: rgba(23,32,43,.86); color: #F3EEE3; font: 400 32px/1.35 'Public Sans', sans-serif; text-align: center; text-wrap: balance }}
#cap:empty {{ display: none }}
</style></head><body>{frames}<p id="cap"></p><script>
const TL={json.dumps(timeline)}, FADE={FADE}, F=TL.map((s,i)=>document.getElementById('s'+i)), CAPS={caps}, cap=document.getElementById('cap');
window.TOTAL={total:.3f};
window.ready=Promise.all(F.map(f=>new Promise(r=>f.contentDocument&&f.contentDocument.readyState==='complete'&&f.contentDocument.URL!=='about:blank'?r():f.addEventListener('load',r))))
 .then(()=>Promise.all(F.map(f=>f.contentDocument.fonts.ready))).then(()=>new Promise(r=>setTimeout(r,2000)))
 .then(()=>Promise.all([document.fonts.ready,...F.map(f=>f.contentDocument.fonts.ready)])).then(()=>{{F.forEach(f=>f.style.display='none');return true}});
window.seek=t=>{{TL.forEach((s,i)=>{{const local=t-s.start,f=F[i];
  if(local<0||local>s.length){{f.style.display='none';return}}
  f.style.display='block';const p=Math.min(1,local/FADE);f.style.opacity=p;
  f.contentWindow.seek(local)}});
 const c=CAPS.find(c=>t>=c[0]&&t<c[1]);cap.textContent=c?c[2]:'';
 return new Promise(r=>requestAnimationFrame(()=>requestAnimationFrame(()=>r(true))))}};
</script></body></html>""")
    print(f"{len(timeline)} scenes, {total:.1f} s")
    for s in timeline:
        print(f"  {s['start']:6.1f}  {s['length']:5.1f}  {s['id']}")


if __name__ == "__main__":
    main() if sys.argv[1:] == ["--silent"] else main(*sys.argv[1:3])
