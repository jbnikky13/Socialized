const { createClient } = require('@supabase/supabase-js');
const { dispatchRenderRequested } = require('../lib/github-app.js');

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
    const dance = body.dance || {};
    if (!validHttpUrl(dance.character_url)) return res.status(400).json({ error: 'Upload a character picture first.' });
    if (!validHttpUrl(dance.audio_url)) return res.status(400).json({ error: 'Pick a song from your library first.' });
    const payload = {
      title: String(body.title || 'Character Dance').trim().slice(0, 200) || 'Character Dance',
      orientation: body.orientation === 'portrait' ? 'portrait' : 'landscape',
      dance: { character_url: dance.character_url.trim(), audio_url: dance.audio_url.trim() },
    };
    const { data, error } = await sb.from('render_jobs').insert({
      job_type: 'dance_render', priority: 100, payload, status: 'queued', progress: 0,
    }).select().single();
    if (error) throw error;
    try {
      const worker = await dispatchRenderRequested(data.id);
      return res.status(202).json({ job: data, worker });
    } catch (dispatchError) {
      console.error('GitHub App dispatch failed:', dispatchError);
      await sb.from('render_jobs').update({ status: 'failed', error: `Worker dispatch failed: ${dispatchError.message || 'unknown error'}` }).eq('id', data.id);
      return res.status(502).json({ error: 'Dance job was created, but GitHub Actions could not be started.', detail: dispatchError.message || 'GitHub App dispatch failed', job_id: data.id });
    }
  } catch (e) {
    console.error('queue-dance failed:', e);
    return res.status(400).json({ error: e.message || 'Could not queue the dance' });
  }
};
