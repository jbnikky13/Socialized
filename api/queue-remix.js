const { createClient } = require('@supabase/supabase-js');
const { dispatchRenderRequested } = require('../lib/github-app.js');

const MAX_CLIPS = 30;
const GENRES = ['auto', 'hiphop', 'afrobeats', 'rnb', 'rock', 'gospel', 'chill', 'moody'];
const MAX_TOTAL_SECONDS = 60 * 60;

function parseJsonBody(req) {
  if (!req.body) return {};
  if (typeof req.body === 'object') return req.body;
  try { return JSON.parse(req.body); } catch { throw new Error('Invalid JSON request body'); }
}
function validHttpUrl(value) {
  if (typeof value !== 'string' || !value.trim()) return false;
  try { const u = new URL(value.trim()); return u.protocol === 'http:' || u.protocol === 'https:'; } catch { return false; }
}

module.exports = async (req, res) => {
  if (req.method !== 'POST') return res.status(405).json({ error: 'POST required' });
  const { SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY } = process.env;
  if (!SUPABASE_URL || !SUPABASE_SERVICE_ROLE_KEY) return res.status(500).json({ error: 'Supabase server configuration missing' });
  const sb = createClient(SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY, { auth: { persistSession: false } });
  try {
    const body = parseJsonBody(req);
    const remix = body.remix || {};
    const clips = Array.isArray(remix.clips) ? remix.clips : [];
    const lyricsMode = remix.mode === 'lyrics';
    if (!clips.length && !lyricsMode) return res.status(400).json({ error: 'Add at least one clip.' });
    if (clips.length > MAX_CLIPS) return res.status(400).json({ error: `Remixes are limited to ${MAX_CLIPS} clips.` });
    let total = 0;
    const cleanClips = clips.map((c, i) => {
      const start = Number(c.start), end = Number(c.end);
      if (!validHttpUrl(c.source_url)) throw new Error(`Clip ${i + 1} needs a complete http(s) video URL.`);
      if (!Number.isFinite(start) || !Number.isFinite(end) || start < 0 || end <= start) throw new Error(`Clip ${i + 1} must end after it starts.`);
      total += end - start;
      return { source_url: c.source_url.trim(), start, end };
    });
    if (!lyricsMode && total > MAX_TOTAL_SECONDS) return res.status(400).json({ error: 'A remix can be at most 60 minutes long in total.' });

    const audioIn = remix.audio || { type: 'none' };
    const audioType = ['none', 'song', 'video'].includes(audioIn.type) ? audioIn.type : 'none';
    const audio = { type: audioType };
    if (audioType !== 'none') {
      if (!validHttpUrl(audioIn.url)) return res.status(400).json({ error: 'The soundtrack needs a complete http(s) URL.' });
      audio.url = audioIn.url.trim();
      if (audioType === 'video') audio.start = Math.max(0, Number(audioIn.start) || 0);
    }

    if (lyricsMode && audioType !== 'song') return res.status(400).json({ error: 'Lyric acting needs a song from your library.' });
    const style = lyricsMode ? 'stick' : (['cartoon', 'stick'].includes(remix.style) ? remix.style : 'cartoon');
    let characterUrl = '';
    if (remix.character_url) {
      if (!validHttpUrl(remix.character_url)) return res.status(400).json({ error: 'The character picture needs a complete http(s) URL.' });
      characterUrl = remix.character_url.trim();
    }
    if (style === 'cartoon' && total > 300) return res.status(400).json({ error: 'Cartoon remixes can be at most 5 minutes long in total.' });

    let backgrounds;
    if (lyricsMode && Array.isArray(remix.backgrounds) && remix.backgrounds.length) {
      if (remix.backgrounds.length > 10) return res.status(400).json({ error: 'Use at most 10 background pictures or videos.' });
      backgrounds = remix.backgrounds.map((b, i) => {
        if (!validHttpUrl(b && b.url)) throw new Error(`Background ${i + 1} needs a complete http(s) URL.`);
        return { url: b.url.trim(), kind: b.kind === 'image' ? 'image' : 'video' };
      });
    }

    const payload = {
      title: String(body.title || 'Remix').trim().slice(0, 200) || 'Remix',
      orientation: body.orientation === 'portrait' ? 'portrait' : 'landscape',
      remix: {
        mode: lyricsMode ? 'lyrics' : 'video', style, character_url: characterUrl || undefined, clips: cleanClips, audio,
        genre: lyricsMode && GENRES.includes(remix.genre) ? remix.genre : undefined,
        figures: lyricsMode ? (() => { const f = remix.figures == null ? 1 : Number(remix.figures); return Math.min(3, Math.max(0, Number.isFinite(f) ? f : 1)); })() : undefined,
        backgrounds,
      },
    };
    const { data, error } = await sb.from('render_jobs').insert({
      job_type: 'remix_render', priority: 100, payload, status: 'queued', progress: 0,
    }).select().single();
    if (error) throw error;
    try {
      const worker = await dispatchRenderRequested(data.id);
      return res.status(202).json({ job: data, worker });
    } catch (dispatchError) {
      console.error('GitHub App dispatch failed:', dispatchError);
      await sb.from('render_jobs').update({ status: 'failed', error: `Worker dispatch failed: ${dispatchError.message || 'unknown error'}` }).eq('id', data.id);
      return res.status(502).json({ error: 'Remix job was created, but GitHub Actions could not be started.', detail: dispatchError.message || 'GitHub App dispatch failed', job_id: data.id });
    }
  } catch (e) {
    console.error('queue-remix failed:', e);
    return res.status(400).json({ error: e.message || 'Could not queue the remix' });
  }
};
