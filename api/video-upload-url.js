const { createClient } = require('@supabase/supabase-js');

// Videos are too large for the Vercel request body, so the browser uploads straight to
// Supabase Storage using a signed upload URL issued here.
const ALLOWED = {
  'video/mp4': 'mp4', 'video/quicktime': 'mov', 'video/webm': 'webm',
};
const MAX_BYTES = 500 * 1024 * 1024;

module.exports = async (req, res) => {
  if (req.method !== 'POST') return res.status(405).json({ error: 'POST required' });
  const { SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY } = process.env;
  if (!SUPABASE_URL || !SUPABASE_SERVICE_ROLE_KEY) return res.status(500).json({ error: 'Supabase server configuration missing' });
  try {
    const body = typeof req.body === 'object' && req.body ? req.body : JSON.parse(req.body || '{}');
    const type = String(body.content_type || '').toLowerCase();
    const ext = ALLOWED[type];
    if (!ext) return res.status(400).json({ error: `Unsupported video type: ${type || 'unknown'}. Use MP4, MOV or WEBM.` });
    const size = Number(body.size);
    if (!(size > 0) || size > MAX_BYTES) return res.status(400).json({ error: 'Videos must be between 1 byte and 500 MB.' });
    const base = String(body.filename || 'song').replace(/\.[^.]+$/, '').replace(/[^a-zA-Z0-9_-]/g, '_').slice(0, 60) || 'song';
    const path = `socialized/videos/${Date.now()}-${base}.${ext}`;
    const sb = createClient(SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY, { auth: { persistSession: false } });
    const { data, error } = await sb.storage.from('media-assets').createSignedUploadUrl(path);
    if (error) throw error;
    const { data: pub } = sb.storage.from('media-assets').getPublicUrl(path);
    return res.status(201).json({ upload_url: data.signedUrl, path, public_url: pub.publicUrl, content_type: type });
  } catch (e) {
    console.error('audio-upload-url failed:', e);
    return res.status(500).json({ error: e && e.message ? e.message : 'Could not prepare song upload' });
  }
};
