"""Generate the GitHub Pages video site (docs/index.html, en.html, ja.html, player.css, player.js, .nojekyll).

GitHub Pages serves the docs/ folder of main. Each page plays its MP4 from docs/media with a WebVTT caption track,
chapter buttons (from docs/media/chapters_<lang>.json) and an MP4 download. Same layout as OnizukaLab/Ultraverse-demo.

    python scripts/demo/build_pages.py
"""
from __future__ import annotations

import html
import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from build_demo_en import FFPROBE  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
DOCS, MEDIA = ROOT / "docs", ROOT / "docs" / "media"
REPO = "https://github.com/OnizukaLab/Dejima-web"

CSS = ("*{box-sizing:border-box}body{margin:0;background:#0b1324;color:#eff5fc;font:17px/1.6 system-ui,sans-serif}"
       "main{max-width:1120px;margin:auto;padding:36px 24px 60px}a{color:#64e3cb;text-underline-offset:4px}"
       "a:focus-visible,button:focus-visible{outline:3px solid #fff;outline-offset:5px}"
       "header{display:flex;justify-content:space-between;gap:20px;align-items:center;flex-wrap:wrap}"
       "header a{text-decoration:none}nav{display:flex;gap:20px}.brand{font-weight:750;letter-spacing:.12em;color:#64e3cb}"
       "h1{font-size:clamp(30px,5vw,48px);line-height:1.2;margin-bottom:12px}.muted{color:#aec0d8}"
       "video{width:100%;aspect-ratio:16/9;background:#000;display:block;border-radius:12px}.player{margin-top:28px}"
       ".actions{display:flex;gap:14px;flex-wrap:wrap;margin:18px 0}"
       "button,.button{font:inherit;border:1px solid #47627f;border-radius:8px;background:#15263c;color:#eff5fc;"
       "padding:10px 18px;text-decoration:none;cursor:pointer}button:hover,.button:hover{background:#23405a}"
       "button.primary{background:#57dfc1;color:#0b1324;border-color:#57dfc1;font-weight:700}"
       "details{border-top:1px solid #34465d;margin-top:28px;padding-top:18px}summary{cursor:pointer;font-weight:650}"
       ".chapters{display:grid;grid-template-columns:1fr 1fr;gap:8px;padding:0;list-style:none}"
       ".chapters button{display:flex;text-align:left;width:100%;gap:14px;font-size:15px}"
       ".chapters time{color:#64e3cb;font-variant-numeric:tabular-nums;white-space:nowrap}"
       ".cards{display:grid;grid-template-columns:1fr 1fr;gap:24px;margin:38px 0}"
       ".card{padding:30px;border:1px solid #34465d;border-radius:14px;background:#15243a}.card h2{margin-top:0}"
       ".card .button{display:inline-block}footer{margin-top:42px;border-top:1px solid #34465d;padding-top:20px;"
       "font-size:14px;color:#aec0d8}@media(max-width:650px){main{padding:24px 16px}.chapters,.cards{grid-template-columns:1fr}}")

JS = """const video = document.querySelector('video');
const playButton = document.querySelector('#play');
const status = document.querySelector('#status');
const ja = document.documentElement.lang === 'ja';
async function play() {
  try { await video.play(); status.textContent = ''; }
  catch { status.textContent = ja ? '動画下部の再生ボタンを押してください。' : 'Please use the play control below the video.'; }
}
playButton.addEventListener('click', () => video.paused ? play() : video.pause());
video.addEventListener('play', () => {playButton.textContent = ja ? '一時停止' : 'Pause';});
video.addEventListener('pause', () => {playButton.textContent = ja ? '再生する' : 'Play video';});
video.addEventListener('ended', () => {playButton.textContent = ja ? 'もう一度再生' : 'Replay';});
video.addEventListener('error', () => {status.textContent = ja ? '動画を読み込めませんでした。MP4のリンクをお試しください。' : 'The video could not be loaded. Please try the MP4 link.';});
document.querySelectorAll('[data-start]').forEach(button => button.addEventListener('click', () => {
  video.currentTime = Number(button.dataset.start);
  play();
}));
"""

DESC = "Dejima-web: relational views over existing applications, with SQL-based update propagation. English and Japanese narrated demonstrations."
FOOTER = (f'<footer>Onizuka Lab · <a href="{REPO}">Dejima-web on GitHub</a> · '
          f'<a href="{REPO}/blob/main/DEJIMA_DESIGN.md">Design specification</a></footer>')

LANG = {
    "en": dict(mp4="Dejima_web_Demo_v09_EN", title="From reading data to propagating updates",
               label="English", srclang="en", play="Play video", download="Download MP4", chapters="Jump to a chapter",
               hint="Press play to watch here. Use the video controls for captions, volume, seeking, and full screen.",
               note="Slides, narration and captions are in English; CLE and file names are shown in English translation. "
                    "The narration is AI-synthesized speech (Microsoft Edge neural TTS). The screens are reconstructions "
                    "of the actual operation (December 2026), not recordings of the real sites.",
               meta="English narration · {dur} · Captions available"),
    "ja": dict(mp4="Dejima_web_Demo_v09", title="既存ツールの情報を、更新まで連携する",
               label="日本語", srclang="ja", play="再生する", download="MP4をダウンロード", chapters="チャプターへ移動",
               hint="再生ボタンでこのページ内で再生します。字幕・音量・シーク・全画面は動画のコントロールから操作できます。",
               note="スライド・ナレーション・字幕は日本語です。ナレーションは AI 音声合成（OpenAI TTS）です。"
                    "画面は実際の操作（2026年12月）を再構成したもので、実サイトの録画ではありません。",
               meta="日本語ナレーション・{dur}・字幕あり"),
}


def duration(p: Path) -> float:
    return float(subprocess.run([FFPROBE, "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(p)],
                                capture_output=True, text=True, check=True).stdout)


def dur_text(sec: float, lang: str) -> str:
    m, s = divmod(int(round(sec)), 60)
    return f"{m}分{s}秒" if lang == "ja" else f"{m} minutes {s} seconds"


def head(lang: str, title: str) -> str:
    return (f'<!doctype html>\n<html lang="{lang}"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<meta name="description" content="{html.escape(DESC)}"><title>{html.escape(title)} | Dejima-web</title>'
            '<link rel="stylesheet" href="player.css"></head><body><main><header><a class="brand" href="index.html">'
            'DEJIMA-WEB</a><nav aria-label="Language"><a href="ja.html" lang="ja">日本語</a>'
            f'<a href="en.html" lang="en">English</a><a href="{REPO}">GitHub</a></nav></header>')


def player(lang: str) -> tuple[str, float]:
    c = LANG[lang]
    dur = duration(MEDIA / f"{c['mp4']}.mp4")
    chapters = json.loads((MEDIA / f"chapters_{lang}.json").read_text(encoding="utf-8"))
    items = "".join(f'<li><button type="button" data-start="{ch["start"]:.3f}"><time>{int(ch["start"]) // 60:02}:'
                    f'{int(ch["start"]) % 60:02}</time><span>{html.escape(ch["title"])}</span></button></li>'
                    for ch in chapters)
    page = (head(lang, c["title"]) + f'<h1>{html.escape(c["title"])}</h1>'
            f'<p class="muted">{html.escape(c["meta"].format(dur=dur_text(dur, lang)))}</p>'
            '<section class="player" aria-label="Video player"><video id="demo-video" controls playsinline preload="metadata" '
            f'aria-label="Dejima-web demo ({c["label"]})"><source src="media/{c["mp4"]}.mp4" type="video/mp4">'
            f'<track kind="subtitles" src="media/{c["mp4"]}.vtt" srclang="{c["srclang"]}" label="{c["label"]}">'
            'Your browser does not support video playback.</video><div class="actions">'
            f'<button class="primary" id="play" type="button">{c["play"]}</button>'
            f'<a class="button" href="media/{c["mp4"]}.mp4" download>{c["download"]}</a></div>'
            f'<p id="status" role="status"></p><p class="muted">{html.escape(c["hint"])}</p></section>'
            f'<details><summary>{c["chapters"]}</summary><ol class="chapters">{items}</ol></details>'
            f'<p class="muted">{html.escape(c["note"])}</p><script src="player.js" defer></script>{FOOTER}</main></body></html>\n')
    (DOCS / f"{lang}.html").write_text(page, encoding="utf-8")
    return page, dur


def main() -> None:
    durs = {lang: player(lang)[1] for lang in LANG}
    index = (head("en", "Watch the demo")
             + '<h1>From reading data<br>to propagating updates.</h1><p class="muted">Dejima-web · Relational views over '
               'existing applications, with SQL-based update propagation<br><span lang="ja">既存ツールの情報を、更新まで連携する'
               '</span></p><div class="cards"><section class="card" lang="ja"><h2>日本語版</h2>'
               '<p>研究の目的と主な貢献、Dropbox から CLE への講義資料の差分同期デモ（make による dry-run・承認・検証・NOOP）。</p>'
             + f'<p class="muted">{dur_text(durs["ja"], "ja")} · 日本語ナレーション・字幕</p>'
               '<a class="button" href="ja.html">日本語版を再生 →</a></section><section class="card" lang="en"><h2>English</h2>'
               '<p>Research goal and key contributions, then the daily Dropbox → CLE delta synchronization with make: '
               'dry run, approval, verification and NOOP.</p>'
             + f'<p class="muted">{dur_text(durs["en"], "en")} · English narration and captions</p>'
               '<a class="button" href="en.html">Watch in English →</a></section></div>' + FOOTER + "</main></body></html>\n")
    (DOCS / "index.html").write_text(index, encoding="utf-8")
    (DOCS / "player.css").write_text(CSS, encoding="utf-8")
    (DOCS / "player.js").write_text(JS, encoding="utf-8")
    (DOCS / ".nojekyll").write_text("", encoding="utf-8")
    print("pages: index.html, en.html, ja.html", {k: round(v, 1) for k, v in durs.items()})


if __name__ == "__main__":
    main()
