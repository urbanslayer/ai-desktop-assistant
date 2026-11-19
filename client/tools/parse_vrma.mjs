// node client/tools/parse_vrma.mjs <file.vrma>   (run with cwd = client/)
//
// Parses a .vrma file with the EXACT loaders the avatar page uses: the
// vendored three GLTFLoader + the vendored VRMAnimationLoaderPlugin
// (client/vendor/, offline copies pinned by tests/test_client_vendor.py).
// Prints one JSON line so tests can assert the hub -> desktop-cache ->
// viewer bytes of a generated clip still load as a VRMAnimation
// (docs/SELF_ANIMATION.md Round M2 seam). Skips cleanly (exit 0, skip key)
// when three isn't installed, like client/js/vrma_clip.test.js.
import { existsSync, readFileSync } from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const here = path.dirname(fileURLToPath(import.meta.url));
const root = path.resolve(here, '..'); // client/
if (!existsSync(path.join(root, 'node_modules', 'three', 'package.json'))) {
  console.log(JSON.stringify({ skip: 'run `npm install` in client/ (three is a devDependency)' }));
  process.exit(0);
}

const { GLTFLoader } = await import(
  path.join(root, 'vendor', 'three', 'addons', 'loaders', 'GLTFLoader.js'));
const { VRMAnimationLoaderPlugin } = await import(
  path.join(root, 'vendor', 'three-vrm-animation', 'three-vrm-animation.module.js'));

const file = process.argv[2];
if (!file) {
  console.log(JSON.stringify({ error: 'usage: parse_vrma.mjs <file.vrma>' }));
  process.exit(2);
}
const bytes = readFileSync(file);
const buf = bytes.buffer.slice(bytes.byteOffset, bytes.byteOffset + bytes.byteLength);

const loader = new GLTFLoader();
loader.register((parser) => new VRMAnimationLoaderPlugin(parser));
const gltf = await loader.parseAsync(buf, '');
const anims = gltf.userData?.vrmAnimations ?? [];
if (anims.length === 0) {
  console.log(JSON.stringify({ error: 'no VRMAnimation parsed (userData.vrmAnimations empty)', animations: gltf.animations.length }));
  process.exit(1);
}
const a = anims[0];
const rot = [...a.humanoidTracks.rotation.entries()];
// longest authored rotation track time per bone name -> jump-free sanity
let maxT = Number(a.duration) || 0;
for (const [, q] of rot) maxT = Math.max(maxT, ...q.times.map(Number));
const boneNames = [...a.humanoidTracks.rotation.keys()].sort();
console.log(JSON.stringify({
  ok: true,
  duration: a.duration,
  maxTrackTime: maxT,
  rotationBones: rot.length,
  translationBones: a.humanoidTracks.translation.size,
  restHipsY: a.restHipsPosition?.y ?? null,
  expressionTracks: {
    preset: a.expressionTracks.preset.size,
    custom: a.expressionTracks.custom.size,
  },
  sampleBones: boneNames.slice(0, 6),
}));
