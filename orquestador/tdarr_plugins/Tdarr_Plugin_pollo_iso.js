/* Perfil pollo para ISOs de Blu-ray o DVD: HandBrake saca la película principal a MKV.
   Vídeo x265 10 bits CRF 19 a la misma resolución (HDR10 se conserva), sin recortar.
   Audio y subtítulos: español, inglés y sin idioma, el audio copiado tal cual (con DTS-HD y TrueHD).
   ffmpeg no lee un ISO de Blu-ray; HandBrake sí (libbluray), por eso esta biblioteca va aparte. */
const details = () => ({
  id: 'Tdarr_Plugin_pollo_iso',
  Stage: 'Pre-processing',
  Name: 'Pollo: ISO de Blu-ray o DVD a MKV HEVC con HandBrake',
  Type: 'Video',
  Operation: 'Transcode',
  Description: 'HandBrake: película principal del ISO, x265 10 bits, audio es+en+und copiado, subtítulos es+en.',
  Version: '1.0',
  Tags: 'pre-processing,handbrake,h265',
  Inputs: [
    { name: 'crf', type: 'number', defaultValue: 19, inputUI: { type: 'text' }, tooltip: 'Calidad de x265 (-q)' },
    { name: 'presetX265', type: 'string', defaultValue: 'medium', inputUI: { type: 'dropdown', options: ['medium', 'slow'] }, tooltip: 'Preset de x265' },
  ],
});

const plugin = (file, librarySettings, inputs) => {
  const crf = Number((inputs && inputs.crf) || 19);
  const presetX265 = String((inputs && inputs.presetX265) || 'medium');
  const r = { processFile: false, preset: '', container: '.mkv', handBrakeMode: false, FFmpegMode: false, reQueueAfter: false, infoLog: '' };
  if (String(file.container || '').toLowerCase() !== 'iso') {
    r.infoLog = 'No es un ISO: esta biblioteca solo convierte ISOs';
    return r;
  }
  r.preset = [
    '--main-feature',
    '--format av_mkv --markers',
    `-e x265_10bit --encoder-preset ${presetX265} -q ${crf}`,
    '--crop-mode none --auto-anamorphic',
    '--audio-lang-list spa,eng,und --all-audio',
    '--aencoder copy --audio-copy-mask dtshd,truehd,eac3,ac3,dts,flac,aac,mp3 --audio-fallback eac3',
    '--subtitle-lang-list spa,eng,und --all-subtitles',
  ].join(' ');
  r.processFile = true;
  r.handBrakeMode = true;
  r.infoLog = `ISO -> MKV con HandBrake (x265 10 bits ${presetX265}, q ${crf})`;
  return r;
};

module.exports.details = details;
module.exports.plugin = plugin;
