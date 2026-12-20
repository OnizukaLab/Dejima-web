const video = document.querySelector('video');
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
