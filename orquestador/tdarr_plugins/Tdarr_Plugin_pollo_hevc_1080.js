/* Perfil pollo: 4K HEVC no se toca; 4K en otro codec -> HEVC a 4K (max. 3840 de ancho);
   1080p solo si pasa de limiteGBh; 4K -> 1080p solo con forzar1080 (a peticion).
   Audio y subtitulos: español, ingles y sin idioma. HDR10 se conserva. */
const details = () => ({
  id: 'Tdarr_Plugin_pollo_hevc_1080',
  Stage: 'Pre-processing',
  Name: 'Pollo: 4K a HEVC 4K y 1080p grandes a HEVC',
  Type: 'Video',
  Operation: 'Transcode',
  Description: 'x265 10 bits medium o VAAPI (motor gpu). 4K HEVC no se toca; 4K en otro codec a HEVC 4K; 1080p solo si supera el limite de GB/h. forzar1080: 4K a 1080p.',
  Version: '1.30',
  Tags: 'pre-processing,ffmpeg,h265',
  Inputs: [
    { name: 'limiteGBh', type: 'number', defaultValue: 5, inputUI: { type: 'text' }, tooltip: 'GB por hora a partir de los que se convierte un 1080p' },
    { name: 'crf', type: 'number', defaultValue: 19, inputUI: { type: 'text' }, tooltip: 'CRF de x265' },
    { name: 'forzar1080', type: 'string', defaultValue: 'false', inputUI: { type: 'dropdown', options: ['false', 'true'] }, tooltip: 'Pasa los 4K a 1080p' },
    { name: 'motor', type: 'string', defaultValue: 'cpu', inputUI: { type: 'dropdown', options: ['cpu', 'gpu'] }, tooltip: 'cpu: x265 10 bits. gpu: VAAPI 8 bits, solo SDR' },
  ],
});

const fs = require('fs');
const path = require('path');
const MARCA = '.pollo_convertir';
// el orquestador deja MARCA en la carpeta de un pack cuando hay que convertirlo entero
const packMarcado = (f, raiz) => {
  let d = path.dirname(f);
  while (d && d !== raiz && d !== path.dirname(d)) {
    if (fs.existsSync(path.join(d, MARCA))) return true;
    d = path.dirname(d);
  }
  return false;
};

const IDIOMAS = ['spa', 'es', 'eng', 'en', 'und', ''];
const idioma = (s) => String((s.tags && (s.tags.language || s.tags.LANGUAGE)) || '').toLowerCase();

const plugin = (file, librarySettings, inputs, otherArguments) => {
  const limite = Number((inputs && inputs.limiteGBh) || 5);
  const crf = Number((inputs && inputs.crf) || 19);
  const r = { processFile: false, preset: '', container: '.mkv', handBrakeMode: false, FFmpegMode: true, reQueueAfter: false, infoLog: '' };
  const streams = (file.ffProbeData && file.ffProbeData.streams) || [];
  const v = streams.find((s) => s.codec_type === 'video' && !(s.disposition && s.disposition.attached_pic));
  const dur = Number((file.ffProbeData && file.ffProbeData.format && file.ffProbeData.format.duration) || file.duration || 0);
  const bytes = Number((file.ffProbeData && file.ffProbeData.format && file.ffProbeData.format.size) || 0);
  if (!v || !dur || !bytes) throw new Error('No se puede leer video, duracion o tamaño');

  const original = otherArguments && otherArguments.originalLibraryFile;
  if (original && original._id !== file._id) {
    const antes = Number(original.file_size || 0);
    const ahora = Number(file.file_size || 0);
    if (antes && ahora >= antes) throw new Error(`El convertido no ahorra: ${ahora.toFixed(0)} MB frente a ${antes.toFixed(0)} MB`);
    r.infoLog = 'Ya convertido en este trabajo'; return r;
  }

  const gbh = (bytes / 1e9) / (dur / 3600);
  const es4k = v.width > 2000 || v.height > 1200;
  const forzar = String((inputs && inputs.forzar1080) || 'false') === 'true';
  const marcado = packMarcado(file._id, (librarySettings && librarySettings.folder) || '');
  if (!es4k && gbh <= limite && !marcado) { r.infoLog = `No hace falta: ${v.width}x${v.height}, ${gbh.toFixed(1)} GB/h`; return r; }
  const dv = (v.side_data_list || []).find((d) => /dovi|dolby/i.test(String(d.side_data_type || '')) || d.dv_profile !== undefined);
  const esDv5 = !!(dv && Number(dv.dv_profile) === 5);
  if (es4k && !forzar && v.codec_name === 'hevc' && !esDv5) { r.infoLog = `4K HEVC: no se toca, ${v.width}x${v.height}, ${gbh.toFixed(1)} GB/h`; return r; }
  if (forzar && !es4k) { r.infoLog = 'No es 4K: nada que bajar a 1080p'; return r; }
  if (['tt', 'bb', 'tb', 'bt'].includes(v.field_order)) throw new Error('Video entrelazado: revisar a mano');

  const trc = v.color_transfer || '';
  if (esDv5) throw new Error('Dolby Vision perfil 5 sin base HDR10: saldria con colores malos');

  const sel = streams.filter((s) => s.codec_type === 'audio');
  let audios = sel.filter((s) => IDIOMAS.includes(idioma(s)));
  if (!audios.length) audios = sel;
  const subs = streams.filter((s) => s.codec_type === 'subtitle' && IDIOMAS.includes(idioma(s)));
  const maps = [v, ...audios, ...subs].map((s) => `-map 0:${s.index}`).join(' ');

  let vf = '';
  if (es4k && forzar) vf = '-vf scale=1920:-2:flags=lanczos';
  else if (v.width > 3840) vf = '-vf scale=3840:-2:flags=lanczos';
  const params = ['log-level=error'];
  let color = '';
  if (trc === 'smpte2084') {
    params.push('hdr10=1', 'hdr10-opt=1', 'repeat-headers=1', 'colorprim=bt2020', 'transfer=smpte2084', 'colormatrix=bt2020nc');
    color = '-color_primaries bt2020 -color_trc smpte2084 -colorspace bt2020nc';
  }
  if (trc === 'arib-std-b67') {
    params.push('repeat-headers=1', 'colorprim=bt2020', 'transfer=arib-std-b67', 'colormatrix=bt2020nc');
    color = '-color_primaries bt2020 -color_trc arib-std-b67 -colorspace bt2020nc';
  }
  if (String((inputs && inputs.motor) || 'cpu') === 'gpu') {
    // la Polaris solo codifica HEVC de 8 bits: ni HDR ni 10 bits
    if (trc === 'smpte2084' || trc === 'arib-std-b67' || dv || !['yuv420p', 'yuvj420p'].includes(v.pix_fmt)) throw new Error('HDR o no es 8 bits 4:2:0: usar CPU');
    if (!['h264', 'mpeg2video', 'vc1', 'hevc'].includes(v.codec_name)) throw new Error(`La grafica no decodifica ${v.codec_name}: usar CPU`);
    const salida4k = es4k && !forzar;
    const mbps = Math.max(2, Math.min(salida4k ? 30 : 10, (bytes * 8 / dur / 1e6) * 0.6)).toFixed(1);
    const w = es4k && forzar ? 1920 : Math.min(v.width, 3840);
    r.preset = `-init_hw_device vaapi=va:/dev/dri/renderD128 -hwaccel vaapi -hwaccel_output_format vaapi -hwaccel_device va -filter_hw_device va<io>${maps} -map 0:t? -map_chapters 0 -c copy -c:v hevc_vaapi -profile:v main -rc_mode VBR -b:v ${mbps}M -maxrate ${(mbps * 1.5).toFixed(1)}M -g 120 -vf scale_vaapi=w=${w}:h=-2:format=nv12 -max_muxing_queue_size 9999`;
  } else {
    r.preset = `<io>${maps} -map 0:t? -map_chapters 0 -c copy -c:v libx265 -preset medium -crf ${crf} -pix_fmt yuv420p10le ${vf} ${color} -x265-params ${params.join(':')} -max_muxing_queue_size 9999`.replace(/  +/g, ' ');
  }
  r.processFile = true;
  r.reQueueAfter = true;
  r.infoLog = `${es4k ? (forzar ? '4K -> 1080p' : '4K -> HEVC 4K') : (gbh > limite ? '1080p grande' : 'pack marcado')}: ${gbh.toFixed(1)} GB/h, ${audios.length} audios, ${subs.length} subtitulos${dv ? ', DV perfil ' + dv.dv_profile : ''}`;
  return r;
};

module.exports.details = details;
module.exports.plugin = plugin;
