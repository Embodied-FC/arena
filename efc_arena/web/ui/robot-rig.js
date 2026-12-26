const rigId = /^[a-z0-9][a-z0-9_-]{0,63}$/;
const rigPath = /^\/rigs\/([a-z0-9][a-z0-9_-]{0,63})\/(full|lite)\.json$/;
const texturePath = /^\/rig-textures\/([a-z0-9][a-z0-9_-]{0,63})\/[a-zA-Z0-9_-]{1,80}\.png$/;
const oldT2Texture = /^\/t2\/((?:head|torso)(?:_orm)?\.png)$/;

// Recordings once stored T2 material names and the four old texture URLs.
// Translate just that archive format; package appearances supply numeric materials.
const srgb = x => x < .04045 ? x / 12.92 : ((x + .055) / 1.055) ** 2.4;
const finish = (color, roughness, metalness, options) => ({
  rgba: [...(Array.isArray(color) ? color : [16, 8, 0].map(bits => srgb((color >> bits & 255) / 255))), 1],
  roughness, metalness, ...options,
});
const t2Materials = {
  titanium: finish(0xa7a8ac, .32, .82, {lite_metalness: .46}),
  graphite: finish(0x353539, .46, .6, {lite_metalness: .6}),
  rubber: finish(0x15171a, .78, 0),
  steel: finish(0x96999e, .29, .9, {lite_metalness: .52}),
  kit: finish(0xffffff, .29, .20, {team_color: true}),
  pearl: finish([.78, .83, .89], .29, .24),
  ink: finish([.027, .043, .063], .28, .44),
  visor: finish([.022, .052, .087], .17, .55),
};

function historicalT2Part(part) {
  if (!part || typeof part !== "object" || part.material) return part;
  const texture = typeof part.texture === "string" && oldT2Texture.exec(part.texture)?.[1];
  const orm = typeof part.orm === "string" && oldT2Texture.exec(part.orm)?.[1];
  const material = texture
    ? {...finish(0xffffff, .73, 1, {lite_metalness: .55}), texture: `/rig-textures/t2/${texture}`,
      ...(orm ? {orm: `/rig-textures/t2/${orm}`} : {})}
    : Object.hasOwn(t2Materials, part.surface) ? t2Materials[part.surface] : part;
  const alternate_material = Object.hasOwn(t2Materials, part.kit) ? t2Materials[part.kit] : undefined;
  return {...part, material, alternate_material};
}

export function rigUrl(id, level, legacy) {
  if (legacy) return `/replay-rigs/${level}.json`;
  if (typeof id !== "string" || !rigId.test(id)) return null;
  return `/rigs/${id}/${level}.json`;
}

export function rigTexture(path, id) {
  const match = typeof path === "string" && texturePath.exec(path);
  return match && (!id || id === match[1]) ? path : null;
}

export function replayRigReader(recording, assets) {
  return async (url, options) => {
    const id = rigPath.exec(url)?.[1];
    const get = rigs => id && rigs && Object.hasOwn(rigs, id) ? rigs[id] : undefined;
    const encoded = id ? get(recording.rig_assets) ?? get(assets?.rigs) : assets?.rig;
    if (typeof encoded === "string" && encoded) {
      const bytes = Uint8Array.fromBase64 ? Uint8Array.fromBase64(encoded) :
        Uint8Array.from(atob(encoded), c => c.charCodeAt(0));
      const response = new Response(new Blob([bytes]).stream().pipeThrough(new DecompressionStream("gzip")));
      if (id === "t2" || (!id && /^\/replay-rigs\/(?:full|lite)\.json$/.test(url))) {
        const parts = await response.json();
        return Response.json(Array.isArray(parts) ? parts.map(historicalT2Part) : parts);
      }
      return response;
    }
    if (assets) return new Response(null, { status: 404 });
    const response = await fetch(url, options);
    if (!id || ![403, 404].includes(response.status)) return response;
    // A completed archive can refer to a published rig absent from the live match.
    return fetch(url.replace(/^\/rigs\//, "/replay-rigs/"), options);
  };
}

export function replayTextureUrl(path, recording, assets) {
  const images = assets?.images;
  if (images && Object.hasOwn(images, path)) return images[path];
  const textures = recording.rig_textures;
  const image = rigTexture(path) && textures && Object.hasOwn(textures, path) && textures[path];
  return typeof image === "string" && image.length <= 5_592_408 && /^iVBORw0KGgo[A-Za-z0-9+/=]*$/.test(image)
    ? "data:image/png;base64," + image : path;
}
