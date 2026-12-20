"""Captions (SRT / WebVTT), chapters and the transcript for the Japanese demo video (docs/media/Dejima_web_Demo_v09.mp4).

The video itself is not modified. Its subtitles are burned in; this script writes the same subtitle texts as caption
files, at the times they appear in the narrated video. The times come from the timing file that tts_narration.py
wrote next to the narrated video (Dejima_web_Demo_v09_JA_TTS.timing.json, scene start / length in the new timeline).

    python scripts/demo/captions_ja.py [--timing Dejima_web_Demo_v09_JA_TTS.timing.json]
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from build_demo_en import write_captions  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
MEDIA, DEMO = ROOT / "docs" / "media", ROOT / "docs" / "demo"

# per scene: chapter title, [(offset within the original scene (s), burned-in subtitle)]
SUBS = [
    ("研究の目的", [(0, "読み取り中心のツール連携を、更新伝播へ拡張します。")]),
    ("主な貢献", [(0, "アプリ固有処理を定義に分離し、共通エンジンで差分を扱います。")]),
    ("処理の流れ", [(0, "更新検出から差分計算、下流への伝播までを一貫して管理します。")]),
    ("デモ：Dropbox → CLE", [(0, "Dropboxには第10回のPDFが存在します。CLEは第9回まで登録済みです。")]),
    ("View 条件の変更", [(0, "公開対象を第9回から第10回へ変更し、新規登録は非表示に設定します。")]),
    ("make による dry-run", [(0, "まず dry-run を実行します。"), (2, "変更対象は1件、既存9件は変更なしです。"),
                           (5, "第10回だけが INSERT される計画を確認します。")]),
    ("承認と反映", [(0, "同期コマンドで更新計画を提示します。"), (3, "ユーザが承認した後にのみ CLE を更新します。"),
               (6, "登録後の読み直しにより、更新結果を検証します。")]),
    ("CLE への登録結果", [(0, "実環境では、第10回が学生に非表示の状態で追加されました。")]),
    ("再実行：NOOP", [(0, "同じ操作を繰り返しても二重登録は発生しません。")]),
    ("まとめと今後の課題", [(0, "データと条件の差分を、既存アプリケーション間で安全に伝播します。")]),
]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--timing", default=str(ROOT / "Dejima_web_Demo_v09_JA_TTS.timing.json"))
    a = ap.parse_args()
    plan = json.loads(Path(a.timing).read_text(encoding="utf-8"))
    cues, chapters = [], []
    for p, (chapter, subs) in zip(plan, SUBS):
        start, length = p["new_start"], p["len"]
        chapters.append({"start": start, "title": chapter})
        for i, (off, text) in enumerate(subs):
            end = start + subs[i + 1][0] if i + 1 < len(subs) else start + length
            cues.append({"start": start + off, "end": end - 0.04, "text": text})
    write_captions(cues, MEDIA / "Dejima_web_Demo_v09.mp4")
    (MEDIA / "chapters_ja.json").write_text(json.dumps(chapters, ensure_ascii=False, indent=1), encoding="utf-8")
    from tts_narration import SCENES   # the Japanese narration script
    md = ["# Dejima-web デモ：日本語ナレーション", "",
          "AI 音声合成によるナレーション（OpenAI TTS）。`scripts/demo/tts_narration.py` で生成。", ""]
    for i, ((chapter, _), (_, _, text)) in enumerate(zip(SUBS, SCENES), 1):
        md += [f"## {i}. {chapter}", "", text, ""]
    DEMO.mkdir(parents=True, exist_ok=True)
    (DEMO / "narration_ja.md").write_text("\n".join(md), encoding="utf-8")
    print(f"{len(cues)} cues, {len(chapters)} chapters")


if __name__ == "__main__":
    main()
