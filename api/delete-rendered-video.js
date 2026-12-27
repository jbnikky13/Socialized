const { createClient } = require('@supabase/supabase-js');

const RENDER_TYPES = ['ambient_render', 'remix_render', 'story_render', 'dance_render'];

module.exports = async (req, res) => {
  if (req.method !== 'DELETE' && req.method !== 'POST') return res.status(405).json({ error: 'DELETE required' });
  const { SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY } = process.env;
  if (!SUPABASE_URL || !SUPABASE_SERVICE_ROLE_KEY) return res.status(500).json({ error: 'Supabase server configuration missing' });

  try {
    const body = typeof req.body === 'string' ? JSON.parse(req.body || '{}') : (req.body || {});
    const isImageDelete = String(req.url || '').includes('/api/delete-image') || String(body.action || '').toLowerCase() === 'image';
    const sb = createClient(SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY, { auth: { persistSession: false } });

    if (isImageDelete) {
      const path = String(body.path || '').trim();
      if (!path || !path.startsWith('socialized/') || path.includes('..')) return res.status(400).json({ error: 'A valid library image path is required.' });
      const { data, error } = await sb.storage.from('media-assets').remove([path]);
      if (error) throw error;
      return res.status(200).json({ ok: true, path, removed: data || [] });
    }

    const id = String(body.id || '').trim();
    if (!id) return res.status(400).json({ error: 'A render job id is required.' });
    const { data: job, error: readError } = await sb.from('render_jobs').select('id,job_type,result').eq('id', id).in('job_type', RENDER_TYPES).maybeSingle();
    if (readError) throw readError;
    if (!job) return res.status(404).json({ error: 'Rendered video not found.' });

    const urls = [job.result?.video_url, job.result?.public_url, job.result?.thumbnail_url].filter(Boolean);
    const storedPaths = [job.result?.video_storage_path, job.result?.thumbnail_storage_path].filter(p => typeof p === 'string' && p.startsWith('jobs/'));
    const paths = [];
    for (const url of urls) {
      try {
        const u = new URL(url);
        const marker = '/storage/v1/object/public/media-assets/';
        const i = u.pathname.indexOf(marker);
        if (i >= 0) paths.push(decodeURIComponent(u.pathname.slice(i + marker.length)));
      } catch {}
    }
    const allPaths = [...new Set([...paths, ...storedPaths])];
    if (allPaths.length) await sb.storage.from('media-assets').remove(allPaths);
    const { error } = await sb.from('render_jobs').delete().eq('id', id).in('job_type', RENDER_TYPES);
    if (error) throw error;
    return res.status(200).json({ ok: true, id, deleted_storage_paths: allPaths });
  } catch (e) {
    console.error('delete endpoint failed:', e);
    return res.status(500).json({ error: e.message || 'Could not complete delete request' });
  }
};
