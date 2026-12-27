// One function for all three libraries, to stay under the Hobby plan's
// 12-functions-per-deployment limit. vercel.json rewrites the old URLs here:
// /api/library-audio, /api/library-videos and /api/library-images.

const audioHandler = (() => {
const { createClient } = require('@supabase/supabase-js');

const handler = async (req, res) => {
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

return handler;
})();

const videosHandler = (() => {
const { createClient } = require('@supabase/supabase-js');

const handler = async (req, res) => {
  if (req.method !== 'GET') return res.status(405).json({ error: 'GET required' });
  const { SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY } = process.env;
  if (!SUPABASE_URL || !SUPABASE_SERVICE_ROLE_KEY) return res.status(500).json({ error: 'Supabase server configuration missing' });
  try {
    const sb = createClient(SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY, { auth: { persistSession: false } });
    const { data, error } = await sb.storage.from('media-assets').list('socialized/videos', {
      limit: 100, offset: 0, sortBy: { column: 'created_at', order: 'desc' }
    });
    if (error) throw error;
    const videos = (data || [])
      .filter(item => item && item.name && /\.(mp4|mov|webm)$/i.test(item.name))
      .map(item => {
        const path = `socialized/videos/${item.name}`;
        const { data: urlData } = sb.storage.from('media-assets').getPublicUrl(path);
        return { name: item.name, path, public_url: urlData?.publicUrl || '', created_at: item.created_at || null };
      })
      .filter(item => item.public_url);
    return res.status(200).json({ videos });
  } catch (e) {
    console.error('library-videos failed:', e);
    return res.status(500).json({ error: e?.message || 'Could not load video library' });
  }
};

return handler;
})();

const imagesHandler = (() => {
const { createClient } = require('@supabase/supabase-js');

const handler = async (req, res) => {
  if (req.method !== 'GET') return res.status(405).json({ error: 'GET required' });
  const { SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY } = process.env;
  if (!SUPABASE_URL || !SUPABASE_SERVICE_ROLE_KEY) return res.status(500).json({ error: 'Supabase server configuration missing' });
  try {
    const sb = createClient(SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY, { auth: { persistSession: false } });
    const { data, error } = await sb.storage.from('media-assets').list('socialized', {
      limit: 100,
      offset: 0,
      sortBy: { column: 'created_at', order: 'desc' }
    });
    if (error) throw error;
    const images = (data || [])
      .filter(item => item && item.name && !item.id?.endsWith('/'))
      .map(item => {
        const path = `socialized/${item.name}`;
        const { data: urlData } = sb.storage.from('media-assets').getPublicUrl(path);
        return {
          name: item.name,
          path,
          public_url: urlData?.publicUrl || '',
          created_at: item.created_at || null,
          updated_at: item.updated_at || null,
          metadata: item.metadata || null
        };
      })
      .filter(item => item.public_url && /\.(jpe?g|png|webp|gif)$/i.test(item.name));
    return res.status(200).json({ images });
  } catch (e) {
    console.error('library-images failed:', e);
    return res.status(500).json({ error: e?.message || 'Could not load image library' });
  }
};

return handler;
})();

const handlers = { audio: audioHandler, videos: videosHandler, images: imagesHandler };

module.exports = async (req, res) => {
  const handler = handlers[String(req.query?.type || '')];
  if (!handler) return res.status(404).json({ error: 'Unknown library' });
  return handler(req, res);
};
