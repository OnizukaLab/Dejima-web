# Windows built-in voice (System.Speech) narration of the demo video; superseded by tts_narration.py (cloud TTS).
param(
    [string]$Video = (Join-Path $PSScriptRoot '..\..\Dejima_web_Demo_v09.mp4'),
    [string]$Output = (Join-Path $PSScriptRoot '..\..\Dejima_web_Demo_v09_JA.mp4')
)
$ErrorActionPreference = 'Stop'
if (-not (Test-Path -LiteralPath $Video)) { throw "Video not found: $Video" }
$ffmpeg = (Get-Command ffmpeg -ErrorAction Stop).Source
$ffprobe = (Get-Command ffprobe -ErrorAction Stop).Source
Add-Type -AssemblyName System.Speech
$synth = New-Object System.Speech.Synthesis.SpeechSynthesizer
$voice = $synth.GetInstalledVoices() | Where-Object { $_.Enabled -and $_.VoiceInfo.Culture.Name -eq 'ja-JP' } | Select-Object -First 1
if (-not $voice) { throw 'No Japanese System.Speech voice installed. Install a Japanese Windows speech voice first.' }
$synth.SelectVoice($voice.VoiceInfo.Name)
$synth.Rate = 0
$synth.Volume = 100
$cues = @(
    @{Start=0; End=10; Text='デジマウェブは、既存のアプリケーション間で、データの読み取りだけでなく、更新の伝播も実現する研究です。'},
    @{Start=10; End=22; Text='主な貢献は、外部アプリケーションのリレーショナルビュー化、データとビュー定義の差分計算、そして安全な更新伝播です。'},
    @{Start=22; End=34; Text='ソースからベースビューを取得し、SQLで定義された複数の派生ビューを経由して、差分だけをターゲットへ伝播します。'},
    @{Start=34; End=44; Text='ここからは、ドロップボックスの講義資料を、シーエルイーに登録する応用例を紹介します。'},
    @{Start=44; End=54; Text='現在、第九回まで登録済みです。設定ファイルを編集し、同期対象を第十回までに変更します。'},
    @{Start=54; End=65; Text='メイクコマンドを実行します。以前の条件と新しい条件の差分から、第十回の資料だけが更新対象になります。'},
    @{Start=65; End=76; Text='更新計画を確認して承認すると、生成されたアダプターがブラウザーを操作し、資料を登録します。'},
    @{Start=76; End=85; Text='第十回の資料が学生に非表示の状態で追加されました。既存の資料は変更されません。'},
    @{Start=85; End=93; Text='再び同期を実行すると、差分はゼロです。不要な書き込みは発生しません。'},
    @{Start=93; End=110; Text='このように、データやビュー定義の変更を、汎用的な差分計算によって伝播できます。今後は応用範囲の拡大と、双方向の更新伝播に取り組みます。'}
)
$tmp = Join-Path ([System.IO.Path]::GetTempPath()) ('dejima-narration-' + [guid]::NewGuid())
New-Item -ItemType Directory -Path $tmp | Out-Null
try {
    $inputs = @('-i', $Video)
    $filters = @()
    $labels = @()
    for ($i=0; $i -lt $cues.Count; $i++) {
        $cue = $cues[$i]
        $wav = Join-Path $tmp ('cue{0:00}.wav' -f $i)
        $synth.SetOutputToWaveFile($wav)
        $synth.Speak($cue.Text)
        $synth.SetOutputToNull()
        $dur = [double]::Parse((& $ffprobe -v error -show_entries format=duration -of 'default=noprint_wrappers=1:nokey=1' $wav), [Globalization.CultureInfo]::InvariantCulture)
        $slot = $cue.End - $cue.Start - 0.3
        $rate = [Math]::Max(1.0, $dur / $slot)
        $tempo = @()
        while ($rate -gt 2.0) { $tempo += 'atempo=2.0'; $rate /= 2.0 }
        if ($rate -gt 1.001) { $tempo += ('atempo=' + $rate.ToString('0.0000', [Globalization.CultureInfo]::InvariantCulture)) }
        $delay = [int](($cue.Start + 0.15) * 1000)
        $chain = (@('aresample=48000') + $tempo + @("adelay=$delay")) -join ','
        $idx = $i + 1
        $filters += "[$($idx):a]${chain}[a$i]"
        $labels += "[a$i]"
        $inputs += @('-i', $wav)
    }
    $filters += (($labels -join '') + "amix=inputs=$($cues.Count):normalize=0,alimiter=limit=0.95,apad[aout]")
    & $ffmpeg -hide_banner -y @inputs -filter_complex ($filters -join ';') -map '0:v:0' -map '[aout]' -c:v copy -c:a aac -b:a 160k -shortest -movflags +faststart $Output
    if ($LASTEXITCODE -ne 0) { throw 'ffmpeg failed' }
    & $ffprobe -v error -show_entries stream=codec_type,codec_name -show_entries format=duration $Output
    Write-Host "Saved: $Output"
} finally {
    $synth.Dispose()
    Remove-Item -LiteralPath $tmp -Recurse -Force
}
