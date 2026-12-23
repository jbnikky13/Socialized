const { createClient } = require('@supabase/supabase-js');

module.exports = async (req, res) => {
  if (req.method !== 'GET') return res.status(405).json({ error: 'GET required' });
  const { SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY } = process.env;
  if (!SUPABASE_URL || !SUPABASE_SERVICE_ROLE_KEY) return res.status(500).json({ error: 'Supabase server configuration missing' });
  try {
    const sb = createClient(SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY, { auth: { persistSession: false } });
    const { data, error } = await sb.storage.from('media-assets').list('socialized/audio', {
      limit: 100, offset: 0, sortBy: { column: 'created_at', order: 'desc' }
    });
    if (error) throw error;
    const songs = (data || [])
      .filter(item => item && item.name && /\.(mp3|m4a|aac|wav|ogg|flac)$/i.test(item.name))
      .map(item => {
        const path = `socialized/audio/${item.name}`;
        const { data: urlData } = sb.storage.from('media-assets').getPublicUrl(path);
        return { name: item.name, path, public_url: urlData?.publicUrl || '', created_at: item.created_at || null };
      })
      .filter(item => item.public_url);
    return res.status(200).json({ songs });
  } catch (e) {
    console.error('library-audio failed:', e);
    return res.status(500).json({ error: e?.message || 'Could not load song library' });
  }
};
