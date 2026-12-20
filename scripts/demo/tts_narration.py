"""High-quality Japanese or English narration for Dejima_web_Demo_v09.mp4 (cloud TTS).

The original video is never modified. Each scene is lengthened (its last frame held) when the narration needs
more time, so the speech is never sped up. A label "ナレーション：AI音声合成" / "Narration: AI-synthesized voice"
is burned in, and the first sentence says so too. With --lang en the Japanese subtitle band at the bottom is
covered and English subtitles are drawn in its place (the slides themselves are unchanged).

    python scripts/demo/tts_narration.py --service azure|openai|elevenlabs [--lang ja|en] [--sample] [--voice NAME] [--out FILE]

API keys are read from the environment or from a file under %LOCALAPPDATA%\\dejima\\tts\\ (never printed, never
stored in a shared folder):
    azure       AZURE_SPEECH_KEY + AZURE_SPEECH_REGION   or  azure.key ("<key>" first line, "<region>" second line)
    openai      OPENAI_API_KEY                           or  openai.key
    elevenlabs  ELEVENLABS_API_KEY                       or  elevenlabs.key
    edge        Microsoft Edge neural voices through the edge-tts package (no key; only the narration text is sent)
    sapi        Windows built-in voice: for testing the timing pipeline only
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import urllib.request
from pathlib import Path
from xml.sax.saxutils import escape

HERE = Path(__file__).resolve().parents[2]   # the repository root: source video and outputs live there (git-ignored)
SRC = HERE / "Dejima_web_Demo_v09.mp4"
KEYDIR = Path(os.environ.get("LOCALAPPDATA", "")) / "dejima" / "tts"
LEAD, TAIL = 0.5, 0.9           # silence before / after the narration within a scene (s)
LABEL = "ナレーション：AI音声合成"
FONT = "C\\:/Windows/Fonts/YuGothM.ttc"

# (scene start, scene end in the original video, narration). Technical terms are written the way they are read.
SCENES = [
    (0, 10, "このナレーションは、AI音声合成で作成しています。"
            "デジマ・ウェブは、既存のアプリケーションをそのまま使いながら、"
            "読み取りだけでなく、更新までを連携させる研究プロトタイプです。"),
    (10, 22, "主な貢献は四つです。"
             "ウェブアプリのリレーショナルビュー化、エスキューエルによる多段のビュー定義、"
             "データとビュー定義の変更の差分計算、"
             "そして、計画、承認、検証による、安全な更新の伝播です。"),
    (22, 34, "処理の流れを見てみましょう。"
             "ソースから読み取ったベースビューを起点に、エスキューエルで定義した派生ビューを経て、"
             "ターゲットへの書き込みに至ります。各段階では差分だけを計算し、下流へ順に伝えていきます。"),
    (34, 44, "ここからは応用例として、ドロップボックスの講義資料を、"
             "大学の学習管理システム、シーエルイーに登録する様子をご覧いただきます。"
             "ドロップボックスには第十回の資料がありますが、シーエルイーには、まだ第九回までしか登録されていません。"),
    (44, 54, "設定ファイルで、公開する範囲を、第九回から第十回に広げます。"
             "あわせて、新しく登録する資料は、学生には見えない状態にしておきます。"),
    (54, 65, "まず、メイクコマンドで、実行前の確認を行います。"
             "変更前と変更後の条件の違いから、新たに対象となるのは第十回だけだと分かります。"
             "登録済みの九件には、手を加えません。"),
    (65, 76, "計画を確認して承認すると、自動生成されたアダプターがブラウザを操作して資料を登録し、"
             "最後に読み直して、結果を検証します。"),
    (76, 85, "シーエルイーには、第十回の資料が、学生には非表示の状態で追加されました。"
             "既存の資料や公開設定は、そのまま保たれています。"),
    (85, 93, "もう一度同じコマンドを実行しても、差分がないため、何も書き込まれません。"
             "シーエルイーへのアクセスも省略されます。"),
    (93, 111, "このようにデジマ・ウェブは、データやビューの条件の変化を差分として捉え、"
              "既存のアプリケーションの間で、安全に伝えます。"
              "今後は、対象とするアプリケーションを広げるとともに、双方向の更新と、競合の解決に取り組んでいきます。"),
]
SAMPLE_SCENES = 1   # --sample: the first scene (about 20 s)

STYLE = ("ニュース番組のアナウンサーのように、はきはきとした標準的なテンポで読む日本語のナレーション。"
         "研究紹介・技術解説として落ち着いた声色を保ちつつ、間は短めにして間延びさせない。"
         "専門用語ははっきりと発音する。")

# English version: the same scenes, an English narration, and English subtitles over the Japanese subtitle band.
SCENES_EN = [
    (0, 10, "This narration was created with AI speech synthesis. "
            "Dejima-web is a research prototype that keeps existing applications as they are, "
            "and connects them not only for reading, but also for updates."),
    (10, 22, "There are four main contributions: relational views of web applications; "
             "multi-stage view definitions in SQL; incremental computation over changes to both data and view "
             "definitions; and safe update propagation, through planning, approval, and verification."),
    (22, 34, "Let's look at the processing flow. Starting from base views read from the sources, "
             "changes pass through derived views defined in SQL, and end as writes to the target. "
             "At each stage, only the deltas are computed and passed downstream."),
    (34, 44, "Next, as an application, we register lecture materials from Dropbox in CLE, "
             "the university's learning management system. Dropbox already holds the material for lecture ten, "
             "but CLE only has lectures up to nine."),
    (44, 54, "In the configuration file, we extend the published range from lecture nine to lecture ten. "
             "Newly registered materials are set to be hidden from students."),
    (54, 65, "First, a make command performs a dry run. Comparing the old and new conditions shows that "
             "only lecture ten is new. The nine registered documents are left untouched."),
    (65, 76, "Once the plan is reviewed and approved, the generated adapter drives the browser to register "
             "the document, and then reads it back to verify the result."),
    (76, 85, "Lecture ten has now been added to CLE, hidden from students. "
             "Existing documents and their visibility settings are unchanged."),
    (85, 93, "Running the same command again finds no differences, so nothing is written, "
             "and CLE is not even accessed."),
    (93, 111, "In this way, Dejima-web captures changes in data and view conditions as deltas, "
              "and propagates them safely between existing applications. "
              "Next, we will support more applications, as well as bidirectional updates and conflict resolution."),
]
# per scene: [(start within the original scene (s), subtitle)], following the timing of the Japanese subtitles
SUBS_EN = [
    [(0, "Extending read-centric tool integration to update propagation.")],
    [(0, "App-specific logic lives in definitions; a common engine handles the deltas.")],
    [(0, "Change detection, delta computation and downstream propagation, managed end to end.")],
    [(0, "Dropbox has the PDF for lecture 10. CLE has lectures up to 9.")],
    [(0, "Raise the range from lecture 9 to 10; new documents are registered hidden.")],
    [(0, "First, run a dry run."), (2, "One change; the nine existing documents are unchanged."),
     (5, "The plan inserts lecture 10 only.")],
    [(0, "The sync command presents the update plan."), (3, "CLE is updated only after the user approves."),
     (6, "Reading back after registration verifies the result.")],
    [(0, "On the real system, lecture 10 was added, hidden from students.")],
    [(0, "Repeating the operation never registers a document twice.")],
    [(0, "Deltas of data and conditions propagate safely between existing applications.")],
]
FOOTER_EN = ["Dejima-web v0.9  |  Bidirectional Integration of Personal Data and Applications"] * 3 + \
            ["Dejima-web v0.9  |  Reconstructed operation: not a recording of the real sites"] * 6 + \
            ["Dejima-web v0.9  |  Bidirectional Integration of Personal Data and Applications"]
STYLE_EN = ("Narration for a research introduction and technical explainer, read in clear, natural American English "
            "at the steady pace of a news anchor. Calm and confident; short pauses; pronounce technical terms "
            "such as SQL, CLE, Dropbox and dry run clearly.")
BAND = "0x12263e"          # the subtitle band colour of the original video (y = 630..720)
FONT_EN = "C\\:/Windows/Fonts/segoeui.ttf"

LANGS = {
    "ja": {"scenes": SCENES, "style": STYLE, "speed": "1.3", "label": LABEL, "font": FONT, "azure": "ja-JP-NanamiNeural",
           "subs": None, "code": "ja",
           "edge": "ja-JP-NanamiNeural", "edge_rate": "+10%"},
    "en": {"scenes": SCENES_EN, "style": STYLE_EN, "speed": "1.1", "label": "Narration: AI-synthesized voice",
           "font": FONT_EN, "azure": "en-US-AvaMultilingualNeural", "subs": SUBS_EN,
           "code": "en", "edge": "en-US-AvaNeural", "edge_rate": "+5%"},
}
L = LANGS["ja"]   # set in main()
SPEED = 1.3       # OpenAI speech speed (1.0 = default); env TTS_SPEED overrides the per-language default


def tool(name: str) -> str:
    p = shutil.which(name)
    if p:
        return p
    for c in (Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft/WinGet/Packages").glob(f"Gyan.FFmpeg*/*/bin/{name}.exe"):
        return str(c)
    sys.exit(f"{name} not found")


FFMPEG, FFPROBE = tool("ffmpeg"), tool("ffprobe")


def secret(env: str, fname: str, line: int = 0) -> str:
    v = os.environ.get(env)
    if v:
        return v.strip()
    f = KEYDIR / fname
    if f.exists():
        lines = f.read_text(encoding="utf-8-sig").splitlines()
        if len(lines) > line and lines[line].strip():
            return lines[line].strip()
    sys.exit(f"missing credential: set {env} or put it in {f} (line {line + 1})")


def post(url: str, headers: dict, body: bytes) -> bytes:
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            return r.read()
    except urllib.error.HTTPError as e:   # the error text of the service, never the request headers
        try:   # report only the error code / type: a service may echo part of the key in its message
            err = json.loads(e.read()).get("error", {})
            info = err.get("code") or err.get("type") or "" if isinstance(err, dict) else ""
        except Exception:
            info = ""
        sys.exit(f"TTS request failed: HTTP {e.code} {info}")


def synth_azure(text: str, voice: str | None) -> tuple[bytes, str]:
    key, region = secret("AZURE_SPEECH_KEY", "azure.key", 0), secret("AZURE_SPEECH_REGION", "azure.key", 1)
    voice = voice or L["azure"]
    ssml = (f'<speak version="1.0" xmlns="http://www.w3.org/2001/10/synthesis" '
            f'xmlns:mstts="https://www.w3.org/2001/mstts" xml:lang="{voice[:5]}"><voice name="{voice}">'
            f'<prosody rate="-6%">{escape(text)}</prosody></voice></speak>')
    audio = post(f"https://{region}.tts.speech.microsoft.com/cognitiveservices/v1",
                 {"Ocp-Apim-Subscription-Key": key, "Content-Type": "application/ssml+xml",
                  "X-Microsoft-OutputFormat": "riff-48khz-16bit-mono-pcm", "User-Agent": "tts-narration"},
                 ssml.encode("utf-8"))
    return audio, "wav"


def synth_openai(text: str, voice: str | None) -> tuple[bytes, str]:
    key = secret("OPENAI_API_KEY", "openai.key")
    body = {"model": "gpt-4o-mini-tts", "voice": voice or "sage", "input": text, "instructions": L["style"],
            "speed": SPEED, "response_format": "wav"}
    audio = post("https://api.openai.com/v1/audio/speech",
                 {"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
                 json.dumps(body, ensure_ascii=False).encode("utf-8"))
    return audio, "wav"


def synth_elevenlabs(text: str, voice: str | None) -> tuple[bytes, str]:
    key = secret("ELEVENLABS_API_KEY", "elevenlabs.key")
    if not voice:
        sys.exit("elevenlabs: pass --voice <voice id> (a voice from your voice library)")
    body = {"text": text, "model_id": "eleven_multilingual_v2", "language_code": L["code"],
            "voice_settings": {"stability": 0.6, "similarity_boost": 0.75, "style": 0.1, "speed": 0.95}}
    audio = post(f"https://api.elevenlabs.io/v1/text-to-speech/{voice}?output_format=mp3_44100_192",
                 {"xi-api-key": key, "Content-Type": "application/json", "Accept": "audio/mpeg"},
                 json.dumps(body, ensure_ascii=False).encode("utf-8"))
    return audio, "mp3"


def synth_edge(text: str, voice: str | None) -> tuple[bytes, str]:
    import asyncio
    import edge_tts   # pip install edge-tts
    with tempfile.TemporaryDirectory() as d:
        f = Path(d) / "s.mp3"
        asyncio.run(edge_tts.Communicate(text, voice or L["edge"], rate=L["edge_rate"]).save(str(f)))
        return f.read_bytes(), "mp3"


def synth_sapi(text: str, voice: str | None) -> tuple[bytes, str]:
    with tempfile.TemporaryDirectory() as d:
        wav, txt = Path(d) / "s.wav", Path(d) / "s.txt"
        txt.write_text(text, encoding="utf-8")
        ps = ("Add-Type -AssemblyName System.Speech; $s=New-Object System.Speech.Synthesis.SpeechSynthesizer;"
              f"$s.SelectVoice('{voice or 'Microsoft Haruka Desktop'}'); $s.SetOutputToWaveFile('{wav}');"
              f"$s.Speak([IO.File]::ReadAllText('{txt}',[Text.Encoding]::UTF8)); $s.Dispose()")
        subprocess.run(["powershell", "-NoProfile", "-Command", ps], check=True)
        return wav.read_bytes(), "wav"


SERVICES = {"edge": synth_edge, "azure": synth_azure, "openai": synth_openai, "elevenlabs": synth_elevenlabs, "sapi": synth_sapi}


def duration(path: Path) -> float:
    out = subprocess.run([FFPROBE, "-v", "error", "-show_entries", "format=duration", "-of",
                          "default=nw=1:nk=1", str(path)], capture_output=True, text=True, check=True).stdout
    return float(out.strip())


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--service", required=True, choices=SERVICES)
    ap.add_argument("--voice")
    ap.add_argument("--sample", action="store_true", help="only the first scene (about 20 s)")
    ap.add_argument("--lang", choices=LANGS, default="ja")
    ap.add_argument("--out")
    a = ap.parse_args()
    global L, SPEED
    L = LANGS[a.lang]
    SPEED = float(os.environ.get("TTS_SPEED", L["speed"]))
    scenes = L["scenes"][:SAMPLE_SCENES] if a.sample else L["scenes"]
    suffix = "_sample" if a.sample else ""
    tag = "TEST_sapi" if a.service == "sapi" else "TTS"
    out = Path(a.out) if a.out else HERE / f"Dejima_web_Demo_v09_{a.lang.upper()}_{tag}{suffix}.mp4"
    if out.resolve() == SRC.resolve():
        sys.exit("refusing to overwrite the original video")

    with tempfile.TemporaryDirectory() as d:
        d = Path(d)
        plan, t = [], 0.0
        for i, (s, e, text) in enumerate(scenes):
            audio, ext = SERVICES[a.service](text, a.voice)
            f = d / f"n{i:02}.{ext}"
            f.write_bytes(audio)
            dur = duration(f)
            length = max(e - s, LEAD + dur + TAIL)
            plan.append({"i": i, "src": (s, e), "new_start": round(t, 3), "len": round(length, 3),
                         "hold": round(length - (e - s), 3), "speech": round(dur, 2), "file": f})
            t += length
        for p in plan:
            print(f"scene {p['i']}: {p['src'][0]:>3}-{p['src'][1]:>3}s -> starts {p['new_start']:6.2f}s, "
                  f"{p['len']:5.2f}s (held +{p['hold']:.2f}s), narration {p['speech']:.2f}s")
        total = t

        def textfile(name: str, text: str) -> str:   # drawtext reads texts from files: no filtergraph escaping
            f = d / f"{name}.txt"
            f.write_text(text, encoding="utf-8")
            return str(f).replace("\\", "/").replace(":", "\\:")

        # video: each scene trimmed from the original and lengthened by holding its last frame, then the label
        vf, inputs = [], ["-i", str(SRC)]
        for p in plan:
            s, e = p["src"]
            chain = f"[0:v]trim={s}:{e},setpts=PTS-STARTPTS"
            if p["hold"] > 0.001:
                chain += f",tpad=stop_mode=clone:stop_duration={p['hold']}"
            if L["subs"]:   # cover the Japanese subtitle band; draw the subtitle(s) and footer of this scene
                chain += f",drawbox=x=0:y=630:w=iw:h=90:color={BAND}:t=fill"
                chain += (f",drawtext=fontfile='{L['font']}':textfile='{textfile(f'f{p['i']}', FOOTER_EN[p['i']])}':"
                          "fontsize=14:fontcolor=0xb4c3d4:x=46:y=692")
                subs = L["subs"][p["i"]]
                for k, (st, txt) in enumerate(subs):
                    en = subs[k + 1][0] if k + 1 < len(subs) else 1e6
                    chain += (f",drawtext=fontfile='{L['font']}':textfile='{textfile(f's{p['i']}_{k}', txt)}':"
                              f"fontsize=26:fontcolor=white:x=46:y=648:enable='between(t,{st},{en - 0.001})'")
            vf.append(chain + f"[v{p['i']}]")
        vf.append("".join(f"[v{p['i']}]" for p in plan) + f"concat=n={len(plan)}:v=1:a=0,"
                  f"drawtext=fontfile='{L['font']}':textfile='{textfile('label', L['label'])}':fontsize=18:"
                  "fontcolor=white:box=1:boxcolor=0x0b2236@0.85:boxborderw=7:x=w-tw-22:y=20[vout]")
        # audio: each narration cleaned (high-quality resampling, rumble cut, spectral denoise, a gentle gate that
        # lowers hiss in pauses by 18 dB without cutting word ends) and placed LEAD seconds into its (new) scene
        af, ain = [], []
        for p in plan:
            ain += ["-i", str(p["file"])]
            ms = int((p["new_start"] + LEAD) * 1000)
            af.append(f"[{p['i']}:a]aresample=48000:resampler=soxr:precision=28,aformat=channel_layouts=mono,"
                      "highpass=f=70,afftdn=nr=10:nf=-50:tn=1,"
                      "agate=threshold=0.006:ratio=3:range=0.125:attack=3:release=180,"
                      f"adelay={ms}[a{p['i']}]")
        af.append("".join(f"[a{p['i']}]" for p in plan) + f"amix=inputs={len(plan)}:normalize=0,"
                  f"apad=whole_dur={total:.3f}[aout]")
        narr = d / "narration.wav"
        subprocess.run([FFMPEG, "-hide_banner", "-loglevel", "error", "-y", *ain, "-filter_complex", ";".join(af),
                        "-map", "[aout]", "-c:a", "pcm_s24le", "-t", f"{total:.3f}", str(narr)], check=True)
        # loudness: two-pass, linear (a constant gain; no dynamic boosting of quiet passages / noise)
        meas = subprocess.run([FFMPEG, "-hide_banner", "-i", str(narr), "-af",
                               "loudnorm=I=-16:TP=-1.5:LRA=11:print_format=json", "-f", "null", "-"],
                              capture_output=True, text=True).stderr
        m = json.loads(meas[meas.rindex("{"):meas.rindex("}") + 1])
        norm = (f"loudnorm=I=-16:TP=-1.5:LRA=11:linear=true:measured_I={m['input_i']}:"
                f"measured_TP={m['input_tp']}:measured_LRA={m['input_lra']}:measured_thresh={m['input_thresh']}:"
                f"offset={m['target_offset']},aresample=48000:resampler=soxr")
        inputs += ["-i", str(narr)]
        vf.append(f"[1:a]{norm}[aout]")
        cmd = [FFMPEG, "-hide_banner", "-loglevel", "error", "-y", *inputs, "-filter_complex", ";".join(vf),
               "-map", "[vout]", "-map", "[aout]", "-c:v", "libx264", "-preset", "slow", "-crf", "18",
               "-pix_fmt", "yuv420p", "-r", "24", "-c:a", "aac", "-b:a", "192k", "-t", f"{total:.3f}",
               "-movflags", "+faststart", str(out)]
        subprocess.run(cmd, check=True)
        (out.with_suffix(".timing.json")).write_text(json.dumps(
            [{k: v for k, v in p.items() if k != "file"} for p in plan], ensure_ascii=False, indent=1),
            encoding="utf-8")
    print(f"saved: {out}  ({total:.1f} s)")


if __name__ == "__main__":
    main()
