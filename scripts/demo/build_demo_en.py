"""Build the English demo video from English slides (no Japanese overlay): docs/media/Dejima_web_Demo_v09_EN.mp4.

The slides re-create the design of the Japanese demo (Dejima_web_Demo_v09.mp4) in HTML and are rendered with Playwright
(1920 x 1080). Each cue is one narration sentence = one subtitle = one TTS call, so slides, speech and subtitles are
aligned by construction. All text is English; CLE document titles and file names are shown in English translation
(the real CLE documents and files are not changed).

    python scripts/demo/build_demo_en.py [--voice en-US-AvaNeural] [--rate +5%] [--keep-frames DIR]

Narration: Microsoft Edge neural voices through the edge-tts package (no API key; only the narration text is sent).
Outputs: docs/media/Dejima_web_Demo_v09_EN.{mp4,srt,vtt}, docs/media/chapters_en.json, docs/demo/narration_en.md
"""
from __future__ import annotations

import argparse
import asyncio
import html
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
MEDIA, DEMO = ROOT / "docs" / "media", ROOT / "docs" / "demo"
OUT = MEDIA / "Dejima_web_Demo_v09_EN.mp4"
LEAD, GAP, TAIL = 0.6, 0.35, 0.9   # silence before the first cue of a scene / between cues / after the last cue (s)
LABEL = "Narration: AI-synthesized voice"
FOOT_RESEARCH = "Dejima-web v0.9 &nbsp;|&nbsp; Bidirectional Integration of Personal Data and Applications"
FOOT_DEMO = "Dejima-web v0.9 &nbsp;|&nbsp; Reconstructed operation: not a recording of the real sites"
# pronunciation only (the subtitle keeps the written form). "Dejeema" is read like the Japanese "de-ji-ma";
# the plain spelling "Dejima" is read like "de-jai-ma" (checked with the Windows Japanese speech recognizer)
SAY = [("Dejima-web", "Dejeema web"), ("Dejima", "Dejeema"), ("CLE", "C L E"), ("LLM", "L L M"), ("NOOP", "no-op")]


def e(s: str) -> str:
    return html.escape(s, quote=False)


# ---------------------------------------------------------------------------------------------------- slide bodies
def card(title: str, lines: list[str], cls: str = "") -> str:
    return (f'<div class="card {cls}"><div class="ctitle">{e(title)}</div>'
            + "".join(f'<div class="cline">{e(x)}</div>' for x in lines) + "</div>")


def two_cards(left, right, arrow=True) -> str:
    return (f'<div class="row2">{card(*left)}' + ('<div class="arrow"></div>' if arrow else '<div class="gap"></div>')
            + f"{card(*right)}</div>")


def body_intro(st):
    return two_cards(("Today: read-oriented integration",
                      ["Collect information from Slack / Gmail / Dropbox", "An LLM combines several sources",
                       "Copying and fixing data in other tools is manual"]),
                     ("Proposal: update propagation",
                      ["Keep existing applications as they are", "Share information through Relational Views",
                       "Automate delta translation, propagation and verification"]))


CONTRIB = [("01", "Relationalization", "Declare read / update of web UIs; generate adapters"),
           ("02", "Composable views", "Multi-stage Derived Views over Base Views, in SQL"),
           ("03", "Data &amp; Query Delta", "Data changes and view-condition changes in one delta computation"),
           ("04", "Safe update propagation", "Plan, approve, verify; recovery and compensation on failure")]


def body_contrib(st):
    hl = st.get("hl")
    return '<div class="contribs">' + "".join(
        f'<div class="crow{" hl" if hl == i else ""}"><div class="cnum">{n}&nbsp;&nbsp;{t}</div>'
        f'<div class="cdesc">{e(d)}</div></div>' for i, (n, t, d) in enumerate(CONTRIB, 1)) + "</div>"


FLOW = [("Source", "Dropbox / Web"), ("Base View", "read adapter"), ("Derived View", "SQL / IVM"),
        ("Flow", "SQL mapping"), ("Target", "update adapter")]


def body_flow(st):
    hl = set(st.get("hl", []))
    boxes = '<div class="arr"></div>'.join(
        f'<div class="fbox{" hl" if i in hl else ""}"><div class="ftitle">{t}</div><div class="fsub">{s}</div></div>'
        for i, (t, s) in enumerate(FLOW))
    return (f'<div class="flow">{boxes}</div><div class="delta{" hl" if "delta" in hl else ""}">'
            '<div class="dtitle">Data Delta &nbsp;+&nbsp; Query Delta</div>'
            '<div class="dsub">SQLite state &nbsp;/&nbsp; dependency DAG &nbsp;/&nbsp; recovery journal</div></div>')


def body_demo(st):
    files = ["Lecture 7 - Materials.pdf", "Lecture 8 - Materials.pdf", "Lecture 9 - Materials.pdf",
             "Lecture 10 - Chapter 6.pdf", "Lecture 11 - Materials.pdf"]
    rows = "".join(f'<div class="frow{" new" if "10" in f else ""}"><span>{f}</span><span class="ft">PDF</span></div>'
                   for f in files)
    cle = "".join(f'<div class="item"><span>Lecture {n} Materials</span></div>' for n in (9, 8, 7, 6))
    return ('<div class="row2"><div class="panel w55"><div class="phead">Dropbox / Lecture materials</div>'
            f'<div class="pbody"><div class="fhead"><span>Name</span><span class="ft">Type</span></div>{rows}</div></div>'
            '<div class="gap"></div><div class="panel w45"><div class="phead">CLE / Course content (mock screen)</div>'
            f'<div class="pbody"><div class="reg">Registered: lectures 1&ndash;9</div>{cle}</div></div></div>')


def body_params(st):
    return ('<div class="row2"><div class="panel w52"><div class="phead">Editor / params.defaults.yaml</div>'
            '<div class="pbody"><div class="code old">LECTURE_UP_TO: 9</div><div class="code new">LECTURE_UP_TO: 10</div>'
            '<div class="code new">NEW_LECTURE_VISIBILITY: HIDDEN</div></div></div><div class="arrow"></div>'
            + card("published_materials", ["SQL selection:", "lecture_no <= :LECTURE_UP_TO", "Old value 9 → new value 10",
                                           "Query Delta = lecture 10 only"], "w40") + "</div>")


def term(lines: list[str], big=False) -> str:
    return (f'<div class="term{" short" if big else ""}"><div class="thead">PowerShell — Dejima-web</div><div class="tbody">'
            + "".join(lines) + "</div></div>")


PS_PLAN = '<div class="t">PS&gt; make plan-fs_to_cle</div>'
PS_FLOW = '<div class="t dim">Flow: fs_to_cle</div><div class="t ok">INSERT  1   |   unchanged  9</div>'
PS_ITEM = ('<div class="t titem"> + Lecture 10 Materials / Lecture 10 - Chapter 6.pdf</div>'
           '<div class="t">  visibility: HIDDEN</div>')
PS_SYNC = '<div class="t">PS&gt; make fs_to_cle</div>'


def body_plan(st):
    n = st["n"]
    return term([PS_PLAN] + ([PS_FLOW] if n >= 2 else []) + ([PS_ITEM] if n >= 3 else []))


def body_apply(st):
    n = st["n"]
    ask = '<div class="t warn">Approve the proposed update? [y/N]' + ("&nbsp;&nbsp;y" if n >= 2 else "") + "</div>"
    out = ['<div class="t ok">APPLIED  1   |   verify: NOOP</div>'] if n >= 3 else []
    return term([PS_PLAN, PS_FLOW, PS_ITEM, PS_SYNC, ask] + out)


def body_result(st):
    rows = ['<div class="rrow new"><span class="b">Lecture 10 Materials</span><span>Lecture 10 - Chapter 6.pdf</span>'
            '<span class="state hid">HIDDEN</span></div>']
    rows += [f'<div class="rrow"><span>Lecture {n} Materials</span><span></span><span class="state">Settings kept</span></div>'
             for n in (9, 8, 7, 6)]
    return ('<div class="panel full"><div class="phead">CLE / Course content (mock screen)</div>'
            f'<div class="pbody">{"".join(rows)}</div></div>')


def body_noop(st):
    return (term(['<div class="t">PS&gt; make fs_to_cle</div>', '<div class="t ok big">NOOP  |  pending keys = 0</div>',
                  '<div class="t dim">No target access</div>'], big=True)
            + '<div class="note">Check source metadata → no delta → CLE is not even read</div>')


def body_summary(st):
    return two_cards(("Verified on the real systems",
                      ["Dropbox → CLE: insert and replace", "CLE → KOAN: temporary save for 65 students",
                       "Daily operation with make"]),
                     ("Future research",
                      ["Applying it to new applications", "Support for generating View and adapter definitions",
                       "Bidirectional propagation and conflict resolution"]), arrow=False)


# ------------------------------------------------------------------------------------------------------- storyboard
# scene: kicker, title, subtitle, footer, body, chapter; states: (body state, [narration sentence = subtitle cue, ...])
SCENES = [
    dict(kicker="DEJIMA-WEB / RESEARCH PROTOTYPE", n="01", title="From reading data to propagating updates",
         sub="Bidirectional Integration of Personal Data and Applications", foot=FOOT_RESEARCH, body=body_intro,
         chapter="Research goal",
         states=[({}, ["This narration is AI-synthesized.",
                       "Today, tool integration mostly reads data from apps such as Slack, Gmail and Dropbox.",
                       "An LLM can combine these sources, but updating other tools is still done by hand.",
                       "Dejima-web keeps existing applications and extends integration to update propagation."])]),
    dict(kicker="DEJIMA-WEB / RESEARCH PROTOTYPE", n="02", title="Key contributions",
         sub="Dejima-web v0.9: a generic data integration platform", foot=FOOT_RESEARCH, body=body_contrib,
         chapter="Key contributions",
         states=[({}, ["There are four main contributions."]),
                 ({"hl": 1}, ["First, web applications become relational views, with adapters generated from declarations."]),
                 ({"hl": 2}, ["Second, views are composed in several stages, defined in SQL."]),
                 ({"hl": 3}, ["Third, changes to data and to view conditions are computed as deltas."]),
                 ({"hl": 4}, ["Fourth, updates are propagated safely, through planning, approval and verification."])]),
    dict(kicker="DEJIMA-WEB / RESEARCH PROTOTYPE", n="03", title="Processing flow: Source → multi-stage Views → Target",
         sub="Data of external applications through a common Relational View interface", foot=FOOT_RESEARCH,
         body=body_flow, chapter="Processing flow",
         states=[({}, ["Let's look at the processing flow."]),
                 ({"hl": [0, 1, 2]}, ["Base views read from the sources feed derived views defined in SQL."]),
                 ({"hl": [3, 4]}, ["A flow maps the result to writes on the target application."]),
                 ({"hl": ["delta"]}, ["At each stage, only the deltas are computed and passed downstream."])]),
    dict(kicker="DEMO / RECONSTRUCTION", n="04", title="Demo: Dropbox → CLE",
         sub="Adding the PDF of lecture 10 (a reconstruction based on the implementation report)", foot=FOOT_DEMO,
         body=body_demo, chapter="Demo: Dropbox → CLE",
         states=[({}, ["Next, the application: lecture materials in Dropbox are registered in CLE.",
                       "CLE is the university's learning management system.",
                       "Dropbox already holds the PDF for lecture ten, but CLE has lectures only up to nine."])]),
    dict(kicker="DEMO / RECONSTRUCTION", n="05", title="Changing the view condition",
         sub="Configuration file: configs/params.defaults.yaml", foot=FOOT_DEMO, body=body_params,
         chapter="Changing the view condition",
         states=[({}, ["In the configuration file, we raise the published range from lecture nine to ten.",
                       "Newly registered documents are set to be hidden from students.",
                       "From the old and the new condition, the query delta is lecture ten only."])]),
    dict(kicker="DEMO / RECONSTRUCTION", n="06", title="Checking the delta with make",
         sub="PowerShell / a summarized reconstruction of the actual output", foot=FOOT_DEMO, body=body_plan,
         chapter="Dry run with make",
         states=[({"n": 1}, ["First, a make command performs a dry run."]),
                 ({"n": 2}, ["It plans one insert, and the nine registered documents are unchanged."]),
                 ({"n": 3}, ["Only lecture ten is inserted, and it will be hidden from students."])]),
    dict(kicker="DEMO / RECONSTRUCTION", n="07", title="Approving and applying to CLE",
         sub="PowerShell / a summarized reconstruction of the actual output", foot=FOOT_DEMO, body=body_apply,
         chapter="Approve and apply",
         states=[({"n": 1}, ["The sync command shows the update plan and asks for approval."]),
                 ({"n": 2}, ["CLE is updated only after the user approves."]),
                 ({"n": 3}, ["A generated adapter drives the browser to register the document.",
                             "Then it reads the document back to verify the result."])]),
    dict(kicker="DEMO / RECONSTRUCTION", n="08", title="Result in CLE",
         sub="Only lecture 10 is added; existing documents and release settings are unchanged.", foot=FOOT_DEMO,
         body=body_result, chapter="Result in CLE",
         states=[({}, ["On the real system, lecture ten was added, hidden from students.",
                       "Existing documents and their release settings are unchanged."])]),
    dict(kicker="DEMO / RECONSTRUCTION", n="09", title="Rerun: no delta, NOOP", sub="Running the same sync command again",
         foot=FOOT_DEMO, body=body_noop, chapter="Rerun: NOOP",
         states=[({}, ["Running the same command again finds no delta.",
                       "Nothing is written, and CLE is not even read."])]),
    dict(kicker="DEJIMA-WEB / RESEARCH PROTOTYPE", n="10", title="Dejima-web v0.9",
         sub="Declarative, everyday data integration without replacing existing applications", foot=FOOT_RESEARCH,
         body=body_summary, chapter="Summary and future work",
         states=[({}, ["Dejima-web is verified on real systems, and daily operation with make has started.",
                       "It propagates deltas of data and view conditions safely between existing applications.",
                       "Next, we will cover more applications, bidirectional updates and conflict resolution."])]),
]

CSS = """
* { box-sizing: border-box; margin: 0; padding: 0; }
body { width: 1280px; height: 720px; background: #eef2f7; font-family: 'Noto Sans JP', 'Segoe UI', sans-serif;
       color: #13253d; position: relative; overflow: hidden; }
.top { position: absolute; top: 0; left: 0; right: 0; height: 10px; background: #0a7f7f; }
.kicker { position: absolute; left: 48px; top: 30px; font-size: 18px; font-weight: 700; color: #0a7f7f; letter-spacing: .2px; }
.kicker b { margin-left: 18px; }
.label { position: absolute; right: 16px; top: 14px; background: rgba(11,34,54,.88); color: #fff; font-size: 17px;
         padding: 4px 9px; }
h1 { position: absolute; left: 48px; top: 66px; font-size: 40px; font-weight: 700; }
.sub { position: absolute; left: 50px; top: 120px; font-size: 21px; color: #5a6b7f; }
.rule { position: absolute; left: 48px; right: 47px; top: 158px; height: 2px; background: #cfd8e1; }
.content { position: absolute; left: 50px; right: 50px; top: 186px; height: 412px; }
.band { position: absolute; left: 0; right: 0; top: 630px; height: 90px; background: #12263e; }
.cap { position: absolute; left: 46px; right: 46px; top: 14px; color: #fff; font-size: 25px; white-space: nowrap; }
.foot { position: absolute; left: 46px; top: 60px; color: #b4c3d4; font-size: 14px; }
.row2 { display: flex; height: 100%; align-items: stretch; }
.card { flex: 1; background: #fff; border: 2px solid #d3dce5; border-radius: 12px; padding: 22px 20px; }
.card.w40 { flex: 0 0 460px; }
.ctitle { font-size: 26px; font-weight: 700; color: #0a7f7f; margin-bottom: 14px; }
.cline { font-size: 21px; margin: 10px 0; }
.arrow { flex: 0 0 52px; position: relative; }
.arrow::before { content: ''; position: absolute; left: 0; right: 10px; top: 50%; height: 3px; background: #0a7f7f; }
.arrow::after { content: ''; position: absolute; right: 0; top: calc(50% - 7px); border-left: 13px solid #0a7f7f;
                border-top: 8px solid transparent; border-bottom: 8px solid transparent; }
.gap { flex: 0 0 30px; }
.contribs { display: flex; flex-direction: column; gap: 14px; }
.crow { display: flex; align-items: center; background: #fff; border: 2px solid #d3dce5; border-radius: 12px; height: 88px;
        padding: 0 20px; }
.crow.hl { border-color: #0a7f7f; box-shadow: 0 0 0 2px #0a7f7f inset; background: #f3fbfa; }
.cnum { flex: 0 0 500px; font-size: 26px; font-weight: 700; color: #0a7f7f; }
.cdesc { font-size: 22px; }
.flow { display: flex; align-items: center; margin-top: 40px; }
.fbox { background: #fff; border: 2px solid #b9d0d3; border-radius: 12px; height: 128px; padding: 22px 12px; flex: 1; }
.fbox.hl, .delta.hl { box-shadow: 0 0 0 3px #0a7f7f; }
.ftitle { font-size: 25px; font-weight: 700; color: #0a7f7f; margin-bottom: 12px; }
.fsub { font-size: 19px; }
.arr { flex: 0 0 34px; height: 3px; background: #0a7f7f; position: relative; }
.arr::after { content: ''; position: absolute; right: -2px; top: -6px; border-left: 11px solid #0a7f7f;
              border-top: 7px solid transparent; border-bottom: 7px solid transparent; }
.delta { margin: 40px auto 0; width: 700px; background: #12263e; border-radius: 12px; padding: 22px 25px; }
.dtitle { color: #fff; font-size: 28px; font-weight: 700; } .dsub { color: #b4c3d4; font-size: 20px; margin-top: 18px; }
.panel { background: #fff; border: 2px solid #c8d2dc; border-radius: 12px; overflow: hidden; display: flex; flex-direction: column; }
.panel.w55 { flex: 0 0 630px; } .panel.w45 { flex: 1; } .panel.w52 { flex: 0 0 620px; } .panel.full { height: 406px; }
.phead { background: #dde5ee; font-size: 18px; font-weight: 700; padding: 10px 15px; }
.pbody { padding: 16px 20px; flex: 1; }
.fhead { display: flex; color: #5a6b7f; font-size: 18px; padding: 0 8px 6px; }
.fhead span:first-child, .frow span:first-child { flex: 0 0 410px; }
.frow { display: flex; align-items: center; font-size: 22px; height: 48px; padding: 0 12px; margin: 4px 0; border-radius: 10px; }
.frow .ft, .fhead .ft { color: #5a6b7f; font-size: 18px; }
.frow.new { background: #daf0e6; font-weight: 700; }
.reg { font-size: 24px; font-weight: 700; color: #0a7f7f; margin: 2px 0 12px; }
.item { background: #eef2f7; border-radius: 10px; font-size: 22px; height: 48px; display: flex; align-items: center;
        padding: 0 14px; margin-bottom: 12px; }
.code { font-family: Consolas, monospace; font-size: 23px; border-radius: 10px; padding: 12px 12px; margin-bottom: 26px; }
.code.old { background: #f2e5e3; } .code.new { background: #e4f1ec; }
.term { background: #12263e; border-radius: 12px; overflow: hidden; height: 412px; border: 2px solid #dde5ee; }
.term.short { height: 292px; }
.thead { background: #dde5ee; font-size: 18px; font-weight: 700; padding: 10px 15px; }
.tbody { padding: 14px 25px; }
.t { font-family: Consolas, monospace; color: #fff; font-size: 23px; line-height: 40px; white-space: pre; }
.t.dim { color: #b4c3d4; } .t.ok { color: #5fd3a0; } .t.warn { color: #f7d98b; } .t.big { font-size: 36px; line-height: 72px; }
.t.titem { line-height: 34px; } .t .ja { font-family: 'Noto Sans JP', sans-serif; }
.rrow { display: grid; grid-template-columns: 330px 1fr 280px; align-items: center; background: #eef2f7; border-radius: 10px;
        height: 53px; padding: 0 20px; margin-bottom: 10px; font-size: 24px; }
.rrow.new { background: #daf0e6; } .b { font-weight: 700; }
.state { color: #5a6b7f; font-size: 20px; } .state.hid { color: #157a4f; font-weight: 700; }
.note { font-size: 26px; font-weight: 700; color: #0a7f7f; margin-top: 50px; }
"""


def page(sc: dict, st: dict, cue: str) -> str:
    return (f"<!DOCTYPE html><html><head><meta charset='utf-8'><style>{CSS}</style></head><body>"
            f"<div class='top'></div><div class='kicker'>{sc['kicker']}<b>{sc['n']}</b></div><div class='label'>{LABEL}</div>"
            f"<h1>{e(sc['title'])}</h1><div class='sub'>{e(sc['sub'])}</div><div class='rule'></div>"
            f"<div class='content'>{sc['body'](st)}</div>"
            f"<div class='band'><div class='cap'>{e(cue)}</div><div class='foot'>{sc['foot']}</div></div></body></html>")


# -------------------------------------------------------------------------------------------------------------- tools
def tool(name: str) -> str:
    import os
    p = shutil.which(name)
    if p:
        return p
    for c in (Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft/WinGet/Packages").glob(f"Gyan.FFmpeg*/*/bin/{name}.exe"):
        return str(c)
    sys.exit(f"{name} not found")


FFMPEG, FFPROBE = tool("ffmpeg"), tool("ffprobe")


def duration(p: Path) -> float:
    return float(subprocess.run([FFPROBE, "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(p)],
                                capture_output=True, text=True, check=True).stdout)


def ts(t: float, sep: str) -> str:
    ms = int(round(t * 1000))
    return f"{ms // 3600000:02}:{ms // 60000 % 60:02}:{ms // 1000 % 60:02}{sep}{ms % 1000:03}"


def write_captions(cues: list[dict], stem: Path) -> None:
    srt = [f"{i}\n{ts(c['start'], ',')} --> {ts(c['end'], ',')}\n{c['text']}\n" for i, c in enumerate(cues, 1)]
    stem.with_suffix(".srt").write_text("\n".join(srt), encoding="utf-8")
    vtt = ["WEBVTT\n"] + [f"{ts(c['start'], '.')} --> {ts(c['end'], '.')}\n{c['text']}\n" for c in cues]
    stem.with_suffix(".vtt").write_text("\n".join(vtt), encoding="utf-8")


# --------------------------------------------------------------------------------------------------------------- main
async def synth(text: str, f: Path, voice: str, rate: str) -> None:
    import edge_tts   # pip install edge-tts
    for a, b in SAY:
        text = text.replace(a, b)
    await edge_tts.Communicate(text, voice, rate=rate).save(str(f))


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--voice", default="en-US-AvaNeural")
    ap.add_argument("--rate", default="+5%")
    ap.add_argument("--keep-frames", help="also copy the rendered frames to this directory (for review)")
    a = ap.parse_args()
    from playwright.sync_api import sync_playwright

    with tempfile.TemporaryDirectory() as d:
        d = Path(d)
        # 1. narration: one TTS call per cue; the timeline follows the speech
        frames, cues, chapters, t, k = [], [], [], 0.0, 0
        for si, sc in enumerate(SCENES):
            chapters.append({"start": round(t, 3), "title": sc["chapter"]})
            t0 = t
            t += LEAD
            for st, sentences in sc["states"]:
                for s in sentences:
                    f = d / f"c{k:03}.mp3"
                    asyncio.run(synth(s, f, a.voice, a.rate))
                    dur = duration(f)
                    cues.append({"k": k, "scene": si, "state": st, "text": s, "file": f, "start": round(t, 3),
                                 "speech": round(dur, 3)})
                    t += dur + GAP
                    k += 1
            t += TAIL - GAP
            sc["span"] = (t0, t)
        total = t
        # a cue's subtitle and slide state are shown until the next cue starts (the first from the scene start)
        for i, c in enumerate(cues):
            c["show_from"] = SCENES[c["scene"]]["span"][0] if i == 0 or cues[i - 1]["scene"] != c["scene"] else c["start"]
            c["show_to"] = cues[i + 1]["start"] if i + 1 < len(cues) and cues[i + 1]["scene"] == c["scene"] \
                else SCENES[c["scene"]]["span"][1]
            c["end"] = round(min(c["start"] + c["speech"] + 0.4, c["show_to"]), 3)
        # 2. slides: one frame per cue
        with sync_playwright() as p:
            br = p.chromium.launch()
            pg = br.new_page(viewport={"width": 1280, "height": 720}, device_scale_factor=1.5)
            for c in cues:
                pg.set_content(page(SCENES[c["scene"]], c["state"], c["text"]))
                pg.evaluate("document.fonts.ready")
                c["png"] = d / f"f{c['k']:03}.png"
                pg.screenshot(path=str(c["png"]))
            br.close()
        if a.keep_frames:
            kf = Path(a.keep_frames)
            kf.mkdir(parents=True, exist_ok=True)
            for c in cues:
                shutil.copy(c["png"], kf / c["png"].name)
        lst = d / "frames.txt"
        lines = []
        for c in cues:
            lines += [f"file '{c['png'].as_posix()}'", f"duration {c['show_to'] - c['show_from']:.3f}"]
        lines.append(f"file '{cues[-1]['png'].as_posix()}'")
        lst.write_text("\n".join(lines), encoding="utf-8")
        video = d / "video.mp4"
        subprocess.run([FFMPEG, "-hide_banner", "-loglevel", "error", "-y", "-f", "concat", "-safe", "0", "-i", str(lst),
                        "-vf", "fps=30,format=yuv420p", "-c:v", "libx264", "-preset", "slow", "-crf", "20",
                        "-tune", "stillimage", "-t", f"{total:.3f}", str(video)], check=True)
        # 3. audio: each cue cleaned as in tts_narration.py and placed at its start time; two-pass linear loudnorm
        ain, af = [], []
        for i, c in enumerate(cues):
            ain += ["-i", str(c["file"])]
            af.append(f"[{i}:a]aresample=48000:resampler=soxr:precision=28,aformat=channel_layouts=mono,highpass=f=70,"
                      f"adelay={int(c['start'] * 1000)}[a{i}]")
        af.append("".join(f"[a{i}]" for i in range(len(cues))) + f"amix=inputs={len(cues)}:normalize=0,"
                  f"apad=whole_dur={total:.3f}[aout]")
        narr = d / "narration.wav"
        subprocess.run([FFMPEG, "-hide_banner", "-loglevel", "error", "-y", *ain, "-filter_complex", ";".join(af),
                        "-map", "[aout]", "-c:a", "pcm_s24le", "-t", f"{total:.3f}", str(narr)], check=True)
        meas = subprocess.run([FFMPEG, "-hide_banner", "-i", str(narr), "-af",
                               "loudnorm=I=-16:TP=-1.5:LRA=11:print_format=json", "-f", "null", "-"],
                              capture_output=True, text=True).stderr
        m = json.loads(meas[meas.rindex("{"):meas.rindex("}") + 1])
        norm = (f"loudnorm=I=-16:TP=-1.5:LRA=11:linear=true:measured_I={m['input_i']}:measured_TP={m['input_tp']}:"
                f"measured_LRA={m['input_lra']}:measured_thresh={m['input_thresh']}:offset={m['target_offset']},"
                "aresample=48000:resampler=soxr")
        subprocess.run([FFMPEG, "-hide_banner", "-loglevel", "error", "-y", "-i", str(video), "-i", str(narr),
                        "-af", norm, "-map", "0:v", "-map", "1:a", "-c:v", "copy", "-c:a", "aac", "-b:a", "160k",
                        "-t", f"{total:.3f}", "-movflags", "+faststart", str(OUT)], check=True)

    DEMO.mkdir(parents=True, exist_ok=True)
    caps = [{"start": c["start"], "end": c["end"], "text": c["text"]} for c in cues]
    write_captions(caps, OUT)
    (MEDIA / "chapters_en.json").write_text(json.dumps(chapters, indent=1), encoding="utf-8")
    md = ["# Dejima-web demo: English narration", "",
          "AI-synthesized narration (Microsoft Edge neural TTS). Generated by `scripts/demo/build_demo_en.py`.", ""]
    for ch_i, ch in enumerate(chapters):
        md += [f"## {ch_i + 1}. {ch['title']}", ""]
        md += [c["text"] for c in cues if c["scene"] == ch_i]
        md.append("")
    (DEMO / "narration_en.md").write_text("\n".join(md), encoding="utf-8")
    (ROOT / "Dejima_web_Demo_v09_EN.timing.json").write_text(json.dumps(
        [{k2: v for k2, v in c.items() if k2 not in ("file", "png", "state")} for c in cues], indent=1), encoding="utf-8")
    print(f"saved: {OUT} ({total:.1f} s, {len(cues)} cues, {OUT.stat().st_size / 1e6:.1f} MB)")


if __name__ == "__main__":
    main()
